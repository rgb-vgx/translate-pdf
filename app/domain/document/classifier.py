"""Classifier — quyết định PrimaryClass và DocumentProfile từ InspectionReport.

Đây là bước thứ hai của pipeline. Classifier là hàm THUẦN:
InspectionReport → DocumentProfile + PrimaryClass.

Nguyên tắc P5 (Deterministic first): classifier chỉ dùng heuristics,
không gọi model. Nếu không chắc chắn, nó chọn đường parser an toàn nhất.
"""

from __future__ import annotations

from app.domain.document.inspector import InspectionReport
from app.domain.ir.enums import PrimaryClass
from app.domain.ir.models import DocumentProfile, Issue

# --------------------------------------------------------------------------- #
# Thresholds
# --------------------------------------------------------------------------- #

SCANNED_DECISIVE_RATIO = 0.80
""">= 80% trang scanned → SCANNED_PDF."""
MIXED_LOWER_RATIO = 0.15
""">= 15% scanned → MIXED_PDF."""
LATEX_DECISIVE_SCORE = 0.35
"""LaTeX origin >= ngưỡng này → ACADEMIC_PDF."""
COMPLEX_DECISIVE_COLUMNS = 0.40
"""Nghi ngờ multi-column + academic → ACADEMIC_PDF."""
COMPLEX_TABLE_EQUATION_SCORE = 0.50
"""Nếu có table/equation suspicion → COMPLEX_TEXT_PDF."""


def classify_to_profile(report: InspectionReport) -> tuple[DocumentProfile, PrimaryClass]:
    """Classify dựa trên InspectionReport.

    Returns:
        (DocumentProfile, PrimaryClass) — profile đầy đủ thông tin và nhãn chính.
    """
    issues: list[Issue] = []
    signals: dict[str, float] = {}

    # ---------- Collect signals ----------
    signals["latex_origin"] = report.latex_origin
    signals["academic_score"] = report.academic_score
    signals["scanned_ratio"] = report.scanned_page_ratio
    signals["cmr_ratio"] = report.cmr_ratio_global
    signals["type3_ratio"] = report.type3_ratio_global
    signals["multi_column_suspected"] = 1.0 if report.is_multi_column_suspected else 0.0
    signals["avg_text_blocks"] = min(1.0, report.avg_text_blocks_per_page / 80.0)
    signals["unique_font_ratio"] = min(1.0, report.total_unique_fonts / 30.0)

    # ---------- Decision tree ----------
    has_tables = False
    has_equations = report.math_font_ratio_global > 0.02
    has_figures = any(p.image_count > 0 for p in report.pages)
    has_code = False
    n_columns = 1
    is_multi = report.is_multi_column_suspected
    native_ok = report.native_text_usable

    if is_multi:
        n_columns = 2  # heuristic

    scanned_ratio = report.scanned_page_ratio

    # Determine primary class
    if scanned_ratio >= SCANNED_DECISIVE_RATIO:
        primary = PrimaryClass.SCANNED_PDF
    elif scanned_ratio >= MIXED_LOWER_RATIO:
        primary = PrimaryClass.MIXED_PDF
    elif native_ok and report.latex_origin >= LATEX_DECISIVE_SCORE:
        primary = PrimaryClass.ACADEMIC_PDF
        has_tables = True  # academic papers often have tables
        if is_multi:
            n_columns = 2
    elif native_ok and is_multi:
        primary = PrimaryClass.COMPLEX_TEXT_PDF
        if n_columns < 2:
            n_columns = 2
    elif native_ok:
        primary = PrimaryClass.TEXT_PDF
    else:
        # Native text not usable, scanned but not decisive
        primary = PrimaryClass.MIXED_PDF

    profile = DocumentProfile(
        primary=primary,
        latex_origin=report.latex_origin,
        academic_score=report.academic_score,
        native_text_usable=native_ok and scanned_ratio < 0.5,
        is_multi_column=is_multi,
        n_columns=n_columns,
        has_tables=has_tables,
        has_equations=has_equations,
        has_figures=has_figures,
        has_code=has_code,
        scanned_page_ratio=scanned_ratio,
        signals=signals,
    )

    return profile, primary
