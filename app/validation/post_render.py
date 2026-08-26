"""Tầng 2 — các check ngưỡng trên PDF đầu ra. docs/08-validation.md §3.2.

Bảy check rẻ tiền chạy trên toàn tài liệu, bổ sung cho round-trip (vốn soi từng
element). Chúng bắt những mất mát ở MỨC TÀI LIỆU mà round-trip không thấy: rơi
cả một trang, rụng hết ảnh, file phình bất thường.
"""

from __future__ import annotations

import re

from app.domain.ir.enums import ElementType, IssueCode, Severity
from app.domain.ir.models import DocumentIR, Issue
from app.domain.ports import LayoutPlan
from app.validation.reparse import Reparse, ReparsedDoc, visible_chars
from app.validation.roundtrip import normalize_ws

#: Ký tự bao placeholder. PHẢI trùng OPEN/CLOSE trong
#: app/translation/placeholders.py — nhưng không import được: hai module cùng
#: tầng trong contract kiến trúc, và tầng validation không được biết tầng dịch.
#:
#: Ràng buộc đó được giữ đúng bằng tests/test_post_render.py::test_placeholder_
#: delimiters_in_sync, nơi import được cả hai và khẳng định chúng bằng nhau. Đó
#: là chỗ đúng để kiểm: test không nằm trong đồ thị import mà contract quản.
PLACEHOLDER_OPEN, PLACEHOLDER_CLOSE = "⟦", "⟧"
PLACEHOLDER_RE = re.compile(f"[{PLACEHOLDER_OPEN}{PLACEHOLDER_CLOSE}]")

#: Ký tự thay thế kinh điển khi font không có glyph.
TOFU_CHARS = frozenset({"�", "\x00"})

#: docs/08 §3.2. Tỉ lệ ký tự giữ lại tối thiểu.
MIN_CHAR_RETENTION = 0.99

#: File đầu ra phồng quá ngần này lần file gốc là dấu hiệu nhúng ảnh/font hỏng.
MAX_SIZE_RATIO = 20.0

_TEXT_TYPES_SKIPPED = frozenset({ElementType.PAGE_NUMBER})


class PostRenderValidator:
    """Khớp Protocol `Validator` với `stage = "post_render"`."""

    name = "post_render"
    stage = "post_render"

    def __init__(
        self,
        reparse: Reparse,
        output_pdf: str,
        *,
        source_size: int = 0,
        reparsed: ReparsedDoc | None = None,
    ):
        self._reparse = reparse
        self._output_pdf = output_pdf
        self._source_size = source_size
        #: Cho phép dùng lại kết quả đọc của RoundtripValidator — mở và parse
        #: lại cùng một PDF hai lần là lãng phí đúng bằng một lần parse.
        self._cached = reparsed

    def reparsed(self) -> ReparsedDoc:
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
        issues += self._check_page_count(src, doc)
        issues += self._check_image_count(src, doc)
        issues += self._check_char_retention(tgt, doc)
        issues += self._check_tofu(doc)
        issues += self._check_placeholder_leak(doc)
        issues += self._check_numbers(tgt, doc)
        issues += self._check_file_size(doc)
        return issues

    # -- 1. số trang -------------------------------------------------------- #
    def _check_page_count(self, src: DocumentIR, doc: ReparsedDoc) -> list[Issue]:
        """Trang phụ ĐƯỢC PHÉP (bản dịch nở ra), mất trang thì không."""
        if doc.n_pages >= len(src.pages):
            return []
        return [
            Issue(
                code=IssueCode.ELEMENT_MISSING_IN_OUTPUT,
                severity=Severity.ERROR,
                message=f"PDF đầu ra có {doc.n_pages} trang, bản gốc có {len(src.pages)}",
                detail={"out_pages": doc.n_pages, "src_pages": len(src.pages)},
            )
        ]

    # -- 2. số ảnh ---------------------------------------------------------- #
    def _check_image_count(self, src: DocumentIR, doc: ReparsedDoc) -> list[Issue]:
        expected = sum(1 for e in src.elements.values() if e.type is ElementType.FIGURE)
        if expected == 0 or doc.n_images >= expected:
            return []
        return [
            Issue(
                code=IssueCode.FIGURE_NOT_EMBEDDED,
                severity=Severity.ERROR,
                message=f"đầu ra có {doc.n_images} ảnh, IR có {expected} figure",
                detail={"out_images": doc.n_images, "expected": expected},
            )
        ]

    # -- 3. ký tự giữ lại --------------------------------------------------- #
    def _check_char_retention(self, tgt: DocumentIR, doc: ReparsedDoc) -> list[Issue]:
        expected = _expected_chars(tgt)
        if expected == 0:
            return []
        ratio = doc.char_count / expected
        if ratio >= MIN_CHAR_RETENTION:
            return []
        return [
            Issue(
                code=IssueCode.ELEMENT_MISSING_IN_OUTPUT,
                severity=Severity.ERROR,
                message=f"chỉ {ratio:.1%} ký tự có mặt trong đầu ra",
                detail={"ratio": round(ratio, 4), "expected": expected, "found": doc.char_count},
            )
        ]

    # -- 4. tofu ------------------------------------------------------------ #
    def _check_tofu(self, doc: ReparsedDoc) -> list[Issue]:
        """Quét U+FFFD / NUL trong text đọc được.

        CẢNH BÁO: check này một mình KHÔNG đủ. Khi font thiếu glyph tiếng Việt,
        PyMuPDF trả về ký tự thay thế thật (thường là dấu chấm giữa) chứ không
        phải U+FFFD, nên chữ vỡ dấu lọt qua đây sạch sẽ. Thứ bắt được ca đó là
        RoundtripValidator, vì nó so với text mong đợi. Giữ check này vì nó vẫn
        bắt được lỗi encoding cứng, nhưng đừng tin nó là hàng rào duy nhất.
        """
        issues: list[Issue] = []
        for page in doc.pages:
            hits = [ch for ch in page.plain if ch in TOFU_CHARS]
            if not hits:
                continue
            issues.append(
                Issue(
                    code=IssueCode.FONT_GLYPH_MISSING,
                    severity=Severity.ERROR,
                    page=page.number,
                    message=f"trang {page.number} có {len(hits)} ký tự tofu",
                    detail={"n": len(hits)},
                )
            )
        return issues

    # -- 5. placeholder rò rỉ ----------------------------------------------- #
    def _check_placeholder_leak(self, doc: ReparsedDoc) -> list[Issue]:
        issues: list[Issue] = []
        for page in doc.pages:
            n = len(PLACEHOLDER_RE.findall(page.plain))
            if not n:
                continue
            issues.append(
                Issue(
                    code=IssueCode.PLACEHOLDER_LOST,
                    severity=Severity.ERROR,
                    page=page.number,
                    message=f"trang {page.number} còn {n} ký tự placeholder chưa khôi phục",
                    detail={"n": n},
                )
            )
        return issues

    # -- 6. số liệu --------------------------------------------------------- #
    def _check_numbers(self, tgt: DocumentIR, doc: ReparsedDoc) -> list[Issue]:
        """Mọi số của IR đã dịch phải có mặt trên đúng trang của nó.

        Số là thứ LLM hay làm hỏng nhất mà mắt người khó soát nhất: đổi 3.2
        thành 32 không làm câu văn sai ngữ pháp.
        """
        issues: list[Issue] = []
        by_page: dict[int, str] = {p.number: normalize_ws(p.plain) for p in doc.pages}
        for el in tgt.in_reading_order():
            if el.type in _TEXT_TYPES_SKIPPED:
                continue
            text = getattr(el, "text", "")
            if not text:
                continue
            haystack = by_page.get(el.page)
            if haystack is None:
                continue
            missing = [n for n in _NUMBER_RE.findall(text) if n not in haystack]
            if not missing:
                continue
            issues.append(
                Issue(
                    code=IssueCode.TRANSLATION_UNTRANSLATED,
                    severity=Severity.WARNING,
                    element_id=el.id,
                    page=el.page,
                    message=f"{len(missing)} số liệu của {el.id} không thấy trong đầu ra",
                    detail={"missing": ", ".join(missing[:5])},
                )
            )
        return issues

    # -- 7. kích thước file ------------------------------------------------- #
    def _check_file_size(self, doc: ReparsedDoc) -> list[Issue]:
        if not self._source_size or not doc.file_size:
            return []
        ratio = doc.file_size / self._source_size
        if ratio < MAX_SIZE_RATIO:
            return []
        return [
            Issue(
                code=IssueCode.ASSET_WRITE_FAILED,
                severity=Severity.WARNING,
                message=f"file đầu ra lớn gấp {ratio:.1f}× bản gốc — nghi nhúng ảnh/font hỏng",
                detail={"ratio": round(ratio, 2), "bytes": doc.file_size},
            )
        ]


#: Số nguyên hoặc thập phân từ hai chữ số trở lên. Bỏ số một chữ số: chúng xuất
#: hiện khắp nơi nên "có mặt trên trang" gần như luôn đúng, check thành vô nghĩa.
_NUMBER_RE = re.compile(r"\b\d+[.,]\d+\b|\b\d{2,}\b")


def _expected_chars(ir: DocumentIR) -> int:
    """Đếm CÙNG đơn vị với ReparsedPage.char_count: bỏ khoảng trắng.

    Phía đầu ra là danh sách từ do PDF trả về, không còn khoảng trắng nào. So
    hai đại lượng khác nhau ở đây làm tỉ lệ luôn nằm quanh 0.77 và biến check
    thành báo động giả thường trực.
    """
    return sum(visible_chars(getattr(el, "text", "") or "") for el in ir.elements.values())
