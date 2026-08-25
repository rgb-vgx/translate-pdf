"""Test cho Classifier.

Classifier là hàm THUẦN: InspectionReport → DocumentProfile.
Test bằng cách tạo InspectionReport giả và kiểm tra kết quả.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app.domain.document.classifier import classify_to_profile
from app.domain.document.inspector import InspectionReport, PageInspection
from app.domain.ir.enums import PrimaryClass
from app.domain.ir.geometry import Size


def make_report(
    latex_origin: float = 0.0,
    academic_score: float = 0.0,
    scanned_ratio: float = 0.0,
    cmr_ratio: float = 0.0,
    type3_ratio: float = 0.0,
    math_ratio: float = 0.0,
    is_multi: bool = False,
    native_ok: bool = True,
    n_pages: int = 5,
    avg_blocks: float = 20.0,
    has_images: bool = True,
) -> InspectionReport:
    return InspectionReport(
        n_pages=n_pages,
        pages=[PageInspection(
            page=i,
            size=Size(width=612, height=792),
            text_chars=2000,
            text_blocks=20,
            image_count=2 if has_images and i % 2 == 0 else 0,
        ) for i in range(n_pages)],
        scanned_pages=int(scanned_ratio * n_pages),
        scanned_page_ratio=scanned_ratio,
        cmr_ratio_global=cmr_ratio,
        type3_ratio_global=type3_ratio,
        math_font_ratio_global=math_ratio,
        has_type3_anywhere=type3_ratio > 0,
        latex_origin=latex_origin,
        academic_score=academic_score,
        native_text_usable=native_ok,
        is_multi_column_suspected=is_multi,
        avg_text_blocks_per_page=avg_blocks,
        avg_text_coverage=0.9 if not is_multi else 0.55,
    )


def test_text_pdf() -> None:
    """Text PDF đơn giản, không LaTeX, không multi-column."""
    report = make_report()
    profile, primary = classify_to_profile(report)
    assert primary is PrimaryClass.TEXT_PDF
    assert profile.native_text_usable is True
    assert profile.n_columns == 1


def test_academic_pdf() -> None:
    """Academic PDF: LaTeX origin cao."""
    report = make_report(latex_origin=0.65, cmr_ratio=0.45, type3_ratio=0.10, math_ratio=0.05)
    profile, primary = classify_to_profile(report)
    assert primary is PrimaryClass.ACADEMIC_PDF
    assert profile.latex_origin >= 0.35


def test_academic_pdf_with_two_columns() -> None:
    """Academic PDF 2 cột."""
    report = make_report(latex_origin=0.65, cmr_ratio=0.45, is_multi=True)
    profile, primary = classify_to_profile(report)
    assert primary is PrimaryClass.ACADEMIC_PDF
    assert profile.is_multi_column is True
    assert profile.n_columns >= 2


def test_scanned_pdf() -> None:
    """Scanned PDF: tỉ lệ scanned cao."""
    report = make_report(scanned_ratio=0.90, native_ok=False)
    profile, primary = classify_to_profile(report)
    assert primary is PrimaryClass.SCANNED_PDF
    assert profile.native_text_usable is False


def test_mixed_pdf() -> None:
    """Mixed PDF: một phần scanned."""
    report = make_report(scanned_ratio=0.30)
    profile, primary = classify_to_profile(report)
    assert primary is PrimaryClass.MIXED_PDF


def test_complex_text_pdf() -> None:
    """Complex text PDF: multi-column, không LaTeX."""
    report = make_report(is_multi=True, latex_origin=0.1)
    profile, primary = classify_to_profile(report)
    assert primary is PrimaryClass.COMPLEX_TEXT_PDF


def test_latex_origin_signal() -> None:
    """LaTeX origin score được truyền vào profile."""
    report = make_report(latex_origin=0.70, cmr_ratio=0.50)
    profile, _ = classify_to_profile(report)
    assert profile.latex_origin == pytest.approx(0.70)
    assert "latex_origin" in profile.signals


def test_signals_contain_key_metrics() -> None:
    """Signals có đầy đủ feature keys."""
    report = make_report(latex_origin=0.5, scanned_ratio=0.1, is_multi=True)
    profile, _ = classify_to_profile(report)
    for key in ("latex_origin", "scanned_ratio", "cmr_ratio", "multi_column_suspected"):
        assert key in profile.signals


def test_empty_document() -> None:
    """Tài liệu rỗng: không lỗi."""
    report = make_report(n_pages=0, latex_origin=0.0)
    profile, primary = classify_to_profile(report)
    assert primary is PrimaryClass.TEXT_PDF


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
