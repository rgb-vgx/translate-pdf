"""Column-flow layout engine + thang nới lỏng để nhét text đã dịch.

Thiết kế: docs/07-rendering.md §3

Hai quyết định kiến trúc thể hiện trong module này:

  ADR-5  Layout là DÒNG CHẢY THEO CỘT, không phải fit từng hộp độc lập.
         Fit từng hộp cho ra trang mà mỗi khối một cỡ chữ — trông như lỗi in.

  §8     LayoutEngine là hàm THUẦN: IR vào, LayoutPlan (toạ độ + cỡ chữ + ngắt
         dòng) ra. Không chạm PDF, không cần font thật để test. Renderer chỉ là
         thợ vẽ nhận toạ độ đã tính sẵn.

Đo bề rộng chữ đi qua protocol `TextMeasurer`. Production dùng uharfbuzz/fontTools
để shaping thật; ở đây có sẵn một implement xấp xỉ để test thuật toán bằng số.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Protocol, Sequence

from app.domain.ir.enums import IssueCode, Severity
from app.domain.ir.geometry import BBox
from app.domain.ir.models import Issue

# --------------------------------------------------------------------------- #
# Chính sách — giá trị khởi điểm, calibrate trên corpus thật
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class FitPolicy:
    min_font_scale: float = 0.88
    """Không bao giờ co quá 12%: dưới mức đó mắt nhận ra ngay."""

    min_font_size: float = 7.5
    """Sàn tuyệt đối theo point — dưới ngưỡng này text in ra không đọc được."""

    min_leading_scale: float = 0.875
    """1.20 -> 1.05 line-height."""

    min_tracking: float = -0.015
    """Tracking âm tối đa, đơn vị em."""

    min_space_scale: float = 0.60
    """Khoảng cách giữa các khối nén tối đa còn 60%."""

    heading_font_penalty: float = 3.0
    """Heading nhỏ đi làm vỡ phân cấp thị giác -> phạt nặng gấp 3."""

    max_overflow_pt: float = 2.0
    """Dung sai tràn coi như chấp nhận được (làm tròn số thực)."""

    vietnamese_line_gain: float = 1.06
    """Dấu thanh chồng (ế, ộ, ữ) cần thêm ~6% chiều cao dòng."""


DEFAULT_POLICY = FitPolicy()


# --------------------------------------------------------------------------- #
# Đo chữ
# --------------------------------------------------------------------------- #


class TextMeasurer(Protocol):
    def text_width(self, text: str, font_key: str, size: float, tracking: float = 0.0) -> float: ...
    def line_height(self, font_key: str, size: float) -> float: ...


@dataclass
class ApproxMeasurer:
    """Đo xấp xỉ theo bề rộng trung bình ký tự.

    KHÔNG dùng trong production — thay bằng uharfbuzz shaping thật. Tồn tại để
    thuật toán flow có thể được test bằng số học thuần tuý, không cần file font.
    """

    avg_char_ratio: float = 0.50
    """Bề rộng trung bình một ký tự theo tỉ lệ font size (serif ~0.5em)."""

    line_height_ratio: float = 1.20

    #: Ký tự hẹp/rộng bất thường — đủ để test không bị sai lệch một chiều.
    _narrow = set("iljtfrI.,;:'!|()[]{} ")
    _wide = set("mwMW@%")

    def text_width(self, text: str, font_key: str, size: float, tracking: float = 0.0) -> float:
        total = 0.0
        for ch in text:
            if ch in self._narrow:
                total += 0.32
            elif ch in self._wide:
                total += 0.85
            else:
                total += self.avg_char_ratio
        return size * total + tracking * size * max(0, len(text) - 1)

    def line_height(self, font_key: str, size: float) -> float:
        return size * self.line_height_ratio


# --------------------------------------------------------------------------- #
# Nới lỏng
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Relaxation:
    font_scale: float = 1.0
    leading_scale: float = 1.0
    tracking: float = 0.0
    space_scale: float = 1.0

    def penalty(self, *, is_heading: bool = False, policy: FitPolicy = DEFAULT_POLICY) -> float:
        """Phạt theo mức độ mắt người nhận ra được. Xem bảng docs/07 §3."""
        heading_mult = policy.heading_font_penalty if is_heading else 1.0
        return (
            6.0 * (1.0 - self.font_scale) * heading_mult
            + 2.0 * (1.0 - self.leading_scale)
            + 1.5 * abs(self.tracking) / 0.015
            + 0.5 * (1.0 - self.space_scale)
        )


def relaxation_ladder(policy: FitPolicy = DEFAULT_POLICY) -> list[Relaxation]:
    """Sinh thang nới lỏng, sắp theo penalty tăng dần.

    Thứ tự các bậc phản ánh mức độ dễ nhận ra:
        1. nén khoảng cách giữa khối  (gần như vô hình)
        2. giảm leading               (khó thấy nếu đều toàn cột)
        3. tracking âm nhẹ            (khó thấy)
        4. giảm font                  (thấy được, nhưng chấp nhận được nếu ĐỀU)
    """
    spaces = [1.0, 0.85, 0.70, policy.min_space_scale]
    leadings = [1.0, 0.96, 0.92, policy.min_leading_scale]
    trackings = [0.0, -0.005, -0.010, policy.min_tracking]
    fonts = [1.0, 0.97, 0.94, 0.91, policy.min_font_scale]

    out = [
        Relaxation(font_scale=f, leading_scale=l, tracking=t, space_scale=s)
        for s in spaces
        for l in leadings
        for t in trackings
        for f in fonts
    ]
    out.sort(key=lambda r: r.penalty())
    return out


LADDER = relaxation_ladder()


# --------------------------------------------------------------------------- #
# Ngắt dòng
# --------------------------------------------------------------------------- #


def wrap_text(
    text: str,
    width: float,
    measurer: TextMeasurer,
    *,
    font_key: str,
    size: float,
    tracking: float = 0.0,
    first_indent: float = 0.0,
) -> list[str]:
    """Greedy first-fit line breaking.

    MVP dùng greedy: nhanh, đủ tốt cho text căn trái. Với text justified nên nâng
    cấp lên Knuth-Plass (docs/07 §4) — greedy tạo 'sông' khoảng trắng xấu.

    Từ dài hơn cả dòng KHÔNG bị cắt: thà tràn ngang còn hơn cắt sai (URL, định danh).
    """
    words = text.split()
    if not words:
        return [""]

    lines: list[str] = []
    cur: list[str] = []
    avail = max(1.0, width - first_indent)

    for w in words:
        trial = " ".join([*cur, w])
        if measurer.text_width(trial, font_key, size, tracking) <= avail or not cur:
            cur.append(w)
        else:
            lines.append(" ".join(cur))
            cur = [w]
            avail = width
    if cur:
        lines.append(" ".join(cur))
    return lines


# --------------------------------------------------------------------------- #
# Khối và kết quả
# --------------------------------------------------------------------------- #


@dataclass
class FlowItem:
    """Một khối cần đặt vào cột."""

    id: str
    text: str
    font_key: str = "serif"
    font_size: float = 10.0
    base_line_height: float | None = None
    is_heading: bool = False
    keep_with_next: bool = False
    """Heading không được đứng một mình ở cuối cột (orphan control)."""
    unbreakable: bool = False
    """Figure, equation, bảng nhỏ: hoặc vừa trọn, hoặc đẩy sang cột sau."""
    fixed_height: float | None = None
    """Chiều cao cố định (figure/equation) — không phụ thuộc ngắt dòng."""
    space_before: float = 0.0
    first_indent: float = 0.0


@dataclass
class PlacedItem:
    id: str
    bbox: BBox
    lines: list[str]
    font_size: float
    line_height: float
    tracking: float
    penalty: float


@dataclass
class ColumnPlan:
    column: BBox
    placed: list[PlacedItem] = field(default_factory=list)
    overflow: list[FlowItem] = field(default_factory=list)
    relaxation: Relaxation = Relaxation()
    used_height: float = 0.0
    issues: list[Issue] = field(default_factory=list)

    @property
    def fits(self) -> bool:
        return not self.overflow

    @property
    def fill_ratio(self) -> float:
        return self.used_height / self.column.height if self.column.height else 0.0


# --------------------------------------------------------------------------- #
# Đo chiều cao một khối dưới một mức nới lỏng
# --------------------------------------------------------------------------- #


def measure_item(
    item: FlowItem,
    width: float,
    r: Relaxation,
    measurer: TextMeasurer,
    policy: FitPolicy = DEFAULT_POLICY,
) -> tuple[list[str], float, float, float]:
    """Trả về (lines, font_size, line_height, height)."""
    size = max(policy.min_font_size, item.font_size * r.font_scale)
    base_lh = item.base_line_height or measurer.line_height(item.font_key, size)
    # tỉ lệ leading gốc được giữ khi font co lại
    lh = base_lh * (size / item.font_size if item.font_size else 1.0)
    lh = lh * r.leading_scale * policy.vietnamese_line_gain

    if item.fixed_height is not None:
        return ([], size, lh, item.fixed_height)

    lines = wrap_text(
        item.text, width, measurer,
        font_key=item.font_key, size=size, tracking=r.tracking, first_indent=item.first_indent,
    )
    return (lines, size, lh, len(lines) * lh)


# --------------------------------------------------------------------------- #
# Flow một cột
# --------------------------------------------------------------------------- #


def flow_column(
    items: Sequence[FlowItem],
    column: BBox,
    measurer: TextMeasurer,
    *,
    policy: FitPolicy = DEFAULT_POLICY,
    ladder: Sequence[Relaxation] = LADDER,
) -> ColumnPlan:
    """Đặt các khối vào một cột, nới lỏng dần khi cần.

    Bất biến: KHÔNG BAO GIỜ cắt bớt nội dung. Thứ không nhét được đi vào
    `overflow` để caller đẩy sang cột/trang kế tiếp (nguyên tắc P6).

    Nới lỏng áp dụng cho CẢ CỘT, không cho từng khối (ADR-5).
    """
    if not items:
        return ColumnPlan(column=column)

    width = column.width

    # Ladder sắp theo penalty tăng dần nên phần tử cuối là mức nén mạnh nhất.
    # Thử nó TRƯỚC: nếu ngay cả nó cũng không đủ thì không cần dò 300+ tổ hợp
    # còn lại — kết quả chắc chắn là phải đẩy tràn.
    strongest = _try_layout(items, column, width, ladder[-1], measurer, policy)
    if not strongest.fits:
        strongest.issues.append(
            Issue(
                code=IssueCode.SHRINK_LIMIT_REACHED,
                severity=Severity.WARNING,
                message=f"{len(strongest.overflow)} khối phải đẩy sang cột/trang kế tiếp",
                detail={"overflow_items": len(strongest.overflow)},
            )
        )
        return strongest

    # Có thể nhét vừa: tìm mức nới lỏng NHẸ NHẤT còn vừa.
    for r in ladder:
        plan = _try_layout(items, column, width, r, measurer, policy)
        if plan.fits:
            return plan
    return strongest  # không tới được, giữ cho type-checker vui lòng


def _try_layout(
    items: Sequence[FlowItem],
    column: BBox,
    width: float,
    r: Relaxation,
    measurer: TextMeasurer,
    policy: FitPolicy,
) -> ColumnPlan:
    plan = ColumnPlan(column=column, relaxation=r)
    y = column.y0

    for idx, item in enumerate(items):
        lines, size, lh, h = measure_item(item, width, r, measurer, policy)
        space = item.space_before * r.space_scale if plan.placed else 0.0
        top = y + space

        if top + h > column.y1 + policy.max_overflow_pt:
            plan.overflow.extend(items[idx:])
            break

        # Orphan control: heading không được là khối cuối cùng của cột.
        if item.keep_with_next and idx + 1 < len(items):
            nxt = items[idx + 1]
            _, _, nlh, nh = measure_item(nxt, width, r, measurer, policy)
            need = min(nh, 2 * nlh)  # ít nhất 2 dòng của khối sau phải theo cùng
            if top + h + nxt.space_before * r.space_scale + need > column.y1:
                plan.overflow.extend(items[idx:])
                break

        plan.placed.append(
            PlacedItem(
                id=item.id,
                bbox=BBox(x0=column.x0, y0=top, x1=column.x0 + width, y1=top + h),
                lines=lines,
                font_size=size,
                line_height=lh,
                tracking=r.tracking,
                penalty=r.penalty(is_heading=item.is_heading, policy=policy),
            )
        )
        y = top + h

    plan.used_height = y - column.y0
    return plan


# --------------------------------------------------------------------------- #
# Flow nhiều cột / nhiều trang
# --------------------------------------------------------------------------- #


@dataclass
class FlowResult:
    columns: list[ColumnPlan] = field(default_factory=list)
    unplaced: list[FlowItem] = field(default_factory=list)
    """Còn sót lại sau khi dùng hết cột -> caller phải chèn trang mới."""

    @property
    def total_penalty(self) -> float:
        return sum(p.penalty for c in self.columns for p in c.placed)

    @property
    def max_relaxation(self) -> Relaxation:
        """Mức nới lỏng nặng nhất đã dùng — vào rendering_score (docs/08)."""
        if not self.columns:
            return Relaxation()
        return min(self.columns, key=lambda c: c.relaxation.font_scale).relaxation


def flow_columns(
    items: Sequence[FlowItem],
    columns: Sequence[BBox],
    measurer: TextMeasurer,
    *,
    policy: FitPolicy = DEFAULT_POLICY,
    ladder: Sequence[Relaxation] = LADDER,
) -> FlowResult:
    """Chảy nội dung qua nhiều cột theo thứ tự đọc.

    Mỗi cột được nới lỏng ĐỘC LẬP: một cột chật không nên ép cột thoáng phải co
    theo. Nhưng trong một cột thì mọi khối dùng chung một mức nới lỏng.
    """
    result = FlowResult()
    remaining = list(items)
    for col in columns:
        if not remaining:
            result.columns.append(ColumnPlan(column=col))
            continue
        plan = flow_column(remaining, col, measurer, policy=policy, ladder=ladder)
        result.columns.append(plan)
        remaining = plan.overflow
    result.unplaced = remaining
    return result


# --------------------------------------------------------------------------- #
# Ước lượng nhanh: chọn chiến lược render (docs/07 §2)
# --------------------------------------------------------------------------- #


def growth_estimate(
    items: Sequence[FlowItem],
    columns: Sequence[BBox],
    measurer: TextMeasurer,
    policy: FitPolicy = DEFAULT_POLICY,
) -> float:
    """Tỉ lệ (chiều cao cần) / (chiều cao có) ở font size gốc.

    Rẻ hơn nhiều so với chạy flow đầy đủ, và đủ để quyết định
    Strategy B / B+ / C trước khi làm việc nặng.
    """
    if not columns:
        return math.inf
    width = columns[0].width
    need = 0.0
    for it in items:
        _, _, _, h = measure_item(it, width, Relaxation(), measurer, policy)
        need += h + it.space_before
    have = sum(c.height for c in columns)
    return need / have if have else math.inf


def choose_strategy(growth: float, free_space_ratio: float, graphic_richness: float) -> str:
    """Chọn chiến lược render theo TRANG, không theo tài liệu (docs/07 §2)."""
    if growth <= 1.02:
        return "B_INPLACE"
    if growth <= 1.25 and free_space_ratio > 0.10:
        return "B_PLUS"
    if graphic_richness > 0.35:
        return "B_PLUS_SPILL"
    return "C_REFLOW"
