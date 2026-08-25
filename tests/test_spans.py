"""Test cho app/parsers/spans.py — khôi phục thông tin đã mất khi PDF vẽ chữ.

PDF không lưu "từ", "dòng" hay "dấu cách" — nó lưu lệnh vẽ glyph tại toạ độ.
Mọi test ở đây là hồi quy cho một kiểu mất mát cụ thể đã gặp trên bài NIPS 2017.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app.domain.ir.inline import InlineText, plain_text  # noqa: E402
from app.parsers.spans import (  # noqa: E402
    cluster_by_baseline,
    document_vocabulary,
    join_lines,
    merge_scripts,
    spans_text,
    spans_to_multiline_content,
)


def span(text: str, x0: float, x1: float, y0: float = 100.0, size: float = 10.0) -> dict:
    return {"text": text, "bbox": [x0, y0, x1, y0 + size], "font": "CMR10",
            "size": size, "bold": False, "italic": False, "mono": False}


# --------------------------------------------------------------------------- #
# Gạch nối: ngắt dòng hay từ ghép thật?
# --------------------------------------------------------------------------- #


def test_line_break_hyphen_is_removed() -> None:
    """'transduc-' + 'tion' -> 'transduction'. 'transduc' không phải từ."""
    content: list = [InlineText(text="sequence transduc-")]
    join_lines(content, "tion models", vocabulary={"sequence", "models"})
    assert plain_text(content) == "sequence transduc"


def test_real_compound_hyphen_is_kept() -> None:
    """'sequence-' + 'aligned' -> 'sequence-aligned', KHÔNG phải 'sequencealigned'.

    Phân biệt bằng chính tài liệu: 'sequence' có xuất hiện như từ đứng riêng.
    """
    content: list = [InlineText(text="instead of sequence-")]
    join_lines(content, "aligned recurrence", vocabulary={"sequence", "instead"})
    assert plain_text(content) == "instead of sequence-"


def test_hyphen_decision_needs_vocabulary() -> None:
    """Không có từ vựng thì mặc định bỏ gạch — hành vi cũ, an toàn hơn cho TeX."""
    content: list = [InlineText(text="transduc-")]
    join_lines(content, "tion", vocabulary=None)
    assert plain_text(content) == "transduc"


def test_plain_line_break_gets_a_space() -> None:
    content: list = [InlineText(text="recurrent or")]
    join_lines(content, "convolutional networks", vocabulary=set())
    assert plain_text(content) == "recurrent or "


def test_capitalized_next_line_is_not_dehyphenated() -> None:
    """'Encoder-' + 'Decoder' là từ ghép, không phải ngắt dòng."""
    content: list = [InlineText(text="Encoder-")]
    join_lines(content, "Decoder stacks", vocabulary=set())
    assert plain_text(content) == "Encoder- "


# --------------------------------------------------------------------------- #
# Từ vựng không được tự nhiễm
# --------------------------------------------------------------------------- #


def test_vocabulary_drops_hyphenated_fragments() -> None:
    """Nếu nạp cả nửa từ bị ngắt, lỗi tự củng cố: 'transduc' vào từ vựng rồi
    join_lines tưởng đó là từ ghép thật và giữ gạch -> 'transduc-tion'."""
    vocab = document_vocabulary(["The dominant sequence transduc-", "tion models are"])
    assert "sequence" in vocab
    assert "transduc" not in vocab


def test_vocabulary_keeps_words_on_normal_lines() -> None:
    vocab = document_vocabulary(["attention is all you need", "self attention layers"])
    assert {"attention", "layers"} <= vocab


# --------------------------------------------------------------------------- #
# Nối nhiều dòng
# --------------------------------------------------------------------------- #


def test_multiline_block_gets_separators() -> None:
    """Khối tác giả là nhiều DÒNG; nối thô làm dính:
    'Niki Parmar*Google Researchnikip@google.com'."""
    spans = [
        span("Niki Parmar", 100, 160, y0=100),
        span("Google Research", 100, 170, y0=112),
        span("nikip@google.com", 100, 180, y0=124),
    ]
    out = plain_text(spans_to_multiline_content(spans, vocabulary=set()))
    assert out == "Niki Parmar Google Research nikip@google.com"


def test_multiline_respects_hyphen_rule() -> None:
    spans = [span("transduc-", 100, 150, y0=100), span("tion", 100, 130, y0=112)]
    out = plain_text(spans_to_multiline_content(spans, vocabulary={"models"}))
    assert out == "transduction"


def test_single_line_block_unchanged() -> None:
    spans = [span("Abstract", 100, 150)]
    assert plain_text(spans_to_multiline_content(spans)) == "Abstract"


# --------------------------------------------------------------------------- #
# Chỉ số trên/dưới và gom dòng
# --------------------------------------------------------------------------- #


def test_subscript_merges_into_base() -> None:
    """'d' + 'model' (nhỏ hơn, hạ baseline) là MỘT ký hiệu 'dmodel'.

    Không gộp thì gom hàng theo baseline tách chúng thành hai hàng bảng.
    """
    out = merge_scripts([span("d", 100, 106, y0=100, size=10.0),
                         span("model", 106, 124, y0=103, size=7.0)])
    assert len(out) == 1 and out[0]["text"] == "dmodel"


def test_same_size_spans_are_not_merged() -> None:
    out = merge_scripts([span("512", 100, 118), span("2048", 130, 158)])
    assert len(out) == 2


def test_baseline_cluster_sorts_by_x_not_by_jitter() -> None:
    """Mảnh cuối dòng lệch baseline 0.1pt không được nhảy lên trước mảnh đầu."""
    rows = cluster_by_baseline([
        span("arXiv preprint", 443.2, 504.0, y0=345.7),
        span("[9] Alex Graves.", 113.0, 185.4, y0=345.8),
        span("arXiv:1308.0850", 129.6, 224.8, y0=356.6),
    ])
    assert len(rows) == 2
    assert rows[0][0]["text"].startswith("[9]")


def test_spans_text_matches_inline_path() -> None:
    spans = [span("3.2", 100, 125), span("Attention", 145, 240)]
    assert spans_text(spans) == plain_text(spans_to_multiline_content(spans))


# --------------------------------------------------------------------------- #
# Gạch nối: bốn bước bằng chứng
# --------------------------------------------------------------------------- #


def test_short_left_part_does_not_borrow_the_previous_word() -> None:
    """"...does not in-" + "clude" -> "include", không phải "in-clude".

    Hồi quy cho một lỗi im lặng: luật cũ lấy token >= 3 chữ cái cuối cùng bên
    trái gạch nối. Với vế trái hai chữ cái ("in", "ei", "hu") token đó là từ
    ĐỨNG TRƯỚC nó — gần như luôn có trong từ vựng — nên gạch được giữ lại.
    """
    content: list = [InlineText(text="the model does not in-")]
    join_lines(content, "clude variables", vocabulary={"the", "model", "does", "not"})
    assert plain_text(content) == "the model does not in"


def test_joined_form_present_in_document_wins() -> None:
    """Ghép lại ra một từ CÓ THẬT trong tài liệu là bằng chứng mạnh nhất."""
    content: list = [InlineText(text="their per-")]
    join_lines(content, "formance improved", vocabulary={"performance", "per", "their"})
    assert plain_text(content) == "their per"


def test_compound_with_short_left_part_is_kept() -> None:
    """"in-context" là từ ghép thật: vế phải cũng là một từ đứng riêng."""
    content: list = [InlineText(text="we study in-")]
    join_lines(content, "context learning", vocabulary={"context", "in", "learning"})
    assert plain_text(content) == "we study in-"


def test_multi_part_compound_keeps_its_hyphen() -> None:
    """"state-of-" + "the-art": đã ở giữa một từ ghép nhiều vế."""
    content: list = [InlineText(text="the state-of-")]
    join_lines(content, "the-art model", vocabulary={"the", "state", "model"})
    assert plain_text(content) == "the state-of-"


def test_vocabulary_drops_both_halves_of_a_broken_word() -> None:
    """Nửa PHẢI cũng phải bị loại, không chỉ nửa trái.

    Bỏ sót nửa phải làm "clude", "ceptions", "structions" thành "từ có thật",
    và mọi phép kiểm tra dựa vào từ vựng đều tin chúng.
    """
    vocab = document_vocabulary(
        ["the model does not in-", "clude that variable", "other lines here"]
    )
    assert "clude" not in vocab
    assert "in" not in vocab          # nửa trái, cũng bị loại
    assert "variable" in vocab        # phần còn lại của dòng thì giữ


def test_vocabulary_only_drops_the_line_right_after_a_break() -> None:
    vocab = document_vocabulary(["ends with transduc-", "tion models", "models are good"])
    assert "tion" not in vocab
    assert "models" in vocab


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
