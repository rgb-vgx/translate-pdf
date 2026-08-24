"""Test cho column-flow layout engine.

Ví dụ trung tâm là đúng problem.md §13:
    "Hello world" -> "Xin chào thế giới, đây là một câu dài hơn rất nhiều"
không thể vẽ vào cùng một bbox.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app.domain.ir.enums import IssueCode  # noqa: E402
from app.domain.ir.geometry import BBox  # noqa: E402
from app.rendering.fitting import (  # noqa: E402
    DEFAULT_POLICY,
    ApproxMeasurer,
    FlowItem,
    Relaxation,
    choose_strategy,
    flow_column,
    flow_columns,
    growth_estimate,
    measure_item,
    relaxation_ladder,
    wrap_text,
)

M = ApproxMeasurer()
COL = BBox(x0=72, y0=72, x1=294, y1=720)  # cột trái A4, cao 648pt


def para(pid: str, words: int, *, size: float = 10.0, **kw) -> FlowItem:
    return FlowItem(id=pid, text=" ".join(["lorem"] * words), font_size=size, **kw)


# --------------------------------------------------------------------------- #
# Ngắt dòng
# --------------------------------------------------------------------------- #


def test_wrap_respects_width() -> None:
    lines = wrap_text("the quick brown fox jumps over the lazy dog " * 4,
                      width=200.0, measurer=M, font_key="serif", size=10.0)
    assert len(lines) > 1
    for ln in lines:
        assert M.text_width(ln, "serif", 10.0) <= 200.0 + 1e-6


def test_long_word_is_not_cut() -> None:
    """URL/định danh: thà tràn ngang còn hơn cắt sai."""
    url = "https://example.org/a/very/long/path/that/exceeds/the/column/width"
    lines = wrap_text(url, width=80.0, measurer=M, font_key="serif", size=10.0)
    assert lines == [url]


def test_first_indent_reduces_first_line_width() -> None:
    text = " ".join(["word"] * 40)
    plain = wrap_text(text, 200.0, M, font_key="serif", size=10.0)
    indented = wrap_text(text, 200.0, M, font_key="serif", size=10.0, first_indent=60.0)
    assert len(indented[0]) < len(plain[0])


# --------------------------------------------------------------------------- #
# Thang nới lỏng
# --------------------------------------------------------------------------- #


def test_ladder_is_sorted_by_penalty_and_starts_at_identity() -> None:
    ladder = relaxation_ladder()
    assert ladder[0] == Relaxation()
    penalties = [r.penalty() for r in ladder]
    assert penalties == sorted(penalties)


def test_heading_font_shrink_is_penalized_more() -> None:
    r = Relaxation(font_scale=0.90)
    assert r.penalty(is_heading=True) > r.penalty(is_heading=False)


def test_space_compression_is_cheapest_lever() -> None:
    """Bậc 1 (nén khoảng cách) phải rẻ hơn bậc 4 (giảm font)."""
    assert Relaxation(space_scale=0.6).penalty() < Relaxation(font_scale=0.94).penalty()


# --------------------------------------------------------------------------- #
# Flow một cột
# --------------------------------------------------------------------------- #


def test_content_that_fits_is_left_untouched() -> None:
    items = [para(f"p{i}", 40, space_before=6.0) for i in range(4)]
    plan = flow_column(items, COL, M)
    assert plan.fits
    assert plan.relaxation == Relaxation()  # không nới lỏng gì cả
    assert [p.font_size for p in plan.placed] == [10.0] * 4


def test_items_are_stacked_without_overlap() -> None:
    items = [para(f"p{i}", 50, space_before=8.0) for i in range(5)]
    plan = flow_column(items, COL, M)
    for a, b in zip(plan.placed, plan.placed[1:]):
        assert b.bbox.y0 >= a.bbox.y1 - 1e-6


def test_mild_overflow_is_absorbed_by_relaxation() -> None:
    """Vừa hơi tràn -> engine nén, KHÔNG đẩy sang cột khác."""
    items = [para(f"p{i}", 52, space_before=10.0) for i in range(7)]
    natural = growth_estimate(items, [COL], M)
    assert 1.0 < natural < 1.20, f"kịch bản test sai: growth={natural:.2f}"
    plan = flow_column(items, COL, M)
    assert plan.fits
    assert plan.relaxation != Relaxation()


def test_uniform_relaxation_across_column() -> None:
    """ADR-5: mọi khối trong một cột dùng CHUNG một mức nới lỏng."""
    items = [para(f"p{i}", 52, space_before=10.0) for i in range(7)]
    plan = flow_column(items, COL, M)
    sizes = {round(p.font_size, 4) for p in plan.placed}
    assert len(sizes) == 1, f"cột có nhiều cỡ chữ: {sizes}"


def test_never_truncates_content_pushes_to_overflow() -> None:
    """Nguyên tắc P6: không cắt bớt nội dung, bao giờ."""
    items = [para(f"p{i}", 200) for i in range(12)]
    plan = flow_column(items, COL, M)
    assert not plan.fits
    assert len(plan.placed) + len(plan.overflow) == len(items)
    assert {p.id for p in plan.placed} | {o.id for o in plan.overflow} == {i.id for i in items}


def test_font_never_goes_below_floor() -> None:
    items = [para(f"p{i}", 300, size=8.0) for i in range(10)]
    plan = flow_column(items, COL, M)
    for p in plan.placed:
        assert p.font_size >= DEFAULT_POLICY.min_font_size


def test_shrink_limit_is_reported() -> None:
    items = [para(f"p{i}", 250) for i in range(12)]
    plan = flow_column(items, COL, M)
    assert any(i.code is IssueCode.SHRINK_LIMIT_REACHED for i in plan.issues)


def test_heading_orphan_control() -> None:
    """Heading không được đứng một mình ở cuối cột."""
    short = BBox(x0=72, y0=72, x1=294, y1=210)
    items = [
        para("body", 40),
        FlowItem(id="head", text="4 Experiments", font_size=13.0, is_heading=True,
                 keep_with_next=True, space_before=10.0),
        para("after", 60),
    ]
    plan = flow_column(items, short, M)
    placed_ids = [p.id for p in plan.placed]
    if "head" in placed_ids:
        assert "after" in placed_ids  # nếu heading vào thì phần thân phải theo
    else:
        assert {o.id for o in plan.overflow} >= {"head", "after"}


def test_fixed_height_item_is_not_wrapped() -> None:
    fig = FlowItem(id="fig", text="", fixed_height=180.0)
    lines, size, lh, h = measure_item(fig, COL.width, Relaxation(), M)
    assert lines == [] and h == 180.0


# --------------------------------------------------------------------------- #
# Nhiều cột
# --------------------------------------------------------------------------- #


def test_overflow_spills_into_next_column() -> None:
    left = BBox(x0=72, y0=72, x1=294, y1=720)
    right = BBox(x0=318, y0=72, x1=540, y1=720)
    items = [para(f"p{i}", 120, space_before=8.0) for i in range(12)]
    res = flow_columns(items, [left, right], M)
    assert len(res.columns) == 2
    assert res.columns[1].placed, "cột phải phải nhận phần tràn"
    all_ids = {p.id for c in res.columns for p in c.placed} | {u.id for u in res.unplaced}
    assert all_ids == {i.id for i in items}


def test_unplaced_signals_need_for_extra_page() -> None:
    left = BBox(x0=72, y0=72, x1=294, y1=300)
    right = BBox(x0=318, y0=72, x1=540, y1=300)
    items = [para(f"p{i}", 200) for i in range(10)]
    res = flow_columns(items, [left, right], M)
    assert res.unplaced, "phải báo cần trang phụ thay vì âm thầm bỏ nội dung"


def test_columns_relax_independently() -> None:
    """Một cột chật không được ép cột thoáng phải co theo."""
    left = BBox(x0=72, y0=72, x1=294, y1=720)
    right = BBox(x0=318, y0=72, x1=540, y1=720)
    items = [para(f"p{i}", 52, space_before=10.0) for i in range(7)] + [para("tail", 20)]
    res = flow_columns(items, [left, right], M)
    if res.columns[1].placed:
        assert res.columns[1].relaxation.font_scale >= res.columns[0].relaxation.font_scale


# --------------------------------------------------------------------------- #
# Bài toán gốc trong problem.md §13
# --------------------------------------------------------------------------- #


def test_hello_world_expansion_case() -> None:
    box = BBox(x0=72, y0=72, x1=200, y1=90)
    en = FlowItem(id="x", text="Hello world", font_size=10.0)
    vi = FlowItem(id="x", text="Xin chào thế giới, đây là một câu dài hơn rất nhiều",
                  font_size=10.0)

    _, _, _, h_en = measure_item(en, box.width, Relaxation(), M)
    _, _, _, h_vi = measure_item(vi, box.width, Relaxation(), M)
    assert h_vi > h_en, "bản dịch phải cần nhiều chiều cao hơn"
    assert h_vi > box.height, "không thể nhét vào bbox gốc — đúng như bài toán mô tả"

    # ...nhưng trong một cột có chỗ thì flow xử lý được mà không mất chữ
    plan = flow_column([vi], BBox(x0=72, y0=72, x1=200, y1=200), M)
    assert plan.fits
    assert " ".join(plan.placed[0].lines).replace("  ", " ") == vi.text


# --------------------------------------------------------------------------- #
# Chọn chiến lược
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "growth,free,graphic,expected",
    [
        (1.00, 0.12, 0.10, "B_INPLACE"),
        (1.15, 0.15, 0.10, "B_PLUS"),
        (1.60, 0.05, 0.50, "B_PLUS_SPILL"),
        (1.60, 0.05, 0.10, "C_REFLOW"),
        (1.15, 0.02, 0.05, "C_REFLOW"),
    ],
)
def test_strategy_selection(growth, free, graphic, expected) -> None:
    assert choose_strategy(growth, free, graphic) == expected


def test_growth_estimate_matches_reality() -> None:
    items = [para(f"p{i}", 100, space_before=6.0) for i in range(10)]
    growth = growth_estimate(items, [COL], M)
    plan = flow_column(items, COL, M)
    if growth > 1.30:
        assert not plan.fits
    if growth < 0.95:
        assert plan.fits and plan.relaxation == Relaxation()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
