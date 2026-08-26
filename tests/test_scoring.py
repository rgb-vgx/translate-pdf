"""Test cho DeterministicScorer — docs/08 §5.

Ba tính chất được bảo vệ ở đây, và cả ba đều là quyết định thiết kế chứ không
phải chi tiết cài đặt:

  1. trung bình NHÂN — một chiều sụp thì tổng sụp theo
  2. completeness dùng `min` — mất mát không bù được
  3. tín hiệu chưa đo KHÔNG được ngầm tính là đạt
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from conftest_validation import figure_el, make_ir, text_el  # noqa: E402

from app.domain.ir.enums import ElementType, IssueCode, Severity  # noqa: E402
from app.domain.ir.models import Issue  # noqa: E402
from app.validation.report import render_report, report_dict  # noqa: E402
from app.validation.scoring import (  # noqa: E402
    COMPONENT_WEIGHTS,
    DeterministicScorer,
    Signal,
    geometric_overall,
    weighted_mean,
)

S = DeterministicScorer()


def clean_ir(n: int = 4):
    return make_ir(*[text_el(f"p{i}", f"đoạn văn số {i} đủ dài để tính", order=i) for i in range(n)])


# --------------------------------------------------------------------------- #
# Trung bình nhân
# --------------------------------------------------------------------------- #


def test_geometric_mean_collapses_on_one_bad_component() -> None:
    """Dịch hoàn hảo nhưng mất ba trang KHÔNG phải điểm 0.8 — nó hỏng.

    Đây là toàn bộ lý do docs/08 chọn trung bình nhân: trung bình cộng che giấu
    thất bại thảm hoạ ở một chiều.
    """
    good = dict.fromkeys(COMPONENT_WEIGHTS, 1.0)
    broken = {**good, "completeness": 0.0}

    arithmetic = sum(broken[k] * w for k, w in COMPONENT_WEIGHTS.items())
    assert arithmetic == 0.75  # trung bình cộng vẫn cho điểm "chấp nhận được"
    # Trung bình nhân kéo về sát 0. Không bằng 0 tuyệt đối vì công thức có sàn
    # 1e-6 (log(0) không xác định); 1e-6^0.25 = 0.032. Vẫn dưới mọi ngưỡng giao.
    assert geometric_overall(broken) < 0.05


def test_perfect_components_give_perfect_overall() -> None:
    assert geometric_overall(dict.fromkeys(COMPONENT_WEIGHTS, 1.0)) == 1.0


def test_uniform_degradation_is_proportional() -> None:
    assert abs(geometric_overall(dict.fromkeys(COMPONENT_WEIGHTS, 0.8)) - 0.8) < 1e-6


# --------------------------------------------------------------------------- #
# Completeness dùng min
# --------------------------------------------------------------------------- #


def test_lost_figures_are_not_offset_by_intact_text() -> None:
    """Giữ 100% text không bù được cho việc rụng hết hình. Mất mát là mất mát."""
    src = make_ir(
        text_el("p1", "một đoạn văn đủ dài để đếm ký tự", order=0),
        figure_el("f1", order=1),
        figure_el("f2", order=2, bbox=(72.0, 520.0, 523.0, 700.0)),
    )
    tgt = make_ir(text_el("p1", "một đoạn văn đủ dài để đếm ký tự", order=0))

    score = S.score(src, tgt, [])
    assert score.completeness == 0.0
    assert score.overall < 0.05
    assert score.verdict == "needs_review"


def test_complete_document_scores_full_completeness() -> None:
    ir = clean_ir()
    assert S.score(ir, ir, []).completeness == 1.0


def test_translation_growth_does_not_penalise_completeness() -> None:
    """Bản dịch tiếng Việt dài hơn bản gốc — chỉ phạt khi NGẮN đi."""
    src = make_ir(text_el("p1", "Deep learning changed everything", order=0))
    tgt = make_ir(text_el("p1", "Học sâu đã thay đổi hoàn toàn mọi thứ trong lĩnh vực này", order=0))
    assert S.score(src, tgt, []).completeness == 1.0


def test_missing_element_issue_drives_completeness_down() -> None:
    ir = clean_ir(4)
    issues = [
        Issue(code=IssueCode.ELEMENT_MISSING_IN_OUTPUT, severity=Severity.ERROR, element_id="p1")
    ]
    assert S.score(ir, ir, issues).completeness == 0.75


# --------------------------------------------------------------------------- #
# Tín hiệu chưa đo
# --------------------------------------------------------------------------- #


def test_unmeasured_signal_is_dropped_not_assumed_perfect() -> None:
    measured, missing = weighted_mean(
        [Signal("a", 0.5, 0.5), Signal("b", None, 0.5)]
    )
    assert measured == 0.5, "b chưa đo thì trọng số của nó chia lại cho a"
    assert missing == ["b"]


def test_assuming_one_would_have_inflated_the_score() -> None:
    """Ghim lại đúng cái sai mà thiết kế này tránh."""
    naive = 0.5 * 0.5 + 1.0 * 0.5  # gán 1.0 cho thứ chưa đo
    honest, _ = weighted_mean([Signal("a", 0.5, 0.5), Signal("b", None, 0.5)])
    assert naive == 0.75
    assert honest < naive


def test_scorer_reports_what_it_could_not_measure() -> None:
    score = S.score(clean_ir(), clean_ir(), [])
    assert "semantic_similarity" in score.not_measured
    assert "graphic_fidelity_ssim" in score.not_measured
    assert "position_iou_vs_original" in score.not_measured
    # Không tiêm glyph_check -> phủ glyph là CHƯA ĐO, không phải đạt.
    assert "glyph_coverage" in score.not_measured


def test_glyph_signal_counts_when_measured() -> None:
    ir = clean_ir()
    issues = [Issue(code=IssueCode.FONT_GLYPH_MISSING, severity=Severity.ERROR, element_id="p1")]
    scorer = DeterministicScorer(measured_glyphs=True)
    score = scorer.score(ir, ir, issues)
    assert "glyph_coverage" not in score.not_measured
    assert score.rendering < 1.0


def test_extra_signals_from_orchestrator_are_used() -> None:
    ir = clean_ir()
    base = S.score(ir, ir, [])
    with_scale = S.score(ir, ir, [], extra={"mean_font_scale": 0.5})
    assert "font_scale" in base.not_measured
    assert "font_scale" not in with_scale.not_measured
    assert with_scale.rendering < base.rendering


# --------------------------------------------------------------------------- #
# Blocking & verdict
# --------------------------------------------------------------------------- #


def test_blocking_issue_forces_needs_review_regardless_of_score() -> None:
    ir = clean_ir(100)
    issues = [Issue(code=IssueCode.PLACEHOLDER_LOST, severity=Severity.ERROR, element_id="p1")]
    score = S.score(ir, ir, issues)
    assert score.overall > 0.75
    assert score.blocking_issues
    assert score.verdict == "needs_review"


def test_clean_document_is_good() -> None:
    assert S.score(clean_ir(), clean_ir(), []).verdict == "good"


def test_non_blocking_warning_does_not_block() -> None:
    ir = clean_ir(50)
    issues = [Issue(code=IssueCode.FONT_SUBSTITUTED, severity=Severity.INFO, element_id="p1")]
    assert not S.score(ir, ir, issues).blocking_issues


# --------------------------------------------------------------------------- #
# Điểm từng trang
# --------------------------------------------------------------------------- #


def test_page_with_errors_scores_below_a_clean_page() -> None:
    ir = make_ir(
        text_el("p0", "đoạn trên trang không lỗi", page=0, order=0),
        text_el("p1", "đoạn trên trang có lỗi", page=1, order=1),
        n_pages=2,
    )
    issues = [
        Issue(code=IssueCode.TEXT_COLLISION, severity=Severity.ERROR, page=1),
        Issue(code=IssueCode.TEXT_OVERFLOW, severity=Severity.ERROR, page=1),
    ]
    score = S.score(ir, ir, issues)
    assert score.per_page[1] < score.per_page[0]
    assert 1 in score.worst_pages


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #


def test_report_dict_is_json_serialisable() -> None:
    import json

    ir = clean_ir()
    issues = [Issue(code=IssueCode.TEXT_OVERFLOW, severity=Severity.ERROR, page=0)]
    payload = report_dict(S.score(ir, ir, issues), issues)
    text = json.dumps(payload, ensure_ascii=False)
    assert "verdict" in text
    assert payload["issues_by_code"]["text_overflow"] == 1


def test_report_names_what_was_not_measured() -> None:
    ir = clean_ir()
    out = render_report(S.score(ir, ir, []), [])
    assert "Chưa đo" in out
    assert "LaBSE" in out or "COMET" in out


def test_report_lists_blocking_issues() -> None:
    ir = clean_ir()
    issues = [
        Issue(code=IssueCode.ELEMENT_MISSING_IN_OUTPUT, severity=Severity.ERROR,
              page=2, message="đoạn p3 biến mất")
    ]
    out = render_report(S.score(ir, ir, issues), issues)
    assert "lỗi chặn giao" in out
    assert "element_missing_in_output" in out


# --------------------------------------------------------------------------- #
# Structural
# --------------------------------------------------------------------------- #


def test_unknown_elements_lower_structural_score() -> None:
    known = clean_ir(4)
    unknown = make_ir(
        *[
            text_el(f"p{i}", f"đoạn {i}", order=i, etype=ElementType.UNKNOWN)
            for i in range(4)
        ]
    )
    assert S.score(unknown, unknown, []).structural < S.score(known, known, []).structural


def test_empty_document_does_not_crash() -> None:
    ir = make_ir()
    score = S.score(ir, ir, [])
    assert 0.0 <= score.overall <= 1.0


def test_page_penalty_never_saturates_to_zero() -> None:
    """Trang hỏng nhiều vẫn phải phân biệt được với trang hỏng rất nhiều.

    Với phạt tuyến tính, bốn lỗi là trang chạm 0.00 và mọi trang tệ hơn đều
    bằng nhau — `worst_pages` hoà nhau hàng loạt và mất tác dụng duy nhất của
    nó là nói cho người dùng biết mở trang nào TRƯỚC.
    """
    ir = make_ir(
        *[text_el(f"p{i}", f"đoạn trên trang {i}", page=i, order=i) for i in range(3)],
        n_pages=3,
    )
    issues = (
        [Issue(code=IssueCode.TEXT_COLLISION, severity=Severity.ERROR, page=1)] * 4
        + [Issue(code=IssueCode.TEXT_COLLISION, severity=Severity.ERROR, page=2)] * 12
    )
    score = S.score(ir, ir, issues)

    assert score.per_page[2] > 0.0, "trang tệ nhất vẫn phải có điểm > 0"
    assert score.per_page[2] < score.per_page[1] < score.per_page[0]
    assert score.worst_pages[0] == 2, "trang tệ nhất phải đứng đầu danh sách"
