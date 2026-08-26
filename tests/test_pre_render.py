"""Test cho PreRenderValidator — docs/08 §2.

Mỗi check có một ca ĐẠT và một ca HỎNG. Không có PDF nào tham gia: LayoutPlan
được dựng bằng tay, đúng như thiết kế của tầng này.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from conftest_validation import (  # noqa: E402
    figure_el,
    make_ir,
    make_plan,
    placed,
    text_el,
)

from app.domain.ir.enums import ElementType, IssueCode, Severity  # noqa: E402
from app.domain.ir.models import Issue  # noqa: E402
from app.domain.ports import RenderConfig  # noqa: E402
from app.validation.pre_render import PreRenderValidator  # noqa: E402

V = PreRenderValidator()


def codes(issues) -> set[IssueCode]:
    return {i.code for i in issues}


# --------------------------------------------------------------------------- #
# 1. Completeness — check quan trọng nhất
# --------------------------------------------------------------------------- #


def test_every_element_placed_is_clean() -> None:
    ir = make_ir(text_el("p1", "xin chào"), text_el("p2", "thế giới", order=1))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 96)), placed("p2", (72, 110, 523, 134))]})
    assert IssueCode.ELEMENT_MISSING_IN_OUTPUT not in codes(V.validate(ir, ir, plan))


def test_unplaced_element_is_an_error() -> None:
    """Element biến mất lặng lẽ — thứ người dùng chỉ phát hiện khi đọc tới nơi."""
    ir = make_ir(text_el("p1", "xin chào"), text_el("p2", "thế giới", order=1))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 96))]})

    issues = V.validate(ir, ir, plan)
    missing = [i for i in issues if i.code is IssueCode.ELEMENT_MISSING_IN_OUTPUT]
    assert len(missing) == 1
    assert missing[0].element_id == "p2"
    assert missing[0].severity is Severity.ERROR


def test_deliberately_skipped_element_is_not_missing() -> None:
    """Header/footer do renderer vẽ lại tại chỗ cũ — engine khai báo, không phải mất."""
    ir = make_ir(
        text_el("p1", "xin chào"),
        text_el("h1", "Tạp chí X", order=1, etype=ElementType.HEADER),
    )
    plan = make_plan({0: [placed("p1", (72, 72, 523, 96))]}, skipped=["h1"])
    assert IssueCode.ELEMENT_MISSING_IN_OUTPUT not in codes(V.validate(ir, ir, plan))


def test_element_placed_twice_is_an_error() -> None:
    ir = make_ir(text_el("p1", "xin chào"))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 96)), placed("p1", (72, 400, 523, 424))]})
    assert IssueCode.TEXT_COLLISION in codes(V.validate(ir, ir, plan))


# --------------------------------------------------------------------------- #
# 2. Cỡ chữ tối thiểu
# --------------------------------------------------------------------------- #


def test_font_at_limit_passes() -> None:
    ir = make_ir(text_el("p1", "xin chào"))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 96), font_size=7.5)]})
    assert IssueCode.SHRINK_LIMIT_REACHED not in codes(V.validate(ir, ir, plan))


def test_font_below_limit_warns() -> None:
    ir = make_ir(text_el("p1", "xin chào"))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 96), font_size=6.0)]})
    issues = [i for i in V.validate(ir, ir, plan) if i.code is IssueCode.SHRINK_LIMIT_REACHED]
    assert len(issues) == 1
    assert issues[0].detail["font_size"] == 6.0


def test_min_font_size_comes_from_config() -> None:
    ir = make_ir(text_el("p1", "xin chào"))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 96), font_size=8.0)]})
    strict = RenderConfig(min_font_size=9.0)
    assert IssueCode.SHRINK_LIMIT_REACHED in codes(V.validate(ir, ir, plan, strict))


# --------------------------------------------------------------------------- #
# 3. Trong lề
# --------------------------------------------------------------------------- #


def test_block_inside_margins_passes() -> None:
    ir = make_ir(text_el("p1", "xin chào"))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 96))]})
    assert IssueCode.TEXT_OVERFLOW not in codes(V.validate(ir, ir, plan))


def test_two_point_tolerance_is_forgiven() -> None:
    """Dòng chữ thò ra 1pt vì đuôi chữ g/y/p không phải lỗi bố cục."""
    ir = make_ir(text_el("p1", "xin chào"))
    plan = make_plan({0: [placed("p1", (71.0, 72, 523, 96))]})
    assert IssueCode.TEXT_OVERFLOW not in codes(V.validate(ir, ir, plan))


def test_block_outside_margins_is_an_error() -> None:
    ir = make_ir(text_el("p1", "xin chào"))
    plan = make_plan({0: [placed("p1", (40.0, 72, 523, 96))]})
    issues = [i for i in V.validate(ir, ir, plan) if i.code is IssueCode.TEXT_OVERFLOW]
    assert len(issues) == 1
    assert issues[0].severity is Severity.ERROR


# --------------------------------------------------------------------------- #
# 4. Chồng lấn
# --------------------------------------------------------------------------- #


def test_stacked_blocks_do_not_collide() -> None:
    ir = make_ir(text_el("p1", "a"), text_el("p2", "b", order=1))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 96)), placed("p2", (72, 100, 523, 124))]})
    assert IssueCode.TEXT_COLLISION not in codes(V.validate(ir, ir, plan))


def test_overlapping_blocks_collide() -> None:
    ir = make_ir(text_el("p1", "a"), text_el("p2", "b", order=1))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 200)), placed("p2", (72, 80, 523, 210))]})
    issues = [i for i in V.validate(ir, ir, plan) if i.code is IssueCode.TEXT_COLLISION]
    assert issues
    assert issues[0].detail["iou"] > 0.01


def test_caption_may_sit_on_its_own_figure() -> None:
    """Miễn trừ ĐÚNG cặp caption↔anchor, không miễn trừ chung cho mọi caption."""
    fig = figure_el("f1", bbox=(72, 300, 523, 500))
    cap = text_el(
        "c1", "Hình 1: sơ đồ", order=1, bbox=(72, 460, 523, 495),
        etype=ElementType.CAPTION, anchor_id="f1",
    )
    ir = make_ir(fig, cap)
    plan = make_plan({0: [placed("f1", (72, 300, 523, 500)), placed("c1", (72, 460, 523, 495))]})
    assert IssueCode.TEXT_COLLISION not in codes(V.validate(ir, ir, plan))


def test_caption_over_someone_elses_figure_still_collides() -> None:
    fig = figure_el("f1", bbox=(72, 300, 523, 500))
    cap = text_el(
        "c1", "Hình 2: bảng khác", order=1, bbox=(72, 460, 523, 495),
        etype=ElementType.CAPTION, anchor_id="f_other",
    )
    ir = make_ir(fig, cap)
    plan = make_plan({0: [placed("f1", (72, 300, 523, 500)), placed("c1", (72, 460, 523, 495))]})
    assert IssueCode.TEXT_COLLISION in codes(V.validate(ir, ir, plan))


def test_systemic_collision_collapses_to_one_issue() -> None:
    """Bố cục cả trang hỏng là MỘT lỗi, không phải N lỗi — bài học từ Dolphin.

    Sáu khối chồng lên nhau hoàn toàn sinh ra 15 cặp va chạm. Liệt kê 15 dòng
    thì chôn mất tín hiệu; nguyên nhân chỉ có một.
    """
    els = [text_el(f"p{i}", f"khối {i}", order=i) for i in range(6)]
    ir = make_ir(*els)
    plan = make_plan({0: [placed(f"p{i}", (72, 72 + i, 523, 400)) for i in range(6)]})

    issues = [i for i in V.validate(ir, ir, plan) if i.code is IssueCode.TEXT_COLLISION]
    assert len(issues) == 1
    assert issues[0].detail["n_collisions"] == 15
    assert issues[0].detail["n_items"] == 6
    assert issues[0].element_id is None  # lỗi của TRANG, không của một khối


# --------------------------------------------------------------------------- #
# 5. Text đè hình/bảng
# --------------------------------------------------------------------------- #


def test_text_beside_figure_is_fine() -> None:
    ir = make_ir(figure_el("f1", bbox=(72, 300, 300, 500)),
                 text_el("p1", "văn bản", order=1, bbox=(320, 300, 523, 400)))
    plan = make_plan({0: [placed("f1", (72, 300, 300, 500)), placed("p1", (320, 300, 523, 400))]})
    assert IssueCode.TEXT_COLLISION not in codes(V.validate(ir, ir, plan))


def test_text_on_top_of_figure_is_an_error() -> None:
    ir = make_ir(figure_el("f1", bbox=(72, 300, 523, 500)),
                 text_el("p1", "văn bản", order=1, bbox=(100, 350, 400, 420)))
    plan = make_plan({0: [placed("f1", (72, 300, 523, 500)), placed("p1", (100, 350, 400, 420))]})
    issues = [i for i in V.validate(ir, ir, plan) if i.code is IssueCode.TEXT_COLLISION]
    assert any(i.detail.get("graphic_id") == "f1" for i in issues)


# --------------------------------------------------------------------------- #
# 6. Thứ tự đọc
# --------------------------------------------------------------------------- #


def test_increasing_reading_order_passes() -> None:
    ir = make_ir(text_el("p1", "a", order=0), text_el("p2", "b", order=1))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 96)), placed("p2", (72, 110, 523, 134))]})
    assert IssueCode.READING_ORDER_LOW_CONFIDENCE not in codes(V.validate(ir, ir, plan))


def test_inverted_reading_order_warns() -> None:
    ir = make_ir(text_el("p1", "a", order=5), text_el("p2", "b", order=1))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 96)), placed("p2", (72, 110, 523, 134))]})
    issues = [
        i for i in V.validate(ir, ir, plan) if i.code is IssueCode.READING_ORDER_LOW_CONFIDENCE
    ]
    assert len(issues) == 1
    assert issues[0].element_id == "p2"


# --------------------------------------------------------------------------- #
# 7. Glyph coverage — tiêm vào, mặc định KHÔNG đo
# --------------------------------------------------------------------------- #


def test_glyph_check_is_skipped_when_not_injected() -> None:
    ir = make_ir(text_el("p1", "chữ tiếng Việt có dấu đầy đủ"))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 96))]})
    assert not V.measures_glyphs
    assert IssueCode.FONT_GLYPH_MISSING not in codes(V.validate(ir, ir, plan))


def test_injected_glyph_check_reports_missing_glyphs() -> None:
    def always_missing(style, text):
        return [Issue(code=IssueCode.FONT_GLYPH_MISSING, severity=Severity.ERROR,
                      message="thiếu ế ộ ữ")]

    v = PreRenderValidator(glyph_check=always_missing)
    ir = make_ir(text_el("p1", "chữ tiếng Việt có dấu đầy đủ"))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 96))]})

    issues = [i for i in v.validate(ir, ir, plan) if i.code is IssueCode.FONT_GLYPH_MISSING]
    assert v.measures_glyphs
    assert len(issues) == 1
    # Issue trả về từ hàm tiêm không biết mình thuộc element nào — validator gắn vào.
    assert issues[0].element_id == "p1"
    assert issues[0].page == 0


def test_real_resolve_font_plugs_in_unchanged() -> None:
    """`resolve_font` của app/rendering/fonts.py khớp chữ ký GlyphCheck.

    Test được phép import cả hai tầng — nó không nằm trong đồ thị import mà
    contract kiến trúc quản. Đây là chỗ đúng để chứng minh hai bên còn ráp được
    với nhau, thay vì nới lỏng contract.
    """
    from app.rendering.fonts import resolve_font

    def glyph_check(style, text):
        return resolve_font(style, text, lang="vi").issues

    v = PreRenderValidator(glyph_check=glyph_check)
    ir = make_ir(text_el("p1", "chữ tiếng Việt có dấu đầy đủ"))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 96))]})
    assert IssueCode.FONT_GLYPH_MISSING not in codes(v.validate(ir, ir, plan))


def test_collision_bbox_is_the_overlap_not_the_union() -> None:
    """bbox của issue phải CHỈ VÀO chỗ hỏng.

    Hợp của hai khối nằm ở hai đầu trang là một hình chữ nhật cao gần bằng cả
    trang — vẽ nó lên trang thì không khoanh vào đâu cả. Vùng giao mới là chỗ
    chữ thật sự đè lên chữ.
    """
    ir = make_ir(text_el("p1", "a"), text_el("p2", "b", order=1))
    plan = make_plan({0: [placed("p1", (72, 72, 523, 400)), placed("p2", (72, 380, 523, 700))]})

    issues = [i for i in V.validate(ir, ir, plan) if i.code is IssueCode.TEXT_COLLISION]
    assert issues
    box = issues[0].bbox
    assert (box.y0, box.y1) == (380.0, 400.0), "phải là vùng giao 380–400"
    assert box.height < 30, "không được cao bằng hợp của hai khối"
