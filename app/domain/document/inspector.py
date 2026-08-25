"""Inspector — phân tích PDF ở mức thấp, xuất feature vector cho Classifier.

Inspector là bước đầu tiên của pipeline. Nó chạy trong sandbox, không network,
không GPU, chỉ đọc metadata và thống kê từ PageSource.

Output: InspectionReport — feature vector để Classifier quyết định ParserPlan.

Nguyên tắc P6: inspector không bao giờ raise exception. Mọi bất thường đều
được ghi nhận dưới dạng feature value (0 = không có, 1 = có) kèm Issue list.
"""

from __future__ import annotations

from typing import Sequence

from pydantic import BaseModel, Field

from app.domain.document.text_quality import garbled_ratio, lexical_sanity
from app.domain.ir.enums import IssueCode, ParserTier
from app.domain.ir.geometry import Size
from app.domain.ir.models import DocumentProfile, Issue
from app.domain.ports import PageSource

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
    """Tỉ lệ số span dùng Type3 font."""
    cmr_ratio: float = 0.0
    """Tỉ lệ số span dùng Computer Modern fonts."""
    math_font_ratio: float = 0.0
    math_span_count: int = 0

    # Layout
    min_font_size: float = 100.0
    max_font_size: float = 0.0
    avg_font_size: float = 0.0
    unique_font_sizes: int = 0

    # Quality
    tounicode_coverage: float = 1.0
    lexical_sanity: float = 1.0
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

    # Signal scores
    latex_origin: float = 0.0
    """0.0 = không phải LaTeX, 1.0 = chắc chắn LaTeX."""
    academic_score: float = 0.0
    """0.0 = không academic, 1.0 = chắc chắn academic."""
    native_text_usable: bool = True

    issues: list[Issue] = Field(default_factory=list)


def _classify_font(font_name: str) -> str:
    """Phân loại font name thành nhóm."""
    import re
    # Strip subset prefix like "ABCDEF+CMR10" -> "CMR10"
    low = re.sub(r"^[a-z]{6}\+", "", font_name.lower())

    # Type3 kiểm tra trước vì prefix dễ match nhầm
    if "type3" in low or low.startswith("type"):
        return "type3"

    # Math fonts: specific prefixes that don't overlap with CMR
    # (CMMI is a math font, but contains "cm" — check math BEFORE cmr)
    for mf in MATH_FONTS:
        if low.startswith(mf) or low == mf:
            return "math"

    # CMR fonts (includes Nimbus/TeXGyre which are LaTeX substitutes)
    for cf in CMR_FONTS:
        if low.startswith(cf) or low == cf:
            return "cmr"

    return "other"


def inspect_page(src: PageSource, page: int) -> PageInspection:
    """Phân tích một trang, trả về PageInspection."""
    from app.domain.ir.enums import Severity
    from app.domain.ir.models import Issue as IR_Issue

    size = src.page_size(page)

    insp = PageInspection(
        page=page,
        size=size,
    )

    page_width = size.width
    if page_width <= 0:
        insp.issues.append(IR_Issue(code=IssueCode.PAGE_SIZE_INVALID, severity=Severity.WARNING))
        return insp

    # Extract raw data
    # Try to get font info via the page source's underlying doc
    raw = getattr(src, "doc", None)
    if raw is None:
        return insp

    try:
        p = raw[page]
        text_dict = p.get_text("dict", flags=0) if hasattr(p, 'get_text') else {}
        blocks = text_dict.get("blocks", [])

        span_sizes: list[float] = []
        text_bboxes: list[tuple[float, float, float, float]] = []
        page_text_parts: list[str] = []

        for block in blocks:
            btype = block.get("type", -1)

            if btype == 1:  # image
                insp.image_count += 1
                iw = block.get("width", 0) or block.get("bbox", [0, 0, 0, 0])[2]
                ih = block.get("height", 0) or block.get("bbox", [0, 0, 0, 0])[3]
                bbox_b = block.get("bbox", [0, 0, 0, 0])
                img_w = bbox_b[2] - bbox_b[0]
                img_h = bbox_b[3] - bbox_b[1]
                if img_w > 0 and img_h > 0:
                    insp.image_area_ratio += (img_w * img_h) / max(1, page_width * size.height)
                continue

            if btype != 0:  # skip non-text, non-image
                continue

            insp.text_blocks += 1
            bbox = block.get("bbox", [0, 0, 0, 0])
            text_bboxes.append((bbox[0], bbox[1], bbox[2], bbox[3]))

            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    insp.spans_total += 1
                    text = span.get("text", "")
                    insp.text_chars += len(text)
                    sz = span.get("size", 10.0)
                    span_sizes.append(sz)
                    insp.min_font_size = min(insp.min_font_size, sz)
                    insp.max_font_size = max(insp.max_font_size, sz)

                    font = span.get("font", "")
                    if font:
                        insp.fonts_used[font] = insp.fonts_used.get(font, 0) + 1

                    cat = _classify_font(font)
                    if cat == "cmr":
                        insp.cmr_ratio += 1
                    elif cat == "math":
                        insp.math_span_count += 1
                        insp.math_font_ratio += 1
                    elif cat == "type3":
                        insp.has_type3 = True
                        insp.type3_ratio += 1

                    # Gom text để đo chất lượng sau khi duyệt xong trang.
                    # KHÔNG dùng `ord(c) > 0xFFFD`: biểu thức đó bỏ sót chính
                    # U+FFFD và báo nhầm mọi emoji/CJK mở rộng.
                    page_text_parts.append(text)

        # Chất lượng text — đo thật, không để mặc định 1.0.
        # (tounicode_coverage được đo chính xác ở extractor, nơi đọc được font xref)
        page_text = " ".join(page_text_parts)
        insp.lexical_sanity = lexical_sanity(page_text)
        insp.has_garbled_text = garbled_ratio(page_text) > 0.02

        # Normalize ratios
        total_spans = max(1, insp.spans_total)
        insp.cmr_ratio = insp.cmr_ratio / total_spans
        insp.type3_ratio = insp.type3_ratio / total_spans
        insp.math_font_ratio = insp.math_font_ratio / total_spans
        insp.font_count = len(insp.fonts_used)

        # Average font size
        if span_sizes:
            insp.avg_font_size = sum(span_sizes) / len(span_sizes)
        insp.unique_font_sizes = len(set(round(s, 1) for s in span_sizes))

        # Text coverage
        if text_bboxes:
            xs = [b[0] for b in text_bboxes]
            xe = [b[2] for b in text_bboxes]
            insp.text_x_min = min(xs)
            insp.text_x_max = max(xe)
            if page_width > 0:
                insp.text_x_coverage = (insp.text_x_max - insp.text_x_min) / page_width
            # Area ratio
            total_text_area = sum(
                (b[2] - b[0]) * (b[3] - b[1])
                for b in text_bboxes
            )
            insp.text_area_ratio = total_text_area / max(1, page_width * size.height)

    except Exception as e:
        insp.issues.append(IR_Issue(
            code=IssueCode.INSPECTION_ERROR,
            severity=Severity.WARNING,
            message=f"Error inspecting page {page}: {e}",
        ))

    return insp


def inspect(src: PageSource) -> InspectionReport:
    """Full inspection toàn bộ tài liệu.

    Args:
        src: PageSource (PDF đã mở).

    Returns:
        InspectionReport với feature vector đầy đủ.
    """
    n_pages = src.page_count()
    all_pages: list[PageInspection] = []
    all_fonts: dict[str, int] = {}

    scanned_count = 0
    garbled_count = 0
    total_cmr = 0
    total_type3 = 0
    total_math = 0
    total_spans_all = 0
    total_text_blocks = 0
    total_x_coverage = 0.0

    for i in range(n_pages):
        p = inspect_page(src, i)
        all_pages.append(p)

        # Aggregate
        if p.text_chars < SCANNED_CHAR_THRESHOLD and p.image_area_ratio > SCANNED_IMAGE_AREA_RATIO:
            scanned_count += 1
        elif p.text_blocks == 0 and p.image_count > 0:
            # Trang có ảnh nhưng không text block nào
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
    n_pages_f = max(1, n_pages)

    # Tính latex_origin score
    cmr_global = total_cmr / denom
    type3_global = total_type3 / denom
    math_global = total_math / denom

    # LaTeX: noisy-OR chứ KHÔNG phải tổng có trọng số.
    # Mỗi tín hiệu là một "nhân chứng" độc lập — chỉ cần MỘT tín hiệu mạnh là đủ
    # kết luận, và các tín hiệu không bù trừ cho nhau. Với tổng có trọng số, một
    # paper dùng 100% font Computer Modern chỉ đạt 0.45, khiến mọi ngưỡng
    # downstream (docs/01 dùng 0.6) hiểu sai. Xem docs/01-classification.md §6.
    _p_not = (
        (1.0 - 0.92 * min(1.0, cmr_global / 0.30))
        * (1.0 - 0.85 * min(1.0, type3_global / 0.05))
        * (1.0 - 0.60 * min(1.0, math_global / 0.02))
    )
    latex_origin = 1.0 - _p_not

    # Academic score heuristic
    academic_score = latex_origin * 0.6
    if n_pages > 3:
        academic_score += 0.10  # academic papers usually 5+ pages
    avg_tblocks = total_text_blocks / n_pages_f
    if avg_tblocks > 15 and avg_tblocks < 60:
        academic_score += 0.10  # denser blocks = academic density
    if cmr_global > LATEX_CMR_RATIO_MIN:
        academic_score += 0.15

    academic_score = min(1.0, academic_score)

    # Multi-column suspicion
    avg_xcov = total_x_coverage / n_pages_f
    is_multi = avg_xcov < TEXT_COVERAGE_MIN and avg_tblocks > 15

    # Scanned ratio
    scanned_ratio = scanned_count / n_pages_f

    # Native text usable?
    native_ok = scanned_ratio < 0.50 and garbled_count < n_pages / 3

    report = InspectionReport(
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
        latex_origin=latex_origin,
        academic_score=academic_score,
        native_text_usable=native_ok,
    )

    return report
