"""Test cho placeholder registry.

Trường hợp trung tâm là đúng ví dụ trong problem.md §10:
    "The model computes $D = \\{d_1,...,d_M\\}$ using RAG."
 -> "The model computes ⟦M1⟧ using RAG."
 -> "Mô hình tính toán ⟦M1⟧ bằng RAG."
 -> "Mô hình tính toán $D = \\{d_1,...,d_M\\}$ bằng RAG."
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app.domain.ir.enums import IssueCode, ProtectedKind, Severity  # noqa: E402
from app.domain.ir.inline import (  # noqa: E402
    InlineCitation,
    InlineCrossRef,
    InlineMath,
    InlineText,
    plain_text,
)
from app.translation.placeholders import (  # noqa: E402
    check_translation,
    protect,
    restore,
    strip_meta_prefix,
    verify,
)

LATEX = r"D = \{d_1,\dots,d_M\}"


def sample():
    return [
        InlineText(text="The model computes "),
        InlineMath(latex=LATEX, display=False),
        InlineText(text=" using RAG."),
    ]


# --------------------------------------------------------------------------- #
# Vòng đời cơ bản
# --------------------------------------------------------------------------- #


def test_protect_translate_restore_roundtrip() -> None:
    p = protect(sample())
    assert p.text == "The model computes ⟦M1⟧ using RAG."

    llm_output = "Mô hình tính toán ⟦M1⟧ bằng RAG."
    assert verify(p, llm_output) == []

    res = restore(p, llm_output)
    assert res.ok and not res.repaired
    assert plain_text(res.content) == f"Mô hình tính toán {LATEX} bằng RAG."


def test_restored_math_is_the_same_object_not_a_copy() -> None:
    """Bất biến trung tâm: công thức sau dịch LÀ object công thức ban đầu."""
    content = sample()
    original_math = content[1]
    p = protect(content)
    res = restore(p, "Mô hình tính toán ⟦M1⟧ bằng RAG.")
    restored_math = [r for r in res.content if isinstance(r, InlineMath)][0]
    assert restored_math is original_math


def test_citation_not_confused_with_placeholder_bracket() -> None:
    """Lý do không dùng format [MATH_001]: nó đụng citation [12]."""
    content = [
        InlineText(text="Prior work "),
        InlineCitation(raw="[12]", keys=["ref_12"]),
        InlineText(text=" showed that ["),
        InlineText(text="sic"),
        InlineText(text="] brackets are common."),
    ]
    p = protect(content)
    assert "⟦C1⟧" in p.text
    res = restore(p, p.text.replace("Prior work", "Công trình trước"))
    assert plain_text(res.content).count("[12]") == 1


# --------------------------------------------------------------------------- #
# Bảo vệ mẫu nằm trong text thường
# --------------------------------------------------------------------------- #


def test_protect_url_email_doi_in_plain_text() -> None:
    content = [InlineText(text="See https://arxiv.org/abs/1706.03762 or mail a@b.edu for 10.1145/3292500.")]
    p = protect(content)
    kinds = {ph.kind for ph in p.placeholders.values()}
    assert ProtectedKind.URL in kinds
    assert ProtectedKind.EMAIL in kinds
    assert "arxiv.org" not in p.text  # đã được thay bằng token


def test_url_is_not_eaten_by_number_pattern() -> None:
    """Thứ tự collect quan trọng: mẫu dài trước mẫu ngắn."""
    content = [InlineText(text="Baseline scores 27.3 BLEU, see https://x.io/v2/10ms/report")]
    p = protect(content, protect_numbers=True)
    urls = [ph for ph in p.placeholders.values() if ph.kind is ProtectedKind.URL]
    assert len(urls) == 1
    assert urls[0].raw == "https://x.io/v2/10ms/report"


def test_bracket_citation_in_plain_text() -> None:
    p = protect([InlineText(text="as shown in [12, 15] and [3].")])
    cits = [ph for ph in p.placeholders.values() if ph.kind is ProtectedKind.CITATION]
    assert {c.raw for c in cits} == {"[12, 15]", "[3]"}


def test_author_year_citation() -> None:
    p = protect([InlineText(text="the Transformer (Vaswani et al., 2017) changed things")])
    cits = [ph for ph in p.placeholders.values() if ph.kind is ProtectedKind.CITATION]
    assert cits and cits[0].raw == "(Vaswani et al., 2017)"


def test_enforced_glossary_term_is_hard_replaced() -> None:
    p = protect(
        [InlineText(text="The attention mechanism is central.")],
        glossary_enforced={"attention mechanism": "cơ chế chú ý"},
    )
    res = restore(p, p.text.replace("The", "").replace("is central.", "là trung tâm."))
    assert "cơ chế chú ý" in plain_text(res.content)


# --------------------------------------------------------------------------- #
# Cross-reference: bản địa hoá nhãn, giữ số
# --------------------------------------------------------------------------- #


def test_crossref_label_is_localized_number_preserved() -> None:
    content = [InlineText(text="As shown in "), InlineCrossRef(raw="Figure 3", ref_kind="figure", number="3"),
               InlineText(text=", results improve.")]
    p = protect(content)
    res = restore(p, "Như trong ⟦R1⟧, kết quả cải thiện.", target_lang="vi")
    assert plain_text(res.content) == "Như trong Hình 3, kết quả cải thiện."


def test_crossref_detected_in_plain_text() -> None:
    p = protect([InlineText(text="see Table 2 and Eq. (7) and Section 3.1")])
    refs = [ph for ph in p.placeholders.values() if ph.kind is ProtectedKind.CROSS_REF]
    assert len(refs) == 3
    res = restore(p, p.text.replace("see", "xem").replace("and", "và"), target_lang="vi")
    out = plain_text(res.content)
    assert "Bảng 2" in out and "Phương trình 7" in out and "Mục 3.1" in out


# --------------------------------------------------------------------------- #
# Khoan dung với biến dạng
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "mutated",
    ["Mô hình tính [[M1]] bằng RAG.", "Mô hình tính ⟦ M1 ⟧ bằng RAG.",
     "Mô hình tính 〔M1〕 bằng RAG.", "Mô hình tính <M1> bằng RAG.",
     "Mô hình tính ⟦m1⟧ bằng RAG."],
)
def test_tolerant_restore_of_mutated_tokens(mutated: str) -> None:
    p = protect(sample())
    res = restore(p, mutated)
    assert LATEX in plain_text(res.content)
    assert res.repaired
    assert any(i.code is IssueCode.PLACEHOLDER_MUTATED for i in res.issues)


def test_lost_placeholder_is_reinserted_not_dropped() -> None:
    """P6: nội dung được bảo vệ không bao giờ biến mất, kể cả khi LLM xoá token."""
    p = protect(sample())
    res = restore(p, "Mô hình tính toán bằng RAG.")  # ⟦M1⟧ biến mất
    assert LATEX in plain_text(res.content)          # vẫn còn, được chèn lại
    assert res.repaired
    assert any(i.code is IssueCode.PLACEHOLDER_LOST and i.severity is Severity.ERROR
               for i in res.issues)


def test_duplicated_placeholder_is_flagged() -> None:
    p = protect(sample())
    issues = verify(p, "Mô hình ⟦M1⟧ tính ⟦M1⟧ bằng RAG.")
    assert any(i.code is IssueCode.PLACEHOLDER_DUPLICATED for i in issues)


def test_unknown_placeholder_is_flagged_and_kept_visible() -> None:
    p = protect(sample())
    res = restore(p, "Mô hình ⟦M1⟧ và ⟦M9⟧ bằng RAG.")
    assert any(i.code is IssueCode.PLACEHOLDER_MUTATED for i in res.issues)


def test_multiple_placeholders_keep_order() -> None:
    content = [
        InlineText(text="Given "),
        InlineMath(latex="x_i"),
        InlineText(text=" and "),
        InlineMath(latex="y_i"),
        InlineText(text=", see "),
        InlineCitation(raw="[7]"),
        InlineText(text="."),
    ]
    p = protect(content)
    assert p.text == "Given ⟦M1⟧ and ⟦M2⟧, see ⟦C1⟧."
    res = restore(p, "Cho ⟦M1⟧ và ⟦M2⟧, xem ⟦C1⟧.")
    assert plain_text(res.content) == "Cho x_i và y_i, xem [7]."


# --------------------------------------------------------------------------- #
# Kiểm tra chất lượng bản dịch
# --------------------------------------------------------------------------- #


def test_summarization_is_caught_by_length_ratio() -> None:
    """Lỗi nguy hiểm nhất: LLM tóm tắt thay vì dịch. Rất khó thấy bằng mắt."""
    src = "The encoder maps an input sequence of symbol representations to a sequence " * 3
    issues = check_translation(src, "Bộ mã hoá ánh xạ chuỗi đầu vào.")
    assert any(i.code is IssueCode.LENGTH_RATIO_ANOMALY and i.severity is Severity.ERROR
               for i in issues)


def test_normal_en_vi_expansion_is_not_flagged() -> None:
    src = "The model computes a representation using self-attention."
    tgt = "Mô hình tính toán một biểu diễn bằng cách sử dụng cơ chế tự chú ý."
    assert check_translation(src, tgt) == []


def test_empty_translation_is_error() -> None:
    assert any(i.code is IssueCode.TRANSLATION_FAILED for i in check_translation("abc def", "   "))


def test_meta_prefix_detected_and_stripped() -> None:
    out = "Here is the translation: Mô hình tính toán."
    assert any(i.code is IssueCode.TRANSLATION_FAILED for i in check_translation("The model computes.", out))
    assert strip_meta_prefix(out).startswith("the translation")  # strip lớp đầu


def test_hints_are_generated_for_prompt() -> None:
    p = protect(sample())
    assert p.hints == {"⟦M1⟧": "công thức toán"}


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
