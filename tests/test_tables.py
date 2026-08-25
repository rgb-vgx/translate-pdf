"""Test cho table extractor.

Mỗi test là hồi quy cho một cách hỏng CỤ THỂ đã gặp khi dựng module này trên
bảng thật của bài NIPS 2017 — tất cả đều cho ra bảng "có vẻ chạy" nhưng sai:

    45 cột   vì 44 đoạn kẻ dọc trùng nhau ở 2 vị trí x không được gộp
    18 cột   vì lấy "hàng nhiều span nhất" làm mốc — hoá ra là hàng VỤN nhất
     3 cột   vì tin đường kẻ dọc trong khi đó chỉ là viền ngoài
     3 bảng giả ở trang 3 vì GẠCH PHÂN SỐ trong công thức cũng là đường kẻ ngang
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app.domain.ir.geometry import BBox  # noqa: E402
from app.domain.ir.inline import plain_text  # noqa: E402
from app.parsers.pdf.tables import (  # noqa: E402
    MIN_REGION_HEIGHT_PT,
    MIN_REGION_WIDTH_PT,
    TableRegion,
    _column_boundaries,
    _consolidate_vrules,
    _group_row_cells,
    _is_numeric,
    build_table_element,
)


def span(text: str, x0: float, x1: float, y0: float = 100.0, size: float = 10.0) -> dict:
    return {"text": text, "bbox": [x0, y0, x1, y0 + size], "font": "CMR10",
            "size": size, "flags": 0, "bold": False, "italic": False, "mono": False}


def block(spans: list[dict]) -> dict:
    xs = [s["bbox"] for s in spans]
    return {
        "type": "text",
        "bbox": [min(b[0] for b in xs), min(b[1] for b in xs),
                 max(b[2] for b in xs), max(b[3] for b in xs)],
        "lines": [{"bbox": [0, 0, 0, 0], "spans": spans}],
    }


# --------------------------------------------------------------------------- #
# Gom span thành ô
# --------------------------------------------------------------------------- #


def test_tight_spans_become_one_cell() -> None:
    """'O(n2 · d)' được LaTeX vẽ thành 6 span rời — phải là MỘT ô.

    Không gom trước khi suy cột thì hàng vụn nhất quyết định số cột: Bảng 1 ra
    18 cột thay vì 4.
    """
    row = [span("O(", 100, 108), span("n", 108, 113), span("2", 113, 117),
           span("·", 118, 123), span("d", 124, 129), span(")", 129, 133)]
    assert len(_group_row_cells(row)) == 1


def test_wide_gap_splits_cells() -> None:
    row = [span("Model", 100, 140), span("BLEU", 200, 240)]
    assert len(_group_row_cells(row)) == 2


# --------------------------------------------------------------------------- #
# Đường kẻ dọc
# --------------------------------------------------------------------------- #


def test_duplicate_rule_segments_are_consolidated() -> None:
    """PDF vẽ một đường kẻ dọc thành nhiều đoạn ngắn, mỗi hàng một đoạn.

    Trên Bảng 3, hai đường kẻ xuất hiện thành 44 đoạn -> đếm thô ra 45 cột.
    """
    region = BBox(x0=100, y0=100, x1=500, y1=300)
    segs = [(140.1, 100 + i * 10, 110 + i * 10, "v") for i in range(20)]
    segs += [(397.3, 100 + i * 10, 110 + i * 10, "v") for i in range(20)]
    assert _consolidate_vrules(segs, region) == pytest.approx([140.1, 397.3])


def test_short_rule_is_not_a_column_boundary() -> None:
    """Đoạn kẻ ngắn là gạch trang trí, không phải vách ngăn cột."""
    region = BBox(x0=100, y0=100, x1=500, y1=300)
    assert _consolidate_vrules([(250.0, 100, 112, "v")], region) == []


def test_rules_ignored_when_they_cannot_explain_content() -> None:
    """Không thể có 13 ô trên một hàng nếu bảng chỉ có 3 cột.

    Hai đường kẻ của Bảng 3 là VIỀN NGOÀI khối giữa; tin chúng thì 13 cột số
    liệu dồn hết vào một ô.
    """
    region = BBox(x0=100, y0=100, x1=500, y1=300)
    dense = [[span(str(i), 100 + i * 28, 118 + i * 28)] for i in range(13)]
    bounds = _column_boundaries([dense], region, vrules=[140.1, 397.3])
    assert len(bounds) - 1 > 3, "đường kẻ không giải thích được nội dung thì phải bỏ qua"


def test_rules_are_used_when_consistent() -> None:
    region = BBox(x0=100, y0=100, x1=500, y1=300)
    row = [[span("a", 110, 130)], [span("b", 250, 270)], [span("c", 420, 440)]]
    bounds = _column_boundaries([row], region, vrules=[200.0, 400.0])
    assert bounds == [100.0, 200.0, 400.0, 500.0]


# --------------------------------------------------------------------------- #
# Ranh giới cột theo khoảng chồng nhau
# --------------------------------------------------------------------------- #


def test_columns_from_overlapping_intervals() -> None:
    """Ô cùng cột luôn chồng khoảng x, kể cả khi căn trái/phải khác nhau.

        'N'   146-154      'd'   167-172
        '6'   148-153      '512' 171-186
    """
    region = BBox(x0=110, y0=100, x1=200, y1=200)
    rows = [
        [[span("N", 146, 154)], [span("d", 167, 172)]],
        [[span("6", 148, 153)], [span("512", 171, 186)]],
    ]
    assert len(_column_boundaries(rows, region, [])) - 1 == 2


def test_wide_colspan_cell_does_not_glue_columns() -> None:
    """Ô tiêu đề gộp nhiều cột không được dùng để định ranh giới cột."""
    region = BBox(x0=100, y0=100, x1=300, y1=200)
    rows = [
        [[span("BLEU spanning header", 110, 290)]],
        [[span("1.0", 110, 130)], [span("2.0", 200, 220)]],
        [[span("3.0", 110, 130)], [span("4.0", 200, 220)]],
    ]
    assert len(_column_boundaries(rows, region, [])) - 1 == 2


# --------------------------------------------------------------------------- #
# Dựng TableElement
# --------------------------------------------------------------------------- #


def test_build_simple_grid() -> None:
    spans = []
    for r in range(3):
        y = 100 + r * 20
        spans += [span("Model" if r == 0 else f"m{r}", 100, 140, y),
                  span("BLEU" if r == 0 else f"{r}.5", 200, 240, y)]
    region = TableRegion(bbox=BBox(x0=95, y0=95, x1=250, y1=165))
    t = build_table_element(region, [block(spans)], page=0, element_id="t0", reading_order=5)
    assert t is not None
    assert t.n_cols == 2
    assert plain_text(t.cell_at(0, 0).content).strip() == "Model"
    assert t.header_rows == 1 and t.cell_at(0, 0).is_header


def test_no_overlapping_cells_are_produced() -> None:
    """TableElement raise nếu ô chồng nhau — builder không được tạo ra tình huống đó."""
    spans = []
    for r in range(4):
        y = 100 + r * 15
        spans.append(span("wide header spanning" if r == 0 else f"v{r}", 100, 290 if r == 0 else 140, y))
        if r:
            spans.append(span(f"w{r}", 200, 240, y))
    region = TableRegion(bbox=BBox(x0=95, y0=95, x1=300, y1=170))
    t = build_table_element(region, [block(spans)], page=0, element_id="t1", reading_order=0)
    assert t is not None  # validator của TableElement đã chạy và không raise


def test_returns_none_for_non_table_region() -> None:
    region = TableRegion(bbox=BBox(x0=0, y0=0, x1=50, y1=20))
    assert build_table_element(region, [block([span("x", 1, 9, 1)])], page=0,
                               element_id="t2", reading_order=0) is None


# --------------------------------------------------------------------------- #
# Tiện ích
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("text,expected", [
    ("4.92", True), ("100", True), ("1,024", True), ("25%", True),
    ("base", False), ("d model", False), ("×106", False), ("", False),
])
def test_is_numeric(text: str, expected: bool) -> None:
    assert _is_numeric(text) is expected


def test_region_size_floor_blocks_fraction_bars() -> None:
    """Gạch phân số trong công thức cũng là đường kẻ ngang — trên bài NIPS 2017
    chúng sinh ra ba 'bảng' cỡ 23x2 point."""
    assert MIN_REGION_WIDTH_PT > 23 and MIN_REGION_HEIGHT_PT > 2


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
