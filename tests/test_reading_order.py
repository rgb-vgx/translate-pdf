"""Test cho span-aware XY-cut.

Trường hợp kiểm chứng chính là đúng ví dụ trong problem.md §6, cộng thêm các
biến thể mà sort (y,x) hoặc (x,y) đều gãy.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app.domain.ir.geometry import BBox  # noqa: E402
from app.layout.reading_order import (  # noqa: E402
    LayoutBlock,
    LineBlock,
    detect_columns,
    detect_marginalia,
    evaluate_order,
    is_continuation,
    is_list_item,
    merge_lines_into_paragraphs,
    order_page,
)

PAGE_W, PAGE_H = 612.0, 792.0
L0, L1 = 72.0, 294.0  # cột trái
R0, R1 = 318.0, 540.0  # cột phải (gutter 294..318 = 24pt)


def blk(bid: str, x0, y0, x1, y1, *, kind="text", text="lorem ipsum dolor sit amet", size=10.0):
    return LayoutBlock(id=bid, bbox=BBox(x0=x0, y0=y0, x1=x1, y1=y1), text=text,
                       kind=kind, font_size=size)


def ids(res) -> list[str]:
    return [b.id for b in res.blocks]


# --------------------------------------------------------------------------- #


def test_two_column_basic() -> None:
    """problem.md §6: phải ra A B C D, không phải A C B D."""
    blocks = [
        blk("A", L0, 100, L1, 300),
        blk("B", L0, 310, L1, 500),
        blk("C", R0, 100, R1, 300),
        blk("D", R0, 310, R1, 500),
    ]
    res = order_page(blocks, PAGE_W, PAGE_H)
    assert ids(res) == ["A", "B", "C", "D"]
    assert res.confidence > 0.9
    assert not res.needs_escalation


def test_naive_sorts_would_fail_here() -> None:
    """Chứng minh bài toán là thật: cả hai cách sort đơn giản đều sai."""
    blocks = [
        blk("A", L0, 100, L1, 300),
        blk("B", L0, 310, L1, 500),
        blk("C", R0, 100, R1, 300),
        blk("D", R0, 310, R1, 500),
    ]
    by_yx = [b.id for b in sorted(blocks, key=lambda b: (b.bbox.y0, b.bbox.x0))]
    assert by_yx == ["A", "C", "B", "D"]  # sai
    assert ids(order_page(blocks, PAGE_W, PAGE_H)) == ["A", "B", "C", "D"]  # đúng


def test_academic_page_with_spanning_title_and_figure() -> None:
    """Layout academic thật: title 1 cột -> body 2 cột -> figure trải ngang -> body 2 cột.

    Đây là trường hợp sort (x, y) gãy hoàn toàn.
    """
    blocks = [
        blk("TITLE", L0, 60, R1, 90, text="Attention Is All You Need", size=17.0),
        blk("A", L0, 110, L1, 250),
        blk("B", L0, 260, L1, 380),
        blk("C", R0, 110, R1, 250),
        blk("D", R0, 260, R1, 380),
        blk("FIG", L0, 400, R1, 520, kind="figure", text=""),
        blk("CAP", L0, 524, R1, 540, kind="caption", text="Figure 1: The Transformer."),
        blk("E", L0, 560, L1, 700),
        blk("F", R0, 560, R1, 700),
    ]
    res = order_page(blocks, PAGE_W, PAGE_H)
    assert ids(res) == ["TITLE", "A", "B", "C", "D", "FIG", "CAP", "E", "F"]

    by_xy = [b.id for b in sorted(blocks, key=lambda b: (b.bbox.x0, b.bbox.y0))]
    assert by_xy != ids(res)  # sort (x,y) cho kết quả khác => nó sai


def test_wide_table_inside_column_is_not_a_band_separator() -> None:
    """Bảo vệ chống chặt vụn band: block rộng nhưng có block hẹp chồng theo y."""
    blocks = [
        blk("A", L0, 100, L1, 300),
        blk("WIDE", L0, 150, R1 - 30, 200, kind="table", text="wide-ish table"),
        blk("C", R0, 100, R1, 300),
    ]
    res = order_page(blocks, PAGE_W, PAGE_H)
    # WIDE chồng theo y với A và C nên không được coi là ranh giới band
    assert len(res.bands) == 1


def test_single_column_page() -> None:
    blocks = [blk(f"P{i}", 90, 100 + i * 60, 520, 150 + i * 60) for i in range(6)]
    res = order_page(blocks, PAGE_W, PAGE_H)
    assert ids(res) == [f"P{i}" for i in range(6)]
    cols = detect_columns(blocks, PAGE_W)
    assert len(cols) == 1


def test_three_columns() -> None:
    xs = [(60, 200), (226, 366), (392, 552)]
    blocks = [
        blk(f"c{ci}_{r}", x0, 100 + r * 100, x1, 180 + r * 100)
        for ci, (x0, x1) in enumerate(xs)
        for r in range(3)
    ]
    res = order_page(blocks, PAGE_W, PAGE_H)
    assert ids(res) == [f"c{ci}_{r}" for ci in range(3) for r in range(3)]


def test_figure_is_excluded_from_column_projection() -> None:
    """Sách giáo trình: hình đặt giữa trang, text bọc quanh. Không được sinh cột giả."""
    blocks = [
        blk("T1", 72, 100, 540, 160),
        blk("FIG", 220, 180, 400, 320, kind="figure", text=""),
        blk("T2", 72, 340, 540, 420),
    ]
    cols = detect_columns(blocks, PAGE_W)
    assert len(cols) == 1


def test_marginalia_detection_normalizes_page_numbers() -> None:
    pages = []
    for pno in range(6):
        pages.append((
            [
                LayoutBlock(id=f"h{pno}", bbox=BBox(x0=72, y0=30, x1=540, y1=44),
                            text="Proceedings of ACL 2024"),
                LayoutBlock(id=f"f{pno}", bbox=BBox(x0=290, y0=760, x1=320, y1=774),
                            text=f"{pno + 7}"),
                LayoutBlock(id=f"body{pno}", bbox=BBox(x0=72, y0=100, x1=540, y1=700),
                            text="nội dung khác nhau mỗi trang " * 3),
            ],
            PAGE_H,
        ))
    marginal = detect_marginalia(pages)
    assert {f"h{i}" for i in range(6)} <= marginal
    assert {f"f{i}" for i in range(6)} <= marginal  # số trang được chuẩn hoá thành "#"
    assert not any(f"body{i}" in marginal for i in range(6))


def test_marginal_blocks_are_pushed_last_not_deleted() -> None:
    """Nguyên tắc P6: không tầng nào được im lặng bỏ nội dung."""
    blocks = [blk("A", L0, 100, L1, 300), blk("C", R0, 100, R1, 300)]
    footer = blk("FOOT", 290, 760, 320, 774, text="7")
    footer.is_marginal = True
    res = order_page([*blocks, footer], PAGE_W, PAGE_H)
    assert ids(res) == ["A", "C", "FOOT"]
    assert len(res.blocks) == 3


def test_no_block_is_lost_by_banding() -> None:
    import random

    rnd = random.Random(1234)
    blocks = [
        blk(f"b{i}", rnd.uniform(60, 300), rnd.uniform(60, 700),
            rnd.uniform(320, 552), rnd.uniform(710, 760))
        for i in range(40)
    ]
    for i, b in enumerate(blocks):
        b.bbox = BBox(x0=b.bbox.x0, y0=min(b.bbox.y0, 700), x1=b.bbox.x1,
                      y1=max(b.bbox.y0 + 10, min(b.bbox.y1, 770)))
    res = order_page(blocks, PAGE_W, PAGE_H)
    assert {b.id for b in res.blocks} == {b.id for b in blocks}


# --------------------------------------------------------------------------- #
# Gộp dòng thành đoạn
# --------------------------------------------------------------------------- #


def line(lid, y, text, *, x0=72.0, x1=294.0, size=10.0):
    return LineBlock(id=lid, bbox=BBox(x0=x0, y0=y, x1=x1, y1=y + 12), text=text, font_size=size)


def test_paragraph_split_on_short_terminal_line() -> None:
    """Text justified: mọi dòng dài hết cột trừ dòng cuối đoạn."""
    col_w = 222.0
    lines = [
        line("l1", 100, "the model computes a representation of the input"),
        line("l2", 112, "sequence using self attention over all positions."),
        line("l3", 124, "This ends here.", x1=200.0),          # ngắn + kết câu
        line("l4", 136, "A new paragraph begins with a fresh idea"),
    ]
    paras = merge_lines_into_paragraphs(lines, column_width=col_w, line_height=12.0)
    assert [[l.id for l in p] for p in paras] == [["l1", "l2", "l3"], ["l4"]]


def test_paragraph_split_on_indent() -> None:
    col_w = 222.0
    lines = [
        line("l1", 100, "first paragraph line one that runs full width here"),
        line("l2", 112, "    second paragraph starts indented", x0=87.0),
    ]
    paras = merge_lines_into_paragraphs(lines, column_width=col_w, line_height=12.0)
    assert len(paras) == 2


def test_paragraph_split_on_font_size_change() -> None:
    lines = [
        line("body", 100, "some running text in the body of the document"),
        line("head", 130, "4 Experiments", size=13.0),
    ]
    paras = merge_lines_into_paragraphs(lines, column_width=222.0, line_height=12.0)
    assert len(paras) == 2


def test_continuation_across_columns() -> None:
    col_w = 222.0
    prev_last = line("p", 700, "the encoder maps an input sequence of symbol")  # đầy cột
    next_first = line("n", 100, "representations to a sequence of continuous", x0=318.0, x1=540.0)
    assert is_continuation(prev_last, next_first, column_width=col_w)


def test_not_continuation_when_sentence_ended() -> None:
    col_w = 222.0
    prev_last = line("p", 700, "the encoder maps an input sequence of symbols.")
    next_first = line("n", 100, "The decoder then generates", x0=318.0, x1=540.0)
    assert not is_continuation(prev_last, next_first, column_width=col_w)


# --------------------------------------------------------------------------- #
# Mục danh sách: thụt lề NGƯỢC với đoạn văn
# --------------------------------------------------------------------------- #


def test_bullet_continuation_stays_in_same_item() -> None:
    """Dòng nối của mục danh sách thụt vào, nhưng KHÔNG mở đoạn mới.

    Hồi quy: luật "thụt lề = đoạn mới" cắt đôi mọi mục danh sách dài hơn một
    dòng. Nặng hơn cả việc mất cấu trúc, từ bị ngắt bằng gạch nối ở cuối dòng
    khi đó không còn cách nào nối lại — "deduc-" và "tion." nằm ở hai đoạn.
    """
    col_w = 222.0
    lines = [
        line("l1", 100, "• High-cost AI: Each request incurred a deduc-"),
        line("l2", 112, "tion of 0.18 points.", x0=80.5, x1=140.0),
    ]
    paras = merge_lines_into_paragraphs(lines, column_width=col_w, line_height=12.0)
    assert len(paras) == 1


def test_next_bullet_starts_new_item() -> None:
    col_w = 222.0
    lines = [
        line("l1", 100, "• First item runs to the end of the column here"),
        line("l2", 112, "and wraps onto a second line.", x0=80.5, x1=200.0),
        line("l3", 124, "• Second item begins."),
    ]
    paras = merge_lines_into_paragraphs(lines, column_width=col_w, line_height=12.0)
    assert [len(p) for p in paras] == [2, 1]


def test_deep_indent_after_bullet_still_splits() -> None:
    """Thụt sâu là cấu trúc khác (trích dẫn, khối mã), không phải dòng nối."""
    col_w = 222.0
    lines = [
        line("l1", 100, "• An item that ends without a full stop here"),
        line("l2", 112, "deeply indented block of a different kind", x0=140.0),
    ]
    paras = merge_lines_into_paragraphs(lines, column_width=col_w, line_height=12.0)
    assert len(paras) == 2


def test_plain_paragraph_indent_still_splits() -> None:
    """Đoạn văn thường: thụt đầu dòng VẪN mở đoạn mới — luật cũ không bị nới."""
    col_w = 222.0
    lines = [
        line("l1", 100, "a paragraph without any list marker at its start"),
        line("l2", 112, "    a new paragraph starts indented", x0=87.0),
    ]
    paras = merge_lines_into_paragraphs(lines, column_width=col_w, line_height=12.0)
    assert len(paras) == 2


def test_geometric_bullets_are_recognised() -> None:
    """● là dấu đầu dòng phổ biến nhất trên tài liệu tiếng Việt thử nghiệm —
    106 lần, so với 23 lần của •.

    Thiếu nó thì mục danh sách vừa mất nhãn LIST_ITEM, vừa mất luật thụt lề
    treo, nên MỖI DÒNG thành một đoạn riêng.
    """
    for ch in "●○▪■◆➢▶":
        assert is_list_item(f"{ch} mục danh sách"), ch


def test_maths_and_footnote_marks_are_not_bullets() -> None:
    """√ ∈ ∪ − × hay đứng đầu dòng nhưng là ký hiệu toán; ∗ † ‡ là dấu chú
    thích chân trang, đã có bộ dò riêng."""
    for ch in "√∈∪−×∗†‡":
        assert not is_list_item(f"{ch} nội dung"), ch


def test_black_circle_bullet_merges_its_continuation_line() -> None:
    """Trường hợp thật: dòng nối thụt vào 17.8pt so với dấu ●."""
    lines = [
        line("l1", 100, "● Tạo lập và duy trì sân chơi thường xuyên cho các", x0=89.8, x1=547.3),
        line("l2", 116, "người chơi bóng bàn phong trào không phân biệt", x0=107.6, x1=547.3),
    ]
    paras = merge_lines_into_paragraphs(lines, column_width=470.0, line_height=14.0)
    assert len(paras) == 1


def test_is_list_item_recognises_common_markers() -> None:
    assert is_list_item("• bullet")
    assert is_list_item("1. numbered")
    assert is_list_item("(a) lettered")
    assert not is_list_item("Normal sentence text.")
    assert not is_list_item("")


# --------------------------------------------------------------------------- #
# Nhãn mục tham khảo "[N]"
# --------------------------------------------------------------------------- #


def test_bracket_label_starts_a_new_reference_entry() -> None:
    """Dòng trước dài hết cột nên không có tín hiệu "dòng cuối ngắn".

    Thiếu luật này thì hai mục tham khảo dính làm một, và mục sau biến mất khỏi
    danh sách vì marker "[7]" không còn ở đầu chuỗi.
    """
    col_w = 470.0
    lines = [
        line("l1", 100, "doi:10.1177/20965311261450994 and more text to the very end",
             x1=540.0),
        line("l2", 112, "[7] Susan E. Embretson and Steven P. Reise. 2025.", x1=540.0),
    ]
    paras = merge_lines_into_paragraphs(lines, column_width=col_w, line_height=12.0)
    assert len(paras) == 2


def test_citation_at_line_start_does_not_split_a_paragraph() -> None:
    """"...as shown in / [12], the model..." vẫn là MỘT đoạn.

    Đây là lý do nhãn mục tham khảo phải có chữ HOA ngay sau dấu ngoặc.
    """
    col_w = 470.0
    lines = [
        line("l1", 100, "the effect has been measured before, as shown in", x1=540.0),
        line("l2", 112, "[12], the model recovers the same ordering here", x1=540.0),
    ]
    paras = merge_lines_into_paragraphs(lines, column_width=col_w, line_height=12.0)
    assert len(paras) == 1


# --------------------------------------------------------------------------- #


def test_evaluate_order_metrics() -> None:
    gold = ["A", "B", "C", "D"]
    assert evaluate_order(["A", "B", "C", "D"], gold)["adjacency"] == pytest.approx(1.0)
    bad = evaluate_order(["A", "C", "B", "D"], gold)
    assert bad["adjacency"] < 1.0
    assert bad["kendall_tau"] < 1.0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
