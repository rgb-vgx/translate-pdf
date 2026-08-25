"""Inspector — tổng hợp feature vector từ RawExtraction để Classifier quyết định.

Inspector là hàm THUẦN trên kiểu dữ liệu của domain. Nó KHÔNG mở PDF, không
biết PyMuPDF tồn tại, và không thực hiện I/O nào.

    RawExtraction[]  ->  InspectionReport  ->  (Classifier)  ->  DocumentProfile

Vì sao nhận RawExtraction chứ không phải PageSource:

  - PageSource chỉ hứa page_count/page_size/render/crop. Muốn lấy span và font
    từ nó, phiên bản trước phải thò tay vào `src.doc` rồi gọi thẳng
    `page.get_text("dict")` — domain khi đó phụ thuộc vào FORMAT DỮ LIỆU của
    PyMuPDF. import-linter không bắt được (không có `import pymupdf`), nên đó là
    lách qua contract chứ không phải tôn trọng nó.

  - RawExtraction là kiểu của domain, do adapter tier 1 sinh ra, và caller LUÔN
    cần nó cho build_ir. Dùng lại nó bỏ được một lượt duyệt toàn tài liệu.

  - Test không cần mock PyMuPDF nữa: dựng RawExtraction trực tiếp.

Nguyên tắc P6: inspector không bao giờ raise. Mọi bất thường thành feature value
kèm Issue, không thành exception.
"""

from __future__ import annotations

import re
from typing import Sequence

from pydantic import BaseModel, Field

from app.domain.document.text_quality import garbled_ratio
from app.domain.ir.enums import IssueCode, Severity
from app.domain.ir.geometry import Size
from app.domain.ir.models import Issue
from app.domain.ports import RawExtraction

# --------------------------------------------------------------------------- #
# Feature thresholds — calibrate trên golden corpus
# --------------------------------------------------------------------------- #

SCANNED_CHAR_THRESHOLD = 50
"""Trang có ít hơn ngưỡng này ký tự native được coi là scanned."""
SCANNED_IMAGE_AREA_RATIO = 0.60
"""Trang có ảnh chiếm > ngưỡng này diện tích được coi là scanned."""
LATEX_CMR_RATIO_MIN = 0.30
"""Tỉ lệ font Computer Modern trên tổng số span tối thiểu để gán nhãn LaTeX."""
LATEX_TYPE3_RATIO_MIN = 0.05
"""Nếu có Type3 font ở mức này, gần như chắc chắn là LaTeX."""
TEXT_COVERAGE_MIN = 0.60
"""Tỉ lệ page width được text phủ — thấp hơn là nghi ngờ multi-column."""
MIN_SANE_PAGE_PT = 1.0
"""Trang nhỏ hơn 1pt là dị dạng — mọi tỉ lệ diện tích tính từ nó đều vô nghĩa."""

# Font patterns
CMR_FONTS = frozenset({
    "cmr", "cmbx", "cmti", "cmss", "cmtt", "cmsy", "cmex", "cmmi",
    "latinmodernmath", "lmroman", "lmsans", "lmmono",
    # Common LaTeX substitutes
    "nimbus", "texgyre", "termes", "heros", "pagella",
})
MATH_FONTS = frozenset({
    "cmmi", "cmsy", "cmex", "msam", "msbm", "eusm", "eufm",
})
TYPE3_INDICATORS = frozenset({
    "type3", "type 3",
})

_SUBSET_PREFIX = re.compile(r"^[a-z]{6}\+")


class PageInspection(BaseModel):
    """Kết quả phân tích một trang."""

    model_config = {"extra": "forbid"}

    page: int
    size: Size
    rotation: int = 0

    # Text stats
    text_chars: int = 0
    text_blocks: int = 0
    spans_total: int = 0
    """Tổng số span (phản ánh độ phức tạp layout)."""
    text_area_ratio: float = 0.0
    """Tỉ lệ diện tích trang được text bbox bao phủ."""

    # Image stats
    image_count: int = 0
    image_area_ratio: float = 0.0

    # Font stats
    font_count: int = 0
    fonts_used: dict[str, int] = Field(default_factory=dict)
    """font name -> số span sử dụng font đó."""
    has_type3: bool = False
    type3_ratio: float = 0.0
    """Tỉ lệ ký tự dùng Type3 font (đo bởi extractor từ font xref)."""
    cmr_ratio: float = 0.0
    """Tỉ lệ số span dùng Computer Modern fonts."""
    math_font_ratio: float = 0.0
    math_span_count: int = 0

    # Layout
    min_font_size: float = 100.0
    max_font_size: float = 0.0
    avg_font_size: float = 0.0
    unique_font_sizes: int = 0

    # Quality — lấy từ RawExtraction, nơi đọc được font xref
    tounicode_coverage: float = 1.0
    lexical_sanity: float = 1.0
    garbled_ratio: float = 0.0
    has_garbled_text: bool = False

    # Coverage
    text_x_min: float = 10000.0
    text_x_max: float = 0.0
    text_x_coverage: float = 0.0
    """Tỉ lệ (x_max - x_min) / page_width — thấp = nghi ngờ multi-column."""

    issues: list[Issue] = Field(default_factory=list)


class InspectionReport(BaseModel):
    """Feature vector tổng hợp từ tất cả trang."""

    model_config = {"extra": "forbid"}

    n_pages: int
    pages: list[PageInspection] = Field(default_factory=list)

    # Aggregate features
    scanned_pages: int = 0
    scanned_page_ratio: float = 0.0
    pages_with_garbled: int = 0

    # Font-level features (cross-page)
    cmr_ratio_global: float = 0.0
    type3_ratio_global: float = 0.0
    math_font_ratio_global: float = 0.0
    has_type3_anywhere: bool = False
    total_unique_fonts: int = 0
    all_fonts_global: dict[str, int] = Field(default_factory=dict)

    # Layout-level features
    avg_text_coverage: float = 0.0
    avg_text_blocks_per_page: float = 0.0
    is_multi_column_suspected: bool = False

    # Quality (cross-page)
    min_tounicode_coverage: float = 1.0
    min_lexical_sanity: float = 1.0

    # Signal scores
    latex_origin: float = 0.0
    """0.0 = không phải LaTeX, 1.0 = chắc chắn LaTeX."""
    academic_score: float = 0.0
    """0.0 = không academic, 1.0 = chắc chắn academic."""
    native_text_usable: bool = True

    issues: list[Issue] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Phân loại font
# --------------------------------------------------------------------------- #


def _classify_font(font_name: str) -> str:
    """Phân loại font name thành nhóm: cmr | math | type3 | other."""
    low = _SUBSET_PREFIX.sub("", font_name.lower())

    # Type3 kiểm tra trước vì prefix dễ match nhầm
    if "type3" in low or low.startswith("type"):
        return "type3"

    # Math trước CMR: CMMI/CMSY là font toán nhưng cùng tiền tố "cm" với
    # Computer Modern. Kiểm sau sẽ phân loại nhầm mọi công thức thành text.
    for mf in MATH_FONTS:
        if low.startswith(mf) or low == mf:
            return "math"

    for cf in CMR_FONTS:
        if low.startswith(cf) or low == cf:
            return "cmr"

    return "other"


# --------------------------------------------------------------------------- #
# Inspect
# --------------------------------------------------------------------------- #


def inspect_page(raw: RawExtraction) -> PageInspection:
    """Phân tích một trang từ RawExtraction. Không bao giờ raise (P6)."""
    insp = PageInspection(
        page=raw.page,
        size=raw.size,
        rotation=raw.rotation,
        text_chars=raw.char_count,
        tounicode_coverage=raw.tounicode_coverage,
        lexical_sanity=raw.lexical_sanity,
        type3_ratio=raw.type3_ratio,
        garbled_ratio=raw.garbled_ratio,
        has_garbled_text=raw.garbled_ratio > 0.02,
        has_type3=raw.type3_ratio > 0.0,
    )

    page_w, page_h = raw.size.width, raw.size.height
    # Size đã ràng buộc gt=0, nên "<= 0" là nhánh chết. Cái cần chặn là trang
    # SUY BIẾN: PDF dị dạng khai báo MediaBox cỡ vài phần nghìn point, khiến mọi
    # tỉ lệ diện tích tính ra vô nghĩa (image_area_ratio bùng lên hàng nghìn lần).
    if page_w < MIN_SANE_PAGE_PT or page_h < MIN_SANE_PAGE_PT:
        insp.issues.append(
            Issue(
                code=IssueCode.PAGE_SIZE_INVALID,
                severity=Severity.WARNING,
                page=raw.page,
                message=f"trang suy biến: {page_w:g}x{page_h:g} pt",
            )
        )
        return insp

    page_area = page_w * page_h
    span_sizes: list[float] = []
    text_bboxes: list[list[float]] = []
    cmr_spans = math_spans = type3_spans = 0

    try:
        for block in raw.blocks:
            btype = block.get("type")
            bbox = block.get("bbox") or [0.0, 0.0, 0.0, 0.0]

            if btype == "image":
                insp.image_count += 1
                w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
                if w > 0 and h > 0:
                    insp.image_area_ratio += (w * h) / page_area
                continue

            if btype != "text":
                continue

            insp.text_blocks += 1
            text_bboxes.append(list(bbox))

            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    insp.spans_total += 1
                    span_sizes.append(float(span.get("size", 10.0)))

                    font = span.get("font", "")
                    if font:
                        insp.fonts_used[font] = insp.fonts_used.get(font, 0) + 1

                    match _classify_font(font):
                        case "cmr":
                            cmr_spans += 1
                        case "math":
                            math_spans += 1
                        case "type3":
                            type3_spans += 1
                            insp.has_type3 = True
    except Exception as e:  # noqa: BLE001 — block dị dạng không được chặn pipeline
        insp.issues.append(
            Issue(
                code=IssueCode.INSPECTION_ERROR,
                severity=Severity.WARNING,
                page=raw.page,
                message=f"lỗi khi phân tích trang {raw.page}: {e}",
            )
        )

    total_spans = max(1, insp.spans_total)
    insp.cmr_ratio = cmr_spans / total_spans
    insp.math_font_ratio = math_spans / total_spans
    insp.math_span_count = math_spans
    if insp.type3_ratio == 0.0 and type3_spans:
        # extractor không đọc được font xref -> suy từ tên font
        insp.type3_ratio = type3_spans / total_spans
    insp.font_count = len(insp.fonts_used)

    if span_sizes:
        insp.min_font_size = min(span_sizes)
        insp.max_font_size = max(span_sizes)
        insp.avg_font_size = sum(span_sizes) / len(span_sizes)
        insp.unique_font_sizes = len({round(s, 1) for s in span_sizes})

    if text_bboxes:
        insp.text_x_min = min(b[0] for b in text_bboxes)
        insp.text_x_max = max(b[2] for b in text_bboxes)
        insp.text_x_coverage = (insp.text_x_max - insp.text_x_min) / page_w
        insp.text_area_ratio = sum(
            (b[2] - b[0]) * (b[3] - b[1]) for b in text_bboxes
        ) / page_area

    if insp.has_garbled_text:
        insp.issues.append(
            Issue(
                code=IssueCode.TEXT_GARBLED,
                severity=Severity.WARNING,
                page=raw.page,
                detail={"garbled_ratio": round(insp.garbled_ratio, 4)},
            )
        )
    if insp.tounicode_coverage < 0.80:
        insp.issues.append(
            Issue(
                code=IssueCode.TOUNICODE_MISSING,
                severity=Severity.WARNING,
                page=raw.page,
                detail={"coverage": round(insp.tounicode_coverage, 3)},
            )
        )
    return insp


def inspect(pages: Sequence[RawExtraction]) -> InspectionReport:
    """Tổng hợp feature vector cho toàn tài liệu.

    Args:
        pages: RawExtraction của từng trang, do NativeExtractor sinh ra.
    """
    all_pages = [inspect_page(raw) for raw in pages]
    n_pages = len(all_pages)
    n_pages_f = max(1, n_pages)

    all_fonts: dict[str, int] = {}
    scanned_count = garbled_count = 0
    total_cmr = total_type3 = total_math = 0.0
    total_spans_all = total_text_blocks = 0
    total_x_coverage = 0.0

    for p in all_pages:
        is_scanned = (
            p.text_chars < SCANNED_CHAR_THRESHOLD
            and p.image_area_ratio > SCANNED_IMAGE_AREA_RATIO
        ) or (p.text_blocks == 0 and p.image_count > 0)
        if is_scanned:
            scanned_count += 1
        if p.has_garbled_text:
            garbled_count += 1

        for font, count in p.fonts_used.items():
            all_fonts[font] = all_fonts.get(font, 0) + count

        total_cmr += p.spans_total * p.cmr_ratio
        total_type3 += p.spans_total * p.type3_ratio
        total_math += p.spans_total * p.math_font_ratio
        total_spans_all += p.spans_total
        total_text_blocks += p.text_blocks
        total_x_coverage += p.text_x_coverage

    denom = max(1, total_spans_all)
    cmr_global = total_cmr / denom
    type3_global = total_type3 / denom
    math_global = total_math / denom

    # LaTeX: noisy-OR chứ KHÔNG phải tổng có trọng số.
    # Mỗi tín hiệu là một "nhân chứng" độc lập — chỉ cần MỘT tín hiệu mạnh là đủ
    # kết luận, và các tín hiệu không bù trừ cho nhau. Với tổng có trọng số, một
    # paper dùng 100% font Computer Modern chỉ đạt 0.45, khiến mọi ngưỡng
    # downstream (docs/01 dùng 0.6) hiểu sai. Xem docs/01-classification.md §6.
    p_not = (
        (1.0 - 0.92 * min(1.0, cmr_global / LATEX_CMR_RATIO_MIN))
        * (1.0 - 0.85 * min(1.0, type3_global / LATEX_TYPE3_RATIO_MIN))
        * (1.0 - 0.60 * min(1.0, math_global / 0.02))
    )
    latex_origin = 1.0 - p_not

    avg_tblocks = total_text_blocks / n_pages_f
    academic_score = latex_origin * 0.6
    if n_pages > 3:
        academic_score += 0.10
    if 15 < avg_tblocks < 60:
        academic_score += 0.10
    if cmr_global > LATEX_CMR_RATIO_MIN:
        academic_score += 0.15
    academic_score = min(1.0, academic_score)

    avg_xcov = total_x_coverage / n_pages_f
    is_multi = avg_xcov < TEXT_COVERAGE_MIN and avg_tblocks > 15
    scanned_ratio = scanned_count / n_pages_f

    min_touni = min((p.tounicode_coverage for p in all_pages), default=1.0)
    min_lex = min((p.lexical_sanity for p in all_pages), default=1.0)

    # Native text dùng được không? Đây là câu hỏi quan trọng nhất của bước này:
    # mọi tầng sau đều phụ thuộc vào câu trả lời (docs/01 §7.2).
    native_ok = (
        scanned_ratio < 0.50
        and garbled_count < n_pages_f / 3
        and min_lex >= 0.55
    )

    issues: list[Issue] = [i for p in all_pages for i in p.issues]

    return InspectionReport(
        n_pages=n_pages,
        pages=all_pages,
        scanned_pages=scanned_count,
        scanned_page_ratio=scanned_ratio,
        pages_with_garbled=garbled_count,
        cmr_ratio_global=cmr_global,
        type3_ratio_global=type3_global,
        math_font_ratio_global=math_global,
        has_type3_anywhere=any(p.has_type3 for p in all_pages),
        total_unique_fonts=len(all_fonts),
        all_fonts_global=all_fonts,
        avg_text_coverage=avg_xcov,
        avg_text_blocks_per_page=avg_tblocks,
        is_multi_column_suspected=is_multi,
        min_tounicode_coverage=min_touni,
        min_lexical_sanity=min_lex,
        latex_origin=latex_origin,
        academic_score=academic_score,
        native_text_usable=native_ok,
        issues=issues,
    )
