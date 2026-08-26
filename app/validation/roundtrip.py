"""Tầng 2 — round-trip re-extraction. docs/08-validation.md §3.1.

Đọc lại PDF vừa sinh và so từng element với IR đã dịch. Đây là check giá trị
nhất của cả hệ thống vì nó kiểm chứng end-to-end rằng **những gì ta ĐỊNH vẽ
đúng là những gì đã VẼ**, bằng một đường đi độc lập.

Nó bắt được nhóm lỗi mà không lớp nào khác bắt được:

  - text bị clip: vẽ ra nhưng nằm ngoài vùng hiển thị
  - font nhúng sai làm ký tự bị map nhầm
  - redaction xoá nhầm cả text mới vẽ
  - lỗi encoding biến `ữ` thành `u`

Đặc biệt là ca cuối. Comment ở đầu `app/rendering/pdf/renderer.py` ghi rõ: khi
font thiếu glyph tiếng Việt, `get_text()` trả về CHÍNH ký tự thay thế chứ không
phải U+FFFD, nên quét tofu thông thường không thấy gì cả. Cách duy nhất phát
hiện là so với text mong đợi — tức là đúng việc module này làm.
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

from app.domain.ir.enums import NON_TRANSLATABLE_TYPES, ElementType, IssueCode, Severity
from app.domain.ir.geometry import BBox
from app.domain.ir.models import DocumentIR, Issue
from app.domain.ports import LayoutPlan
from app.validation.reparse import Reparse, ReparsedPage

#: Dưới ngưỡng này coi là sai khác nội dung. docs/08 §3.1.
SIMILARITY_THRESHOLD = 0.98

#: Dưới ngưỡng này thì coi như không tìm thấy element, chứ không phải "tìm thấy
#: nhưng lệch": báo ROUNDTRIP_MISMATCH cho một mẩu text không liên quan chỉ làm
#: nhiễu report.
FOUND_THRESHOLD = 0.55

#: Nới bbox khi đi tìm text. Renderer có thể dịch khối đi vài point khi nới lỏng
#: bố cục, và điều đó không phải lỗi.
SEARCH_PADDING = 6.0

#: Element quá ngắn (số trang, ký hiệu lẻ) cho tỉ lệ tương đồng nhiễu tới mức vô
#: dụng — một ký tự lệch trên chuỗi 3 ký tự đã là 0.67.
MIN_CHARS = 12

_WS_RE = re.compile(r"\s+")

#: Không kiểm được bằng text: không mang chữ, hoặc cố ý không dịch.
_SKIP_TYPES = frozenset(NON_TRANSLATABLE_TYPES) | {
    ElementType.FIGURE,
    ElementType.TABLE,
    ElementType.EQUATION,
    ElementType.LIST,
}


def normalize_ws(text: str) -> str:
    """Chuẩn hoá để so sánh: gộp khoảng trắng, chuẩn NFC, bỏ khoảng đầu/cuối.

    NFC là bắt buộc chứ không phải cho đẹp: PyMuPDF có thể trả `ế` ở dạng tổ hợp
    (e + dấu mũ + dấu sắc) trong khi IR giữ dạng dựng sẵn. Hai chuỗi hiện lên
    màn hình y hệt nhau nhưng khác từng byte, và nếu không chuẩn hoá thì mọi
    element tiếng Việt đều bị báo lệch.
    """
    return _WS_RE.sub(" ", unicodedata.normalize("NFC", text)).strip()


def similarity(a: str, b: str) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


class RoundtripValidator:
    """Khớp Protocol `Validator` với `stage = "post_render"`.

    `reparse` được TIÊM VÀO: test dựng `ReparsedDoc` bằng tay, production truyền
    `app.validation.reparse.pymupdf_reparse`.
    """

    name = "roundtrip"
    stage = "post_render"

    def __init__(self, reparse: Reparse, output_pdf: str):
        self._reparse = reparse
        self._output_pdf = output_pdf
        self._cached = None

    def reparsed(self):
        """Đọc lại một lần rồi dùng chung — post_render cũng cần kết quả này."""
        if self._cached is None:
            self._cached = self._reparse(self._output_pdf)
        return self._cached

    def validate(
        self,
        src: DocumentIR,
        tgt: DocumentIR,
        plan: LayoutPlan | None = None,
    ) -> list[Issue]:
        doc = self.reparsed()
        issues: list[Issue] = []

        for el in tgt.in_reading_order():
            if el.type in _SKIP_TYPES:
                continue
            expected = normalize_ws(getattr(el, "text", ""))
            if len(expected) < MIN_CHARS:
                continue

            page = doc.page(el.page)
            if page is None:
                issues.append(
                    Issue(
                        code=IssueCode.ELEMENT_MISSING_IN_OUTPUT,
                        severity=Severity.ERROR,
                        element_id=el.id,
                        page=el.page,
                        bbox=el.bbox,
                        message=f"trang {el.page} không có trong PDF đầu ra",
                    )
                )
                continue

            found, score = find_text_near(page, el.bbox, expected)
            if found is None or score < FOUND_THRESHOLD:
                issues.append(
                    Issue(
                        code=IssueCode.ELEMENT_MISSING_IN_OUTPUT,
                        severity=Severity.ERROR,
                        element_id=el.id,
                        page=el.page,
                        bbox=el.bbox,
                        message=f"không tìm thấy nội dung của {el.id} trong PDF đầu ra",
                        detail={"expected": expected[:80], "similarity": round(score, 3)},
                    )
                )
            elif score < SIMILARITY_THRESHOLD:
                issues.append(
                    Issue(
                        code=IssueCode.ROUNDTRIP_MISMATCH,
                        severity=Severity.WARNING,
                        element_id=el.id,
                        page=el.page,
                        bbox=el.bbox,
                        message=f"nội dung {el.id} vẽ ra khác với nội dung định vẽ",
                        detail={
                            "similarity": round(score, 3),
                            "expected": expected[:60],
                            "found": found[:60],
                        },
                    )
                )
        return issues


def find_text_near(page: ReparsedPage, bbox: BBox, expected: str) -> tuple[str | None, float]:
    """Ghép các từ đọc được quanh `bbox` rồi so với `expected`.

    Trả về (chuỗi ghép được, độ tương đồng). Tìm theo vùng chứ không theo toàn
    trang vì hai lý do: rẻ hơn nhiều, và một đoạn bị vẽ nhầm sang chỗ khác trên
    trang PHẢI bị coi là lỗi — nó nằm sai vị trí thì người đọc vẫn đọc sai.
    """
    frame = bbox.expanded(dx=SEARCH_PADDING, dy=SEARCH_PADDING)
    words = [t for t in page.texts if frame.contains_ratio(t.bbox) > 0.5]
    if not words:
        return None, 0.0

    # Sắp theo thứ tự đọc: trên xuống, trái sang. Từ trên cùng một dòng có y0
    # chênh nhau chút ít nên gom theo dải cao bằng nửa chiều cao chữ.
    words.sort(key=lambda t: (round(t.bbox.y0 / 4.0), t.bbox.x0))
    found = normalize_ws(" ".join(t.text for t in words))
    return found, similarity(expected, found)
