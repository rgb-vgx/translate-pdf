"""Test cho RoundtripValidator — docs/08 §3.1, check giá trị nhất của hệ thống.

`Reparse` được tiêm vào nên không có PDF nào ở đây: mỗi test dựng đúng thứ mà
việc đọc lại PDF ĐÁNG LẼ trả về, kể cả những kiểu hỏng khó tạo ra bằng PDF thật.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from conftest_validation import (  # noqa: E402
    fake_reparse,
    make_ir,
    reparsed,
    text_el,
    words_across,
)

from app.domain.ir.enums import IssueCode  # noqa: E402
from app.validation.roundtrip import (  # noqa: E402
    RoundtripValidator,
    normalize_ws,
    similarity,
)

BOX = (72.0, 72.0, 523.0, 96.0)
SENTENCE = "Mô hình học sâu đã thay đổi cách chúng ta xử lý ngôn ngữ tự nhiên"


def validate(ir, doc):
    v = RoundtripValidator(fake_reparse(doc), "out.pdf")
    return v.validate(ir, ir)


def codes(issues):
    return {i.code for i in issues}


# --------------------------------------------------------------------------- #
# Chuẩn hoá
# --------------------------------------------------------------------------- #


def test_normalize_collapses_whitespace() -> None:
    assert normalize_ws("  a\n\n b\t c  ") == "a b c"


def test_normalize_unifies_unicode_forms() -> None:
    """PyMuPDF có thể trả `ế` ở dạng tổ hợp còn IR giữ dạng dựng sẵn.

    Không chuẩn hoá NFC thì MỌI element tiếng Việt đều bị báo lệch — check đắt
    giá nhất của hệ thống sẽ báo động giả trên mọi tài liệu.
    """
    composed = "ế"          # ế dựng sẵn
    decomposed = "ế"  # e + ◌̂ + ◌́
    assert composed != decomposed
    assert normalize_ws(composed) == normalize_ws(decomposed)


# --------------------------------------------------------------------------- #
# Khớp
# --------------------------------------------------------------------------- #


def test_matching_output_is_clean() -> None:
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    doc = reparsed({0: words_across(SENTENCE, BOX)})
    assert not validate(ir, doc)


def test_short_elements_are_skipped() -> None:
    """Chuỗi 3 ký tự cho tỉ lệ tương đồng nhiễu tới mức vô dụng."""
    ir = make_ir(text_el("p1", "12", bbox=BOX))
    doc = reparsed({0: []})
    assert not validate(ir, doc)


# --------------------------------------------------------------------------- #
# Mất nội dung
# --------------------------------------------------------------------------- #


def test_missing_element_is_an_error() -> None:
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    doc = reparsed({0: []})
    issues = validate(ir, doc)
    assert [i.code for i in issues] == [IssueCode.ELEMENT_MISSING_IN_OUTPUT]
    assert issues[0].element_id == "p1"


def test_text_drawn_somewhere_else_counts_as_missing() -> None:
    """Vẽ đúng chữ nhưng sai chỗ vẫn là lỗi — người đọc vẫn đọc sai."""
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    doc = reparsed({0: words_across(SENTENCE, (72.0, 600.0, 523.0, 624.0))})
    assert IssueCode.ELEMENT_MISSING_IN_OUTPUT in codes(validate(ir, doc))


def test_missing_page_is_an_error() -> None:
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX, page=1), n_pages=2)
    doc = reparsed({0: []})
    issues = validate(ir, doc)
    assert issues[0].code is IssueCode.ELEMENT_MISSING_IN_OUTPUT
    assert "trang 1" in issues[0].message


# --------------------------------------------------------------------------- #
# Sai khác nội dung
# --------------------------------------------------------------------------- #


def test_partial_mismatch_is_reported() -> None:
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    truncated = " ".join(SENTENCE.split()[:-2])
    doc = reparsed({0: words_across(truncated, BOX)})

    issues = validate(ir, doc)
    assert [i.code for i in issues] == [IssueCode.ROUNDTRIP_MISMATCH]
    assert issues[0].detail["similarity"] < 0.98


def test_broken_encoding_is_caught() -> None:
    """`ữ` -> `u`: font thiếu glyph, PyMuPDF trả ký tự thay thế chứ không phải U+FFFD.

    Đây là ca mà quét tofu KHÔNG bắt được, và là lý do round-trip tồn tại. Xem
    comment đầu app/rendering/pdf/renderer.py.
    """
    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    stripped = (
        SENTENCE.replace("ô", "o").replace("ọ", "o").replace("â", "a")
        .replace("ổ", "o").replace("ú", "u").replace("ử", "u")
        .replace("ý", "y").replace("ữ", "u").replace("ự", "u")
        .replace("ã", "a").replace("đ", "d").replace("ế", "e")
    )
    assert stripped != SENTENCE
    doc = reparsed({0: words_across(stripped, BOX)})

    issues = validate(ir, doc)
    assert issues, "chữ vỡ dấu phải bị bắt — không lớp nào khác bắt được ca này"
    assert issues[0].code is IssueCode.ROUNDTRIP_MISMATCH


def test_similarity_is_symmetric_and_bounded() -> None:
    assert similarity("", "") == 1.0
    assert similarity("abc", "") == 0.0
    assert similarity("abc", "abc") == 1.0
    assert 0.0 < similarity("abcdef", "abcxef") < 1.0


# --------------------------------------------------------------------------- #
# Đọc lại đúng một lần
# --------------------------------------------------------------------------- #


def test_reparse_is_called_once_and_cached() -> None:
    """Mở và parse cùng một PDF hai lần là lãng phí đúng bằng một lần parse."""
    calls: list[str] = []
    doc = reparsed({0: words_across(SENTENCE, BOX)})

    def counting(path: str):
        calls.append(path)
        return doc

    ir = make_ir(text_el("p1", SENTENCE, bbox=BOX))
    v = RoundtripValidator(counting, "out.pdf")
    v.validate(ir, ir)
    v.validate(ir, ir)
    assert calls == ["out.pdf"]
