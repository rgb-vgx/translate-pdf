"""Test cho Inspector.

Inspector nhận RawExtraction — kiểu của domain — nên test dựng thẳng fixture,
không cần mock fitz.Document/Page nữa. Trước đây test phải giả lập chính cấu
trúc dict của PyMuPDF, tức là test khoá chặt domain vào một thư viện bên thứ ba
và che mất chỗ rò rỉ kiến trúc.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app.domain.document.inspector import (  # noqa: E402
    InspectionReport,
    PageInspection,
    _classify_font,
    inspect,
    inspect_page,
)
from app.domain.ir.enums import IssueCode  # noqa: E402
from app.domain.ir.geometry import Size  # noqa: E402
from app.domain.ports import RawExtraction  # noqa: E402

A4 = Size(width=612, height=792)


# --------------------------------------------------------------------------- #
# Fixture builders — dựng RawExtraction, không mock thư viện nào
# --------------------------------------------------------------------------- #


def span(text: str, font: str = "CMR10", size: float = 10.0,
         bbox: tuple[float, float, float, float] = (100, 100, 500, 112)) -> dict:
    return {"text": text, "font": font, "size": size, "flags": 0,
            "color": 0, "bbox": list(bbox), "bold": False, "italic": False, "mono": False}


def line(text: str, font: str = "CMR10", size: float = 10.0,
         y0: float = 100, y1: float = 112, x0: float = 100, x1: float = 500,
         spans: list[dict] | None = None) -> dict:
    if spans is None:
        spans = [span(text, font=font, size=size, bbox=(x0, y0, x1, y1))]
    return {"bbox": [x0, y0, x1, y1], "wmode": 0, "spans": spans}


def text_block(lines: list[dict],
               bbox: tuple[float, float, float, float] = (100, 100, 500, 200)) -> dict:
    return {"type": "text", "bbox": list(bbox), "number": 0, "lines": lines}


def image_block(bbox: tuple[float, float, float, float] = (100, 100, 500, 300)) -> dict:
    return {"type": "image", "bbox": list(bbox), "number": 0, "asset_id": "img0"}


def page(blocks: list[dict], *, number: int = 0, size: Size = A4, **quality) -> RawExtraction:
    chars = sum(
        len(s.get("text", ""))
        for b in blocks if b.get("type") == "text"
        for l in b.get("lines", []) for s in l.get("spans", [])
    )
    return RawExtraction(page=number, size=size, blocks=blocks, char_count=chars, **quality)


# --------------------------------------------------------------------------- #
# Phân loại font
# --------------------------------------------------------------------------- #


def test_classify_font_cmr() -> None:
    assert _classify_font("CMR10") == "cmr"
    assert _classify_font("ABCDEF+CMR10") == "cmr"
    assert _classify_font("CMBX10") == "cmr"


def test_classify_font_math() -> None:
    assert _classify_font("CMMI7") == "math"
    assert _classify_font("CMSY10") == "math"


def test_math_font_checked_before_cmr() -> None:
    """CMMI vừa khớp tiền tố 'cm' vừa là font toán — thứ tự kiểm tra quan trọng."""
    assert _classify_font("CMMI10") == "math"
    assert _classify_font("CMSY7") == "math"


def test_classify_font_type3() -> None:
    assert _classify_font("Type3") == "type3"


def test_classify_font_other() -> None:
    assert _classify_font("Helvetica") == "other"
    assert _classify_font("TimesNewRoman") == "other"


# --------------------------------------------------------------------------- #
# inspect_page
# --------------------------------------------------------------------------- #


def test_single_text_page() -> None:
    p = page([
        text_block([line("Hello world", font="CMR10")], bbox=(100, 100, 500, 112)),
        text_block([line("Second paragraph", font="CMBX10")], bbox=(100, 120, 500, 132)),
    ])
    rep = inspect([p])
    assert rep.n_pages == 1
    assert rep.cmr_ratio_global == pytest.approx(1.0)
    assert rep.latex_origin > 0.9
    assert rep.native_text_usable is True
    assert rep.scanned_page_ratio == 0.0


def test_text_plus_images() -> None:
    p = page([
        text_block([line("Some text")]),
        image_block(bbox=(200, 300, 400, 500)),
        image_block(bbox=(200, 550, 400, 750)),
    ])
    rep = inspect([p])
    assert rep.pages[0].image_count == 2
    assert rep.pages[0].image_area_ratio > 0


def test_scanned_page() -> None:
    """Không text block, chỉ một ảnh phủ cả trang."""
    rep = inspect([page([image_block(bbox=(0, 0, 612, 792))])])
    assert rep.pages[0].text_chars == 0
    assert rep.scanned_pages == 1
    assert rep.scanned_page_ratio == 1.0


def test_quality_metrics_come_from_extraction() -> None:
    """Inspector KHÔNG tự đo ToUnicode — nó tiêu thụ số đo của tier 1."""
    p = page([text_block([line("abc")])], tounicode_coverage=0.42,
             lexical_sanity=0.31, type3_ratio=0.9, garbled_ratio=0.15)
    insp = inspect_page(p)
    assert insp.tounicode_coverage == pytest.approx(0.42)
    assert insp.lexical_sanity == pytest.approx(0.31)
    assert insp.type3_ratio == pytest.approx(0.9)
    assert insp.has_garbled_text is True
    assert insp.has_type3 is True


def test_garbled_page_raises_issue_not_exception() -> None:
    """Nguyên tắc P6: bất thường thành Issue, không thành exception."""
    insp = inspect_page(page([text_block([line("abc")])], garbled_ratio=0.5))
    codes = {i.code for i in insp.issues}
    assert IssueCode.TEXT_GARBLED in codes


def test_low_tounicode_raises_issue() -> None:
    insp = inspect_page(page([text_block([line("abc")])], tounicode_coverage=0.1))
    assert IssueCode.TOUNICODE_MISSING in {i.code for i in insp.issues}


def test_invalid_page_size_is_reported_not_raised() -> None:
    p = RawExtraction(page=0, size=Size(width=0.001, height=0.001), blocks=[])
    insp = inspect_page(p)
    assert IssueCode.PAGE_SIZE_INVALID in {i.code for i in insp.issues}


def test_malformed_blocks_do_not_crash() -> None:
    """PDF là untrusted input — block dị dạng không được làm chết pipeline."""
    p = RawExtraction(page=0, size=A4, blocks=[
        {"type": "text", "bbox": [0, 0, 10, 10], "lines": [{"spans": [{"size": "không-phải-số"}]}]},
        {"type": "text"},  # thiếu hẳn bbox và lines
    ])
    insp = inspect_page(p)
    assert isinstance(insp, PageInspection)


def test_empty_page() -> None:
    rep = inspect([page([])])
    assert rep.n_pages == 1
    assert rep.pages[0].text_chars == 0
    assert rep.pages[0].image_count == 0


def test_no_pages_at_all() -> None:
    rep = inspect([])
    assert rep.n_pages == 0
    assert isinstance(rep, InspectionReport)


# --------------------------------------------------------------------------- #
# latex_origin — noisy-OR
# --------------------------------------------------------------------------- #


def test_latex_origin_high_for_computer_modern() -> None:
    """Paper toàn Computer Modern phải gần 1.0, không phải 0.45.

    Đây là hồi quy cho lỗi cũ: công thức tổng có trọng số nén thang điểm khiến
    mọi ngưỡng downstream (docs/01 dùng 0.6) không bao giờ chạm tới.
    """
    p = page([
        text_block([line("LaTeX document", font="CMR10")]),
        text_block([line("Math inline", font="CMMI10")]),
    ])
    rep = inspect([p])
    assert rep.latex_origin > 0.90


def test_latex_origin_low_for_office_fonts() -> None:
    p = page([
        text_block([line("Arial document", font="ArialMT")]),
        text_block([line("Times paragraph", font="TimesNewRoman")]),
    ])
    rep = inspect([p])
    assert rep.latex_origin < 0.2


def test_latex_origin_single_strong_signal_is_enough() -> None:
    """Noisy-OR: một nhân chứng mạnh là đủ, không cần cả ba tín hiệu."""
    only_type3 = inspect([page([text_block([line("x", font="Type3Font")])])])
    assert only_type3.latex_origin > 0.8


def test_latex_signals_do_not_cancel_out() -> None:
    """Thêm tín hiệu LaTeX không bao giờ được LÀM GIẢM điểm."""
    cmr_only = inspect([page([text_block([line("a", font="CMR10")])])]).latex_origin
    cmr_math = inspect([page([
        text_block([line("a", font="CMR10")]),
        text_block([line("b", font="CMMI10")]),
    ])]).latex_origin
    assert cmr_math >= cmr_only - 1e-9


# --------------------------------------------------------------------------- #
# Tổng hợp nhiều trang
# --------------------------------------------------------------------------- #


def test_multi_page_scanned_ratio() -> None:
    pages = [page([text_block([line(f"Page {i} content")])], number=i) for i in range(2)]
    pages += [page([image_block(bbox=(0, 0, 612, 792))], number=i) for i in (2, 3)]
    rep = inspect(pages)
    assert rep.n_pages == 4
    assert rep.scanned_pages == 2
    assert rep.scanned_page_ratio == 0.5
    assert rep.native_text_usable is False  # 0.5 không < 0.5


def test_native_text_unusable_when_lexical_low() -> None:
    """Text có mặt nhưng là chuỗi rác -> phải escalate, không được im lặng dịch."""
    pages = [page([text_block([line("zzz")])], number=i, lexical_sanity=0.1) for i in range(3)]
    rep = inspect(pages)
    assert rep.min_lexical_sanity == pytest.approx(0.1)
    assert rep.native_text_usable is False


def test_issues_bubble_up_to_report() -> None:
    pages = [page([text_block([line("a")])], number=i, garbled_ratio=0.4) for i in range(2)]
    rep = inspect(pages)
    assert rep.pages_with_garbled == 2
    assert IssueCode.TEXT_GARBLED in {i.code for i in rep.issues}


def test_fonts_aggregated_across_pages() -> None:
    pages = [
        page([text_block([line("a", font="CMR10")])], number=0),
        page([text_block([line("b", font="CMBX12")])], number=1),
    ]
    rep = inspect(pages)
    assert set(rep.all_fonts_global) == {"CMR10", "CMBX12"}
    assert rep.total_unique_fonts == 2


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
