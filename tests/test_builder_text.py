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
from app.layout.reading_order import LineBlock  # noqa: E402
from app.parsers.builder import (  # noqa: E402
    HEADING_TITLED_RE,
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


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
