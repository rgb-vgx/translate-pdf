"""Kiểm tra bản dịch trên IR, TRƯỚC khi render — bắt lỗi còn kịp dịch lại.

`app/translation/placeholders.py::check_translation` đã lo tỉ lệ độ dài, lời dẫn
của model và số liệu, nhưng nó chạy trên TỪNG unit ngay sau khi dịch. Module này
chạy trên IR đã ráp lại, nên thấy được thứ mức-unit không thấy: một đoạn tự lặp,
và một trang toàn đoạn giống hệt nhau.

Vì sao nằm ở tầng validation chứ không phải tầng dịch: tầng dịch không được biết
IR đã ráp trông thế nào, và ở đây ta cần đúng cái nhìn đó.

---

**Lặp thoái hoá** là chế độ hỏng kinh điển của LLM: model kẹt trong vòng lặp
sinh và nhả ra `của của của của …` cho đến khi hết token. Nó lọt qua mọi hàng
rào hiện có:

  - tỉ lệ độ dài: một cái đuôi lặp vẫn nằm gọn trong ngưỡng [0.70, 2.00]
  - placeholder: còn nguyên, vì phần lặp nằm ở text thường
  - round-trip: PDF vẽ đúng thứ IR bảo vẽ — rác vào thì rác ra, khớp 100%

Thuật toán dò lấy từ `truncate_repeated_tail` của Dolphin (bytedance/Dolphin,
MIT): thử mọi độ dài chu kỳ, đếm số lần chu kỳ đó lặp liền ở cuối chuỗi. Ở đây
chỉ BÁO chứ không cắt — validator không được sửa nội dung (Protocol `Validator`
ghi rõ điều đó), việc cắt hay dịch lại là quyết định của orchestrator.
"""

from __future__ import annotations

import re

from app.domain.ir.enums import ElementType, IssueCode, Severity
from app.domain.ir.models import DocumentIR, Issue
from app.domain.ports import LayoutPlan

#: Một chu kỳ lặp liền hơn ngần này lần ở cuối đoạn là thoái hoá, không phải văn
#: phong. Văn bản thật không lặp nguyên văn 8 lần liên tiếp.
REPEAT_THRESHOLD = 8

#: Chu kỳ dài nhất đáng dò. Dài hơn nữa thì đó là lặp cả câu — hiếm, và chi phí
#: dò tăng tuyến tính.
MAX_PATTERN_LEN = 120

#: Đoạn ngắn hơn ngần này bỏ qua: "Bảng 1 Bảng 1 Bảng 1" là dữ liệu thật.
MIN_TEXT_LEN = 40

#: Tỉ lệ đoạn trùng nhau trên một trang vượt ngưỡng này là lỗi hệ thống, không
#: phải trùng ngẫu nhiên.
DUPLICATE_PAGE_RATIO = 0.30

_WS_RE = re.compile(r"\s+")

_TEXT_TYPES = frozenset(
    {
        ElementType.TITLE,
        ElementType.ABSTRACT,
        ElementType.PARAGRAPH,
        ElementType.LIST_ITEM,
        ElementType.CAPTION,
        ElementType.FOOTNOTE,
        ElementType.QUOTE,
        ElementType.HEADING,
    }
)


def repeated_tail_length(text: str, threshold: int = REPEAT_THRESHOLD) -> tuple[str, int]:
    """Trả về (chu kỳ lặp, số lần lặp) ở cuối chuỗi; ("", 0) nếu không có.

    Thử chu kỳ từ ngắn đến dài và dừng ở cái đầu tiên vượt ngưỡng, nên `của của
    của…` được báo là chu kỳ "của " chứ không phải "của của ".
    """
    if not text:
        return "", 0

    max_len = min(MAX_PATTERN_LEN, len(text) // max(1, threshold))
    for pattern_len in range(1, max_len + 1):
        pattern = text[-pattern_len:]
        count = 0
        pos = len(text)
        while pos >= pattern_len and text[pos - pattern_len : pos] == pattern:
            count += 1
            pos -= pattern_len
        if count > threshold:
            return pattern, count
    return "", 0


class TranslationQaValidator:
    """Khớp Protocol `Validator` với `stage = "pre_render"`.

    Chạy trước render có chủ đích: lỗi bắt được ở đây còn dịch lại được, còn
    bắt sau khi render thì đã tốn cả lượt vẽ.
    """

    name = "translation_qa"
    stage = "pre_render"

    def validate(
        self,
        src: DocumentIR,
        tgt: DocumentIR,
        plan: LayoutPlan | None = None,
    ) -> list[Issue]:
        issues = self._degenerate_repetition(tgt)
        issues += self._duplicate_blocks(tgt)
        return issues

    def _degenerate_repetition(self, tgt: DocumentIR) -> list[Issue]:
        issues: list[Issue] = []
        for el in tgt.in_reading_order():
            if el.type not in _TEXT_TYPES:
                continue
            text = getattr(el, "text", "") or ""
            if len(text) < MIN_TEXT_LEN:
                continue
            pattern, count = repeated_tail_length(text)
            if not pattern:
                continue
            issues.append(
                Issue(
                    code=IssueCode.TRANSLATION_FAILED,
                    severity=Severity.ERROR,
                    element_id=el.id,
                    page=el.page,
                    bbox=el.bbox,
                    message=(
                        f"{el.id}: bản dịch lặp thoái hoá — chu kỳ "
                        f"{pattern.strip()!r} lặp {count} lần ở cuối đoạn"
                    ),
                    detail={"pattern": pattern.strip()[:40], "count": count},
                )
            )
        return issues

    def _duplicate_blocks(self, tgt: DocumentIR) -> list[Issue]:
        """Nhiều đoạn giống hệt nhau trên cùng một trang.

        Đây là dấu hiệu translator đã trả cùng một kết quả cho nhiều unit khác
        nhau — thường vì lỗi ghép batch, chứ không phải model dịch sai. Báo một
        Issue cho cả trang chứ không phải một Issue cho mỗi đoạn: đó là MỘT lỗi.
        """
        issues: list[Issue] = []
        by_page: dict[int, list[tuple[str, str]]] = {}
        for el in tgt.in_reading_order():
            if el.type not in _TEXT_TYPES:
                continue
            text = _WS_RE.sub(" ", (getattr(el, "text", "") or "")).strip()
            if len(text) < MIN_TEXT_LEN:
                continue
            by_page.setdefault(el.page, []).append((el.id, text))

        for page, entries in by_page.items():
            if len(entries) < 3:
                continue
            seen: dict[str, str] = {}
            dupes: list[str] = []
            for eid, text in entries:
                if text in seen:
                    dupes.append(eid)
                else:
                    seen[text] = eid
            ratio = len(dupes) / len(entries)
            if ratio < DUPLICATE_PAGE_RATIO:
                continue
            issues.append(
                Issue(
                    code=IssueCode.TRANSLATION_FAILED,
                    severity=Severity.ERROR,
                    page=page,
                    message=(
                        f"trang {page}: {len(dupes)}/{len(entries)} đoạn trùng lặp nguyên văn "
                        "— nghi lỗi ghép batch của translator"
                    ),
                    detail={"n_duplicate": len(dupes), "n_total": len(entries),
                            "ratio": round(ratio, 3), "ids": ", ".join(dupes[:5])},
                )
            )
        return issues
