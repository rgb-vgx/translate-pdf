"""Test cho PostRenderValidator — docs/08 §3.2, bảy check mức tài liệu."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from conftest_validation import (  # noqa: E402
    fake_reparse,
    figure_el,
    make_ir,
    reparsed,
    text_el,
    words_across,
)

from app.domain.ir.enums import IssueCode  # noqa: E402
from app.validation.post_render import PostRenderValidator  # noqa: E402

BOX = (72.0, 72.0, 523.0, 96.0)
SENTENCE = "Mô hình học sâu đã thay đổi cách xử lý ngôn ngữ tự nhiên hiện nay"


def validate(src, tgt, doc, *, source_size: int = 0):
    v = PostRenderValidator(fake_reparse(doc), "out.pdf", source_size=source_size)
    return v.validate(src, tgt)


def codes(issues):
    return {i.code for i in issues}


# --------------------------------------------------------------------------- #
# Bất biến với tầng dịch
# --------------------------------------------------------------------------- #


def test_placeholder_delimiters_in_sync() -> None:
    """`app.validation` không import được `app.translation` (module cùng tầng).

    Hằng số bị nhân đôi có chủ đích, và test là chỗ ĐÚNG để giữ hai bản đồng bộ:
    test không nằm trong đồ thị import mà contract kiến trúc quản, nên nó nhìn
    được cả hai bên mà không phá ranh giới nào.
    """
    from app.translation.placeholders import CLOSE, OPEN
    from app.validation.post_render import PLACEHOLDER_CLOSE, PLACEHOLDER_OPEN

    assert (PLACEHOLDER_OPEN, PLACEHOLDER_CLOSE) == (OPEN, CLOSE)


# --------------------------------------------------------------------------- #
# 1. Số trang
# --------------------------------------------------------------------------- #


def test_extra_pages_are_allowed() -> None:
    """Bản dịch tiếng Việt nở ra — trang phụ là bình thường, mất trang thì không."""
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    doc = reparsed({0: words_across(SENTENCE, BOX), 1: []})
    assert IssueCode.ELEMENT_MISSING_IN_OUTPUT not in codes(validate(ir, ir, doc))


def test_lost_page_is_an_error() -> None:
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX), n_pages=3)
    doc = reparsed({0: words_across(SENTENCE, BOX)})
    assert IssueCode.ELEMENT_MISSING_IN_OUTPUT in codes(validate(ir, ir, doc))


# --------------------------------------------------------------------------- #
# 2. Số ảnh
# --------------------------------------------------------------------------- #


def test_dropped_figure_is_an_error() -> None:
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX), figure_el("f1", order=1))
    doc = reparsed({0: words_across(SENTENCE, BOX)}, n_images=0)
    assert IssueCode.FIGURE_NOT_EMBEDDED in codes(validate(ir, ir, doc))


def test_embedded_figure_passes() -> None:
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX), figure_el("f1", order=1))
    doc = reparsed({0: words_across(SENTENCE, BOX)}, n_images=1)
    assert IssueCode.FIGURE_NOT_EMBEDDED not in codes(validate(ir, ir, doc))


# --------------------------------------------------------------------------- #
# 3. Ký tự giữ lại
# --------------------------------------------------------------------------- #


def test_char_retention_below_threshold_is_an_error() -> None:
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    half = SENTENCE[: len(SENTENCE) // 2]
    doc = reparsed({0: words_across(half, BOX)})
    issues = [
        i for i in validate(ir, ir, doc)
        if i.code is IssueCode.ELEMENT_MISSING_IN_OUTPUT and "ký tự" in i.message
    ]
    assert issues
    assert issues[0].detail["ratio"] < 0.99


# --------------------------------------------------------------------------- #
# 4. Tofu — và giới hạn đã biết của nó
# --------------------------------------------------------------------------- #


def test_replacement_char_is_caught() -> None:
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    doc = reparsed({0: words_across("Mô hình h�c s�u đã thay đổi cách", BOX)})
    assert IssueCode.FONT_GLYPH_MISSING in codes(validate(ir, ir, doc))


def test_tofu_scan_does_not_catch_stripped_diacritics() -> None:
    """Giới hạn ĐÃ BIẾT, được ghim lại bằng test chứ không để nó thành bất ngờ.

    Font thiếu glyph tiếng Việt làm `get_text()` trả về ký tự thay thế THẬT
    (chữ không dấu), không phải U+FFFD. Quét tofu đi qua sạch sẽ. Thứ bắt được
    ca này là RoundtripValidator — xem test_roundtrip.test_broken_encoding.
    """
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    stripped = "Mo hinh hoc sau da thay doi cach xu ly ngon ngu tu nhien hien nay"
    doc = reparsed({0: words_across(stripped, BOX)})
    assert IssueCode.FONT_GLYPH_MISSING not in codes(validate(ir, ir, doc))


# --------------------------------------------------------------------------- #
# 5. Placeholder rò rỉ
# --------------------------------------------------------------------------- #


def test_leaked_placeholder_is_an_error() -> None:
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    leaked = "Mô hình học sâu ⟦M1⟧ đã thay đổi cách xử lý ngôn ngữ tự nhiên"
    doc = reparsed({0: words_across(leaked, BOX)})
    issues = [i for i in validate(ir, ir, doc) if i.code is IssueCode.PLACEHOLDER_LOST]
    assert issues
    assert issues[0].detail["n"] == 2  # cả ⟦ lẫn ⟧


def test_clean_output_has_no_placeholder_issue() -> None:
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    doc = reparsed({0: words_across(SENTENCE, BOX)})
    assert IssueCode.PLACEHOLDER_LOST not in codes(validate(ir, ir, doc))


# --------------------------------------------------------------------------- #
# 6. Số liệu
# --------------------------------------------------------------------------- #


def test_missing_number_is_reported() -> None:
    """Đổi 3.2 thành 32 không làm câu sai ngữ pháp — mắt người rất khó soát."""
    text = "Độ chính xác đạt 94.7 phần trăm trên tập kiểm tra gồm 1200 mẫu"
    ir = make_ir(text_el("p1", text, bbox=BOX))
    wrong = "Độ chính xác đạt 947 phần trăm trên tập kiểm tra gồm 1200 mẫu"
    doc = reparsed({0: words_across(wrong, BOX)})

    issues = [i for i in validate(ir, ir, doc) if i.code is IssueCode.TRANSLATION_UNTRANSLATED]
    assert issues
    assert "94.7" in issues[0].detail["missing"]


def test_single_digits_are_not_checked() -> None:
    text = "Có 3 bước và 5 giai đoạn trong quy trình xử lý tài liệu này"
    ir = make_ir(text_el("p1", text, bbox=BOX))
    doc = reparsed({0: words_across(text.replace("3", "ba").replace("5", "năm"), BOX)})
    assert IssueCode.TRANSLATION_UNTRANSLATED not in codes(validate(ir, ir, doc))


# --------------------------------------------------------------------------- #
# 7. Kích thước file
# --------------------------------------------------------------------------- #


def test_bloated_output_warns() -> None:
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    doc = reparsed({0: words_across(SENTENCE, BOX)}, file_size=100_000_000)
    assert IssueCode.ASSET_WRITE_FAILED in codes(validate(ir, ir, doc, source_size=1_000_000))


def test_normal_size_passes() -> None:
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    doc = reparsed({0: words_across(SENTENCE, BOX)}, file_size=1_500_000)
    assert IssueCode.ASSET_WRITE_FAILED not in codes(validate(ir, ir, doc, source_size=1_000_000))


def test_unknown_source_size_skips_the_check() -> None:
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    doc = reparsed({0: words_across(SENTENCE, BOX)}, file_size=999_999_999)
    assert IssueCode.ASSET_WRITE_FAILED not in codes(validate(ir, ir, doc))
