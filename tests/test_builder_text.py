"""Test cho khâu dựng text của IR builder.

Mọi test ở đây là hồi quy cho một lỗi HỎNG IM LẶNG có thật, tìm ra khi chạy
trên bài NIPS 2017: nội dung bị xáo trộn hoặc mất mà không có exception, không
có cảnh báo, và bản dịch vẫn "chạy thành công".
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app.domain.ir.enums import ElementType  # noqa: E402
from app.domain.ir.geometry import BBox  # noqa: E402
from app.domain.ir.inline import InlineText, plain_text  # noqa: E402
from app.domain.ir.models import FigureElement, SourceRef, TextElement  # noqa: E402
from app.domain.ir.enums import ParserTier  # noqa: E402
from app.domain.ports import RawExtraction  # noqa: E402
from app.domain.ir.geometry import Size  # noqa: E402
from app.layout.reading_order import LayoutBlock, LineBlock  # noqa: E402
from app.parsers.builder import (  # noqa: E402
    HEADING_TITLED_RE,
    looks_like_caption,
    _has_adjacent_caption,
    _mostly_inside_any,
    _regions_from_captions,
    _split_regions_at_captions,
    raw_blocks_to_layout_blocks,
    _relabel_subfigure_captions,
    _infer_heading_level,
    _join_lines,
    _looks_like_section_title,
    _merge_line_fragments,
    _spans_text,
    _spans_to_inline_content,
)


def span(text: str, x0: float, x1: float, y0: float = 100.0, size: float = 10.0) -> dict:
    return {"text": text, "bbox": [x0, y0, x1, y0 + size], "font": "CMR10",
            "size": size, "flags": 0, "color": 0,
            "bold": False, "italic": False, "mono": False}


def frag(fid: str, text: str, x0: float, x1: float, y0: float, size: float = 10.0) -> LineBlock:
    return LineBlock(id=fid, bbox=BBox(x0=x0, y0=y0, x1=x1, y1=y0 + size),
                     text=text, font_size=size)


# --------------------------------------------------------------------------- #
# Gộp fragment của cùng một dòng nhìn thấy
# --------------------------------------------------------------------------- #


def test_justified_line_fragments_are_merged_in_reading_order() -> None:
    """Ca thật từ mục tham khảo [9] của bài NIPS 2017.

    Text căn đều bị PyMuPDF cắt thành 3 "line" tại các khoảng giãn từ. Fragment
    cuối lệch baseline 0.1pt — đủ để sort theo y0 đẩy nó lên TRƯỚC fragment đầu.
    Kết quả cũ: "arXiv preprint[9] Alex Graves." và mục [9] biến mất.
    """
    lines = [
        frag("l0", "[9] Alex Graves.", 113.0, 185.4, 345.8),
        frag("l1", "Generating sequences.", 198.0, 430.6, 345.8),
        frag("l2", "arXiv preprint", 443.2, 504.0, 345.7),  # lệch 0.1pt
        frag("l3", "arXiv:1308.0850, 2013.", 129.6, 224.8, 356.6),
    ]
    spans = {l.id: [span(l.text, l.bbox.x0, l.bbox.x1, l.bbox.y0)] for l in lines}

    merged, merged_spans = _merge_line_fragments(lines, spans)

    assert len(merged) == 2, "3 fragment cùng baseline phải thành 1 dòng"
    assert merged[0].text.startswith("[9] Alex Graves.")
    assert "arXiv preprint" in merged[0].text
    assert merged[1].text.startswith("arXiv:1308")
    assert plain_text(_spans_to_inline_content(merged_spans[merged[0].id])).startswith("[9]")


def test_distinct_lines_are_not_merged() -> None:
    lines = [
        frag("l0", "dòng một", 100, 300, 100.0),
        frag("l1", "dòng hai", 100, 300, 112.0),  # cách 12pt = dòng khác
    ]
    spans = {l.id: [span(l.text, l.bbox.x0, l.bbox.x1, l.bbox.y0)] for l in lines}
    merged, _ = _merge_line_fragments(lines, spans)
    assert len(merged) == 2


def test_merged_fragments_get_a_separating_space() -> None:
    lines = [frag("a", "1", 100, 110, 100.0), frag("b", "Introduction", 130, 250, 100.0)]
    spans = {"a": [span("1", 100, 110)], "b": [span("Introduction", 130, 250)]}
    merged, merged_spans = _merge_line_fragments(lines, spans)
    assert plain_text(_spans_to_inline_content(merged_spans[merged[0].id])) == "1 Introduction"


def test_single_line_is_untouched() -> None:
    lines = [frag("only", "một dòng", 100, 200, 100.0)]
    spans = {"only": [span("một dòng", 100, 200)]}
    merged, ms = _merge_line_fragments(lines, spans)
    assert merged == lines and ms["only"] == spans["only"]


# --------------------------------------------------------------------------- #
# Khôi phục dấu cách giữa span
# --------------------------------------------------------------------------- #


def test_gap_between_spans_becomes_a_space() -> None:
    """PDF không lưu 'từ' — tiêu đề mục thường là hai lệnh vẽ, không có space."""
    spans = [span("1", 100, 110), span("Introduction", 130, 250)]
    assert _spans_text(spans) == "1 Introduction"
    assert plain_text(_spans_to_inline_content(spans)) == "1 Introduction"


def test_adjacent_spans_are_not_separated() -> None:
    """Span liền kề (đổi font giữa từ) không được chèn dấu cách."""
    spans = [span("Trans", 100, 130), span("former", 130.2, 170)]
    assert _spans_text(spans) == "Transformer"


def test_existing_space_is_not_doubled() -> None:
    spans = [span("hello ", 100, 140), span("world", 160, 200)]
    assert _spans_text(spans) == "hello world"


def test_text_and_inline_paths_agree() -> None:
    """Phân loại đọc _spans_text, nội dung đọc inline — hai đường phải khớp,
    nếu không heading bị phân loại theo một chuỗi khác chuỗi được render."""
    spans = [span("3.2", 100, 125), span("Attention", 145, 240)]
    assert _spans_text(spans) == plain_text(_spans_to_inline_content(spans))


# --------------------------------------------------------------------------- #
# Nối dòng và từ bị ngắt bằng gạch nối
# --------------------------------------------------------------------------- #


def test_lines_are_joined_with_a_space() -> None:
    content: list = [InlineText(text="recurrent or")]
    _join_lines(content, "convolutional neural networks")
    assert plain_text(content) == "recurrent or "


def test_hyphenated_word_is_rejoined() -> None:
    """TeX ngắt từ rất nhiều; để nguyên sẽ có 'Convolu- tional' trong bản dịch."""
    content: list = [InlineText(text="Convolu-")]
    _join_lines(content, "tional sequence")
    assert plain_text(content) == "Convolu"  # gạch nối bị bỏ, không thêm space


def test_hyphen_before_capital_is_kept() -> None:
    """'Encoder-' + 'Decoder' là từ ghép thật, không phải ngắt dòng."""
    content: list = [InlineText(text="Encoder-")]
    _join_lines(content, "Decoder stacks")
    assert plain_text(content) == "Encoder- "


def test_join_lines_on_empty_content_is_safe() -> None:
    content: list = []
    _join_lines(content, "gì đó")
    assert content == []


# --------------------------------------------------------------------------- #
# Nhận diện heading
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text,level",
    [("1 Introduction", 1), ("3.2 Attention", 2), ("3.2.1 Scaled Dot-Product", 3),
     ("A.1 Proof", 2)],
)
def test_numbered_heading_level(text: str, level: int) -> None:
    assert HEADING_TITLED_RE.match(text)
    assert _infer_heading_level(text, 12.0, 10.0) == level


def test_numbering_beats_font_size() -> None:
    """Nhiều template LaTeX dùng cùng cỡ chữ cho section và subsection."""
    assert _infer_heading_level("3.2 Attention", font_size=10.0, body_font_size=10.0) == 2


@pytest.mark.parametrize(
    "title",
    ["512 512 5.29 24.94 128", "dmodel dff h dk dv", "1.0 2.0 3.0"],
)
def test_table_rows_are_not_headings(title: str) -> None:
    """Hàng số liệu của bảng cũng khớp 'số + khoảng trắng + chữ'."""
    assert not _looks_like_section_title(title)


@pytest.mark.parametrize(
    "title", ["Introduction", "Model Architecture", "Why Self-Attention", "Results"]
)
def test_real_section_titles_pass(title: str) -> None:
    assert _looks_like_section_title(title)


# --------------------------------------------------------------------------- #
# Nhãn hình con
# --------------------------------------------------------------------------- #


_SRC = SourceRef(tier=ParserTier.NATIVE, parser="pymupdf", version="1.28")


def _text_el(eid: str, text: str, box, etype=ElementType.LIST_ITEM) -> TextElement:
    return TextElement(
        id=eid, type=etype, page=1, bbox=BBox(x0=box[0], y0=box[1], x1=box[2], y1=box[3]),
        reading_order=0, content=[InlineText(text=text)], source_ref=_SRC,
    )


def _figure_el(eid: str, box) -> FigureElement:
    return FigureElement(
        id=eid, page=1, bbox=BBox(x0=box[0], y0=box[1], x1=box[2], y1=box[3]),
        reading_order=0, source_ref=_SRC,
    )


def test_subfigure_label_under_a_figure_becomes_caption() -> None:
    """"(a) Without AI assistance" trùng dạng dấu đầu dòng chữ cái.

    Nhận nhầm thành mục danh sách thì Word thụt lề nó như một danh sách trôi
    nổi ngay dưới hình. Phân biệt bằng ngữ cảnh: nó ngắn và nằm sát dưới hình.
    """
    els = {
        "fig": _figure_el("fig", (318, 84, 558, 216)),
        "cap": _text_el("cap", "(a) Without AI assistance", (393, 223, 483, 231)),
    }
    _relabel_subfigure_captions(els)
    assert els["cap"].type is ElementType.CAPTION


def test_real_lettered_list_item_is_left_alone() -> None:
    """Không có hình ngay trên -> vẫn là mục danh sách."""
    els = {"item": _text_el("item", "(a) the first option to consider", (72, 400, 294, 412))}
    _relabel_subfigure_captions(els)
    assert els["item"].type is ElementType.LIST_ITEM


def test_long_text_under_a_figure_is_not_a_subfigure_label() -> None:
    els = {
        "fig": _figure_el("fig", (318, 84, 558, 216)),
        "item": _text_el(
            "item",
            "(a) a genuinely long list item that continues well past any plausible "
            "sub-figure label length",
            (318, 223, 558, 231),
        ),
    }
    _relabel_subfigure_captions(els)
    assert els["item"].type is ElementType.LIST_ITEM


def test_label_far_below_the_figure_is_not_relabelled() -> None:
    els = {
        "fig": _figure_el("fig", (318, 84, 558, 216)),
        "item": _text_el("item", "(a) Without AI assistance", (318, 400, 483, 412)),
    }
    _relabel_subfigure_captions(els)
    assert els["item"].type is ElementType.LIST_ITEM


# --------------------------------------------------------------------------- #
# Caption không có dấu phân cách sau số
# --------------------------------------------------------------------------- #


def test_caption_with_separator_needs_no_font_evidence() -> None:
    assert looks_like_caption("Figure 1: Overview of the model", 10.0, 10.0)
    assert looks_like_caption("Table 3 — Results", 10.0, 10.0)


def test_bare_caption_accepted_when_smaller_than_body() -> None:
    """Có nhà xuất bản viết "Figure 1 ReWorld follows..." không dấu phân cách.

    Không nhận dạng này thì cả 9 caption hình của tài liệu đó biến mất, và mọi
    hình trong bản Word không còn chú thích.
    """
    assert looks_like_caption("Figure 1 ReWorld follows camera intents", 8.97, 10.06)


def test_bare_caption_rejected_at_body_size() -> None:
    """"Table 2 summarizes our results" là câu thân bài, không phải caption."""
    assert not looks_like_caption("Table 2 Summarizes our results", 10.06, 10.06)


def test_bare_form_needs_a_capital_after_the_number() -> None:
    assert not looks_like_caption("Table 3 reports per-trajectory error", 9.0, 10.06)


def test_bare_caption_without_body_size_is_rejected() -> None:
    """Chưa biết cỡ thân bài thì không đoán — mẫu này một mình quá rộng."""
    assert not looks_like_caption("Figure 1 ReWorld follows camera intents", 8.97, 0.0)


# --------------------------------------------------------------------------- #
# "Bảng" thực ra là nhãn bên trong một hình
# --------------------------------------------------------------------------- #


def _b(x0, y0, x1, y1) -> BBox:
    return BBox(x0=x0, y0=y0, x1=x1, y1=y1)


def test_label_block_inside_a_figure_is_detected() -> None:
    """Chú giải biểu đồ thẳng hàng như lưới, qua được mọi chốt hình học.

    Vào bản Word nó thành một bảng vô nghĩa CHỒNG lên chính hình chứa nó.
    """
    assert _mostly_inside_any(_b(150, 150, 250, 200), [_b(100, 100, 400, 400)])


def test_containment_not_iou() -> None:
    """Khối nhãn nhỏ trong hình lớn có IoU rất thấp nhưng độ chứa bằng 1."""
    small, big = _b(150, 150, 170, 170), _b(100, 100, 500, 500)
    assert _mostly_inside_any(small, [big])


def test_real_table_beside_a_figure_is_kept() -> None:
    assert not _mostly_inside_any(_b(100, 500, 400, 600), [_b(100, 100, 400, 400)])


def test_shaded_table_is_rescued_by_its_caption() -> None:
    """Bảng có tô nền được vẽ bằng vector, nên bộ dò hình phủ lên đúng chỗ nó.

    Chốt độ chứa một mình sẽ cắt nhầm. Caption là dấu hiệu NGỮ NGHĨA nên nó cắt
    đúng chỗ hai trường hợp giống hệt nhau về hình học.
    """
    table = _b(108, 450, 500, 620)
    caption = _b(108, 645, 505, 667)
    assert _has_adjacent_caption(table, [caption])


def test_caption_on_another_column_does_not_count() -> None:
    table = _b(108, 450, 290, 620)
    caption = _b(320, 645, 500, 667)
    assert not _has_adjacent_caption(table, [caption])


def test_caption_far_away_does_not_count() -> None:
    assert not _has_adjacent_caption(_b(108, 100, 500, 200), [_b(108, 700, 500, 720)])


# --------------------------------------------------------------------------- #
# Bảng KHÔNG KẺ, tìm ra từ caption
# --------------------------------------------------------------------------- #


def _lb(bid, text, box, size=10.0) -> LayoutBlock:
    return LayoutBlock(id=bid, bbox=_b(*box), text=text, font_size=size)


def test_borderless_table_found_from_its_caption() -> None:
    """Bảng không kẻ không để lại dấu vết cho find_tables lẫn nhánh đường kẻ.

    Đi ngược từ caption ra: "Table N" là lời hứa có bảng ngay cạnh.
    """
    blocks = [
        _lb("head", "Task  Setting  Prime  Pi-mono", (110, 538, 501, 553)),
        _lb("body", "OOLONG  long context  .700  .420", (110, 558, 476, 631)),
    ]
    caption = _b(107, 645, 504, 667)
    regions = _regions_from_captions(blocks, [caption], body_font_size=11.0, covered=[])
    assert len(regions) == 1
    assert regions[0].bbox.y0 == 538 and regions[0].bbox.y1 == 631


def test_caption_that_already_has_a_table_is_skipped() -> None:
    blocks = [
        _lb("head", "Task  Setting", (110, 538, 501, 553)),
        _lb("body", "OOLONG  .700", (110, 558, 476, 631)),
    ]
    caption = _b(107, 645, 504, 667)
    found = _b(110, 530, 500, 635)
    regions = _regions_from_captions(blocks, [caption], body_font_size=11.0, covered=[found])
    assert regions == []


def test_body_sized_prose_is_not_swallowed_into_the_table() -> None:
    """Nội dung bảng luôn nhỏ hơn thân bài — chốt duy nhất giữ đoạn văn ở ngoài."""
    blocks = [
        _lb("prose", "A paragraph of ordinary body text.", (110, 538, 501, 631), size=11.0),
    ]
    regions = _regions_from_captions(
        blocks, [_b(107, 645, 504, 667)], body_font_size=11.0, covered=[]
    )
    assert regions == []


def test_single_block_is_not_enough_for_a_table() -> None:
    blocks = [_lb("only", "Task Setting", (110, 620, 501, 635))]
    regions = _regions_from_captions(
        blocks, [_b(107, 645, 504, 667)], body_font_size=11.0, covered=[]
    )
    assert regions == []


def test_blocks_in_another_column_are_not_pulled_in() -> None:
    blocks = [
        _lb("head", "Task  Setting", (110, 538, 290, 553)),
        _lb("other", "unrelated column", (320, 558, 500, 631)),
    ]
    regions = _regions_from_captions(
        blocks, [_b(107, 645, 504, 667)], body_font_size=11.0, covered=[]
    )
    assert regions == []


# --------------------------------------------------------------------------- #
# Caption nằm trong vùng bảng là RANH GIỚI, không phải nội dung
# --------------------------------------------------------------------------- #


def _reg(y0, y1, x0=70.0, x1=540.0):
    from app.parsers.pdf.tables import TableRegion

    return TableRegion(bbox=_b(x0, y0, x1, y1), source="ruling")


def test_caption_at_the_top_is_clipped_off() -> None:
    """Không cắt thì chữ caption lọt vào hàng đầu của lưới.

    Bảng 1 của ReWorld có hàng tiêu đề lẫn "Table 1 Pose conditioning...".
    """
    out = _split_regions_at_captions([_reg(44, 156)], [_b(70, 56, 541, 98)])
    assert len(out) == 1
    assert out[0].bbox.y0 == 98 and out[0].bbox.y1 == 156


def test_caption_in_the_middle_splits_one_region_into_two() -> None:
    """Vùng trùm lên HAI bảng: Bảng 6 và 7 của ReWorld ra một lưới 18 hàng."""
    out = _split_regions_at_captions([_reg(360, 592)], [_b(70, 510, 541, 535)])
    assert [(r.bbox.y0, r.bbox.y1) for r in out] == [(360, 510), (535, 592)]


def test_region_without_caption_passes_through_unchanged() -> None:
    out = _split_regions_at_captions([_reg(100, 300)], [_b(70, 600, 541, 620)])
    assert len(out) == 1 and out[0].bbox.y1 == 300


def test_caption_in_another_column_is_not_a_boundary() -> None:
    out = _split_regions_at_captions([_reg(100, 300, x0=70, x1=290)],
                                     [_b(320, 180, 540, 200)])
    assert len(out) == 1 and out[0].bbox.y1 == 300


def test_region_that_is_all_caption_is_dropped() -> None:
    assert _split_regions_at_captions([_reg(100, 130)], [_b(70, 98, 541, 132)]) == []


# --------------------------------------------------------------------------- #
# Cỡ chữ của block
# --------------------------------------------------------------------------- #


def _raw(spans_by_line, page=0):
    lines = []
    for spans in spans_by_line:
        lines.append({"bbox": [70, 100, 500, 112], "spans": spans})
    block = {"type": "text", "bbox": [70, 100, 500, 112 * len(lines)], "lines": lines,
             "number": 0}
    return RawExtraction(page=page, size=Size(width=612.0, height=792.0), blocks=[block])


def test_block_font_size_can_be_below_ten() -> None:
    """Không có sàn 10pt.

    Gieo max() bằng giá trị mặc định tạo ra một SÀN: mọi khối chữ nhỏ hơn thân
    bài — caption, footnote, nhãn trong hình — đều báo về đúng 10.0, và mọi
    chốt kiểu "nhỏ hơn thân bài" im lặng không bao giờ đúng.
    """
    small = raw_blocks_to_layout_blocks(
        _raw([[{**span("Figure 1 Overview", 70, 200), "size": 8.97}]])
    )
    assert small[0].font_size == pytest.approx(8.97)


def test_block_font_size_takes_the_largest_span() -> None:
    blocks = raw_blocks_to_layout_blocks(
        _raw([[{**span("A", 70, 90), "size": 8.0}, {**span("B", 95, 120), "size": 14.0}]])
    )
    assert blocks[0].font_size == pytest.approx(14.0)


# --------------------------------------------------------------------------- #
# Cấp heading
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text",
    ["I. BAN ĐIỀU HÀNH GIẢI", "II. MỤC ĐÍCH", "III. NỘI DUNG", "IV. THỦ TỤC",
     "V. LUẬT", "VIII. KHEN THƯỞNG", "X. PHỤ LỤC"],
)
def test_roman_numbered_sections_are_all_level_one(text: str) -> None:
    """Mục đánh số La Mã đều ngang hàng nhau.

    Luật cũ khớp MỘT chữ hoa đơn lẻ, nên nó nhận đúng "I.", "V.", "X." hoàn
    toàn do trùng hợp rồi trượt "II.", "III.", "IV." xuống nhánh đoán theo cỡ
    chữ. Trên một văn bản tiếng Việt thật: I -> cấp 1, II -> cấp 3, III -> cấp
    3 — các mục ngang hàng nằm ở ba cấp khác nhau, và cây tài liệu sai.
    """
    assert _infer_heading_level(text, 14.0, 14.0) == 1


def test_decimal_numbering_still_nests() -> None:
    assert _infer_heading_level("3.1. Nội dung thi đấu", 14.0, 14.0) == 2
    assert _infer_heading_level("3.2.1 Đội bóng", 14.0, 14.0) == 3
    assert _infer_heading_level("1 Introduction", 14.0, 14.0) == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
