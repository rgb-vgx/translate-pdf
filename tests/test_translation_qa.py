"""Test cho TranslationQaValidator — lỗi thoái hoá của LLM.

Chế độ hỏng ở đây lọt qua MỌI hàng rào có sẵn, và đó là lý do module này tồn
tại. Mỗi test dưới đây khẳng định đúng điều ấy.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from conftest_validation import make_ir, text_el  # noqa: E402

from app.domain.ir.enums import ElementType, IssueCode  # noqa: E402
from app.validation.translation_qa import (  # noqa: E402
    TranslationQaValidator,
    repeated_tail_length,
)

V = TranslationQaValidator()

CLEAN = "Mô hình học sâu đã thay đổi cách chúng ta xử lý ngôn ngữ tự nhiên"
#: 23 lần lặp là con số quan trọng: nó đủ nhiều để chắc chắn là thoái hoá,
#: nhưng vẫn giữ tỉ lệ độ dài BÊN TRONG khoảng [0.70, 2.00] mà tầng dịch chấp
#: nhận. Đó chính là khe hở mà module này bịt.
LOOPED = "Mô hình học sâu đã thay đổi cách chúng ta " + "của " * 23


def validate(ir):
    return V.validate(ir, ir)


# --------------------------------------------------------------------------- #
# Thuật toán dò
# --------------------------------------------------------------------------- #


def test_detects_repeating_period() -> None:
    pattern, count = repeated_tail_length("Một câu bình thường " + "của " * 20)
    assert pattern == "của "
    assert count == 20


def test_reports_shortest_period() -> None:
    """`của của của…` phải là chu kỳ 'của ', không phải 'của của '."""
    pattern, _ = repeated_tail_length("Câu dẫn ở đây " + "của " * 24)
    assert pattern.strip() == "của"


def test_normal_text_has_no_repeat() -> None:
    assert repeated_tail_length(CLEAN) == ("", 0)


def test_empty_text_is_safe() -> None:
    assert repeated_tail_length("") == ("", 0)


def test_a_few_repeats_are_not_degenerate() -> None:
    """Văn bản thật có lặp — chỉ lặp rất nhiều lần mới là hỏng."""
    assert repeated_tail_length("Danh sách: " + "x " * 5) == ("", 0)


# --------------------------------------------------------------------------- #
# Vì sao module này cần thiết
# --------------------------------------------------------------------------- #


def test_looping_output_passes_existing_length_check() -> None:
    """Ghim lại lỗ hổng: đuôi lặp nằm gọn trong ngưỡng tỉ lệ độ dài [0.70, 2.00].

    `check_translation` của tầng dịch không thấy gì bất thường ở đây — đó là lý
    do TranslationQaValidator tồn tại chứ không phải chồng chéo với nó.
    """
    from app.translation.placeholders import check_translation

    source = "Deep learning changed how we process natural language in modern systems today"
    ratio = len(LOOPED) / len(source)
    assert 0.70 <= ratio <= 2.00
    assert not [i for i in check_translation(source, LOOPED)
                if i.code is IssueCode.LENGTH_RATIO_ANOMALY]


def test_looping_output_is_caught_here() -> None:
    ir = make_ir(text_el("p1", LOOPED))
    issues = [i for i in validate(ir) if i.code is IssueCode.TRANSLATION_FAILED]
    assert len(issues) == 1
    assert issues[0].element_id == "p1"
    assert issues[0].detail["count"] >= 8


def test_clean_translation_is_untouched() -> None:
    ir = make_ir(text_el("p1", CLEAN))
    assert not validate(ir)


def test_short_text_is_skipped() -> None:
    """'Bảng 1 Bảng 1 Bảng 1' là dữ liệu thật, không phải model kẹt vòng lặp."""
    ir = make_ir(text_el("p1", "Bảng 1 " * 4))
    assert not validate(ir)


def test_equations_are_not_checked() -> None:
    ir = make_ir(text_el("p1", LOOPED, etype=ElementType.CODE_BLOCK))
    assert not validate(ir)


# --------------------------------------------------------------------------- #
# Đoạn trùng nhau — lỗi ghép batch
# --------------------------------------------------------------------------- #


def test_duplicate_paragraphs_on_a_page_are_one_issue() -> None:
    """Translator trả cùng kết quả cho nhiều unit — MỘT lỗi, không phải N lỗi."""
    ir = make_ir(
        text_el("p0", CLEAN, order=0),
        text_el("p1", CLEAN, order=1),
        text_el("p2", CLEAN, order=2),
        text_el("p3", "Một đoạn văn khác hoàn toàn về chủ đề khác biệt", order=3),
    )
    issues = validate(ir)
    assert len(issues) == 1
    assert issues[0].page == 0
    assert issues[0].element_id is None
    assert issues[0].detail["n_duplicate"] == 2


def test_distinct_paragraphs_are_clean() -> None:
    ir = make_ir(
        *[
            text_el(f"p{i}", f"Đoạn văn thứ {i} nói về một chủ đề riêng biệt", order=i)
            for i in range(5)
        ]
    )
    assert not validate(ir)


def test_two_paragraphs_are_too_few_to_judge() -> None:
    ir = make_ir(text_el("p0", CLEAN, order=0), text_el("p1", CLEAN, order=1))
    assert not validate(ir)


def test_duplicates_are_counted_per_page() -> None:
    """Cùng một câu ở hai trang khác nhau là bình thường (tiêu đề mục, chú thích)."""
    ir = make_ir(
        text_el("p0", CLEAN, page=0, order=0),
        text_el("p1", CLEAN, page=1, order=1),
        n_pages=2,
    )
    assert not validate(ir)
