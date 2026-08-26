"""Tầng 1 — kiểm tra trên LayoutPlan, TRƯỚC khi vẽ. docs/08-validation.md §2.

Đây là tầng rẻ nhất và bắt được nhiều lỗi nhất: `LayoutPlan` đã có đủ toạ độ và
cỡ chữ cuối cùng, nên mọi lỗi bố cục đều đã hiện diện dưới dạng SỐ. Bắt ở đây
nghĩa là còn kịp nới lỏng hoặc đẩy tràn; bắt sau khi render thì chỉ còn nước
render lại từ đầu.

Ba check đầu (completeness, chồng lấn, trong lề) bắt ~90% lỗi rendering thực tế.

Module này là HÀM THUẦN: không mở PDF, không cần font thật. Kiểm tra glyph
coverage cần bảng font nên được TIÊM VÀO (`glyph_check`) — `app.rendering` là
module cùng tầng, `app.validation` không được import.
"""

from __future__ import annotations

from typing import Callable, Iterable

from app.domain.ir.enums import ElementType, IssueCode, Severity
from app.domain.ir.geometry import BBox
from app.domain.ir.models import DocumentIR, Issue
from app.domain.ports import LayoutPlan, RenderConfig

#: Dung sai lề, point. docs/08 §2.
MARGIN_TOLERANCE = 2.0

#: Hai khối được coi là chồng nhau khi IoU vượt ngưỡng này. Không dùng 0 tuyệt
#: đối: bbox của dòng chữ thường thò ra vài phần trăm point vì phần dưới của
#: chữ có đuôi (g, y, p), và đó không phải lỗi bố cục.
OVERLAP_IOU_TOLERANCE = 0.01

#: Text nằm trên nền hình/bảng quá tỉ lệ này thì coi là đè lên. Dùng
#: contains_ratio chứ không phải IoU: một dòng caption nhỏ nằm gọn giữa một
#: figure lớn có IoU rất thấp nhưng bị che hoàn toàn.
OVERLAY_RATIO_TOLERANCE = 0.15

#: Số va chạm vượt quá ngần này lần số khối trên trang thì gộp thành một lỗi
#: "bố cục trang hỏng" duy nhất. Xem PreRenderValidator._collapse_systemic.
SYSTEMIC_COLLISION_RATIO = 0.5

_OPAQUE_TYPES = frozenset({ElementType.FIGURE, ElementType.TABLE, ElementType.EQUATION})

#: Caption ĐƯỢC PHÉP nằm đè lên hình mà nó mô tả — nhiều tạp chí đặt caption
#: trong khung ảnh. Chỉ miễn trừ đúng cặp caption↔anchor, không miễn trừ chung.
_CAPTION_TYPES = frozenset({ElementType.CAPTION})

#: Chữ ký của một hàm kiểm glyph: (style, text) -> các Issue. `resolve_font`
#: trong app/rendering/fonts.py bọc lại vừa khít.
GlyphCheck = Callable[[object, str], Iterable[Issue]]


class PreRenderValidator:
    """Khớp Protocol `Validator` với `stage = "pre_render"`."""

    name = "pre_render"
    stage = "pre_render"

    def __init__(self, glyph_check: GlyphCheck | None = None):
        #: None nghĩa là KHÔNG đo glyph coverage ở lần chạy này — scorer sẽ ghi
        #: vào `not_measured` thay vì mặc định coi là đạt.
        self.glyph_check = glyph_check

    @property
    def measures_glyphs(self) -> bool:
        return self.glyph_check is not None

    def validate(
        self,
        src: DocumentIR,
        tgt: DocumentIR,
        plan: LayoutPlan,
        cfg: RenderConfig | None = None,
    ) -> list[Issue]:
        cfg = cfg or RenderConfig()
        issues: list[Issue] = []
        issues += self._check_completeness(tgt, plan)
        issues += self._check_min_font_size(plan, cfg)
        issues += self._check_within_margins(tgt, plan)
        issues += self._check_overlap(tgt, plan)
        issues += self._check_overlay_on_graphics(tgt, plan)
        issues += self._check_reading_order(tgt, plan)
        issues += self._check_glyphs(tgt)
        return issues

    # -- 1. completeness ---------------------------------------------------- #
    def _check_completeness(self, ir: DocumentIR, plan: LayoutPlan) -> list[Issue]:
        """Mọi element của IR phải hoặc được đặt, hoặc được khai báo bỏ qua.

        Đây là check quan trọng nhất của cả tầng: nó là thứ duy nhất phát hiện
        "nội dung biến mất lặng lẽ" — lỗi mà người dùng chỉ nhận ra khi đã đọc
        nửa tài liệu và thấy thiếu một đoạn.
        """
        placed = set(plan.item_ids)
        skipped = set(plan.skipped_ids)
        expected = set(ir.elements)

        issues: list[Issue] = []
        for eid in sorted(expected - placed - skipped):
            el = ir.elements[eid]
            issues.append(
                Issue(
                    code=IssueCode.ELEMENT_MISSING_IN_OUTPUT,
                    severity=Severity.ERROR,
                    element_id=eid,
                    page=el.page,
                    bbox=el.bbox,
                    message=(
                        f"element {eid} ({el.type.value}) không được đặt "
                        "và cũng không được khai báo bỏ qua"
                    ),
                )
            )

        # Đặt hai lần cũng là lỗi: nội dung sẽ hiện ở hai chỗ.
        seen: set[str] = set()
        for eid in plan.item_ids:
            if eid in seen:
                issues.append(
                    Issue(
                        code=IssueCode.TEXT_COLLISION,
                        severity=Severity.ERROR,
                        element_id=eid,
                        message=f"element {eid} được đặt nhiều hơn một lần",
                    )
                )
            seen.add(eid)
        return issues

    # -- 2. cỡ chữ tối thiểu ------------------------------------------------ #
    def _check_min_font_size(self, plan: LayoutPlan, cfg: RenderConfig) -> list[Issue]:
        issues: list[Issue] = []
        for page_no, item in _iter_placed(plan):
            size = item.get("font_size")
            if size is None or size >= cfg.min_font_size:
                continue
            issues.append(
                Issue(
                    code=IssueCode.SHRINK_LIMIT_REACHED,
                    severity=Severity.WARNING,
                    element_id=item.get("id"),
                    page=page_no,
                    message=(
                        f"cỡ chữ {size:.2f}pt dưới ngưỡng {cfg.min_font_size}pt — "
                        "nên đẩy tràn thay vì co thêm"
                    ),
                    detail={"font_size": round(float(size), 3), "min": cfg.min_font_size},
                )
            )
        return issues

    # -- 3. trong lề -------------------------------------------------------- #
    def _check_within_margins(self, ir: DocumentIR, plan: LayoutPlan) -> list[Issue]:
        issues: list[Issue] = []
        by_number = {p.number: p for p in ir.pages}
        for page_no, item in _iter_placed(plan):
            page = by_number.get(page_no)
            if page is None or page.margins is None:
                continue
            m = page.margins
            frame = BBox(
                x0=m.left - MARGIN_TOLERANCE,
                y0=m.top - MARGIN_TOLERANCE,
                x1=page.size.width - m.right + MARGIN_TOLERANCE,
                y1=page.size.height - m.bottom + MARGIN_TOLERANCE,
            )
            box = _bbox(item)
            if box is None:
                continue
            inside = frame.contains_ratio(box)
            if inside >= 0.999:
                continue
            issues.append(
                Issue(
                    code=IssueCode.TEXT_OVERFLOW,
                    severity=Severity.ERROR,
                    element_id=item.get("id"),
                    page=page_no,
                    bbox=box,
                    message=f"khối vượt ra ngoài lề trang {page_no}",
                    detail={"inside_ratio": round(inside, 3)},
                )
            )
        return issues

    # -- 4. không chồng lấn ------------------------------------------------- #
    def _check_overlap(self, ir: DocumentIR, plan: LayoutPlan) -> list[Issue]:
        """So từng cặp khối trên cùng trang, nhưng KHÔNG so hết mọi cặp.

        Sắp theo y0 rồi quét: hai khối đã cách nhau theo trục dọc thì không thể
        chồng nhau, nên khi gặp khối có `y0` vượt quá `y1` của khối đang xét là
        dừng — mọi khối sau nó còn xa hơn nữa. Trên trang thật, nơi các khối xếp
        chồng theo chiều dọc, phép quét này gần như tuyến tính thay vì bình
        phương. (Cùng ý tưởng với `SpatialClusterIndex` của docling, bản rẻ tiền
        không cần thêm phụ thuộc R-tree.)
        """
        issues: list[Issue] = []
        for page_no, items in _iter_pages(plan):
            boxed = [(it, b) for it, b in ((it, _bbox(it)) for it in items) if b is not None]
            boxed.sort(key=lambda pair: pair[1].y0)

            page_issues: list[Issue] = []
            for i, (a, box_a) in enumerate(boxed):
                for b, box_b in boxed[i + 1 :]:
                    if box_b.y0 >= box_a.y1:
                        break
                    iou = box_a.iou(box_b)
                    if iou <= OVERLAP_IOU_TOLERANCE:
                        continue
                    if self._caption_pair(ir, a.get("id"), b.get("id")):
                        continue
                    page_issues.append(
                        Issue(
                            code=IssueCode.TEXT_COLLISION,
                            severity=Severity.ERROR,
                            element_id=a.get("id"),
                            page=page_no,
                            # GIAO, không phải hợp. Hợp của hai khối ở hai đầu
                            # trang là một hình chữ nhật cao gần bằng cả trang —
                            # nó không chỉ vào đâu cả. Vùng giao mới đúng là chỗ
                            # chữ đè lên chữ, và đó là thứ cần khoanh lại khi vẽ
                            # issue lên trang (app/validation/visualize.py).
                            bbox=box_a.intersection(box_b) or box_a,
                            message=f"{a.get('id')} chồng lên {b.get('id')} (IoU={iou:.3f})",
                            detail={"other": str(b.get("id")), "iou": round(iou, 4)},
                        )
                    )
            issues += self._collapse_systemic(page_issues, page_no, len(boxed))
        return issues

    @staticmethod
    def _collapse_systemic(page_issues: list[Issue], page_no: int, n_items: int) -> list[Issue]:
        """Quá nhiều va chạm trên một trang là MỘT lỗi, không phải N lỗi.

        Khi bố cục của cả trang hỏng — sai hình học cột, thiếu ngân sách giãn nở
        — mọi khối đều chồng lên nhau. Liệt kê ra hai trăm dòng TEXT_COLLISION
        thì chôn mất tín hiệu và làm report không đọc nổi, trong khi nguyên nhân
        chỉ có một. Gộp lại và nói đúng điều đang xảy ra.

        Ngưỡng lấy từ `check_bbox_overlap` của Dolphin, nơi tỉ lệ khối chồng nhau
        vượt ngưỡng được dùng để kết luận cả trang thuộc loại khác.
        """
        if n_items < 4 or len(page_issues) <= SYSTEMIC_COLLISION_RATIO * n_items:
            return page_issues
        involved = {i.element_id for i in page_issues if i.element_id}
        return [
            Issue(
                code=IssueCode.TEXT_COLLISION,
                severity=Severity.ERROR,
                page=page_no,
                message=(
                    f"bố cục trang {page_no} hỏng ở mức hệ thống: {len(page_issues)} va chạm "
                    f"trên {n_items} khối — xem lại hình học cột, đừng sửa từng khối"
                ),
                detail={
                    "n_collisions": len(page_issues),
                    "n_items": n_items,
                    "elements": ", ".join(sorted(involved)[:5]),
                },
            )
        ]

    @staticmethod
    def _caption_pair(ir: DocumentIR, a_id, b_id) -> bool:
        """True khi một trong hai là caption của cái còn lại."""
        for x, y in ((a_id, b_id), (b_id, a_id)):
            el = ir.elements.get(x) if x else None
            if el is None:
                continue
            if el.type in _CAPTION_TYPES and getattr(el, "anchor_id", None) == y:
                return True
        return False

    # -- 5. text không đè hình/bảng ----------------------------------------- #
    def _check_overlay_on_graphics(self, ir: DocumentIR, plan: LayoutPlan) -> list[Issue]:
        issues: list[Issue] = []
        graphics_by_page: dict[int, list] = {}
        for el in ir.elements.values():
            if el.type in _OPAQUE_TYPES:
                graphics_by_page.setdefault(el.page, []).append(el)

        for page_no, item in _iter_placed(plan):
            eid = item.get("id")
            el = ir.elements.get(eid) if eid else None
            if el is None or el.type in _OPAQUE_TYPES:
                continue
            box = _bbox(item)
            if box is None:
                continue
            for g in graphics_by_page.get(page_no, ()):
                ratio = g.bbox.contains_ratio(box)
                if ratio <= OVERLAY_RATIO_TOLERANCE:
                    continue
                if self._caption_pair(ir, eid, g.id):
                    continue
                issues.append(
                    Issue(
                        code=IssueCode.TEXT_COLLISION,
                        severity=Severity.ERROR,
                        element_id=eid,
                        page=page_no,
                        bbox=box,
                        message=f"text {eid} đè lên {g.type.value} {g.id} ({ratio:.0%})",
                        detail={"graphic_id": g.id, "covered": round(ratio, 3)},
                    )
                )
        return issues

    # -- 6. thứ tự đọc bảo toàn --------------------------------------------- #
    def _check_reading_order(self, ir: DocumentIR, plan: LayoutPlan) -> list[Issue]:
        """Thứ tự các khối ĐÃ ĐẶT phải là dãy tăng theo reading_order.

        Đảo thứ tự ở đây là lỗi logic trong flow engine, không phải lỗi dữ liệu:
        engine chảy nội dung theo đúng danh sách đã sắp xếp, nên một nghịch thế
        nghĩa là có khối bị chuyển cột hoặc chuyển trang sai.
        """
        issues: list[Issue] = []
        for page_no, items in _iter_pages(plan):
            orders: list[tuple[str, int]] = []
            for it in items:
                eid = it.get("id")
                el = ir.elements.get(eid) if eid else None
                if el is not None:
                    orders.append((el.id, el.reading_order))
            for (prev_id, prev), (cur_id, cur) in zip(orders, orders[1:]):
                if cur >= prev:
                    continue
                issues.append(
                    Issue(
                        code=IssueCode.READING_ORDER_LOW_CONFIDENCE,
                        severity=Severity.WARNING,
                        element_id=cur_id,
                        page=page_no,
                        message=(
                            f"{cur_id} (#{cur}) được đặt sau {prev_id} (#{prev}) — "
                            "thứ tự đọc bị đảo"
                        ),
                        detail={"after": prev_id, "prev_order": prev, "order": cur},
                    )
                )
        return issues

    # -- 7. glyph coverage -------------------------------------------------- #
    def _check_glyphs(self, ir: DocumentIR) -> list[Issue]:
        if self.glyph_check is None:
            return []
        issues: list[Issue] = []
        for el in ir.in_reading_order():
            text = getattr(el, "text", "")
            if not text.strip():
                continue
            for issue in self.glyph_check(getattr(el, "style", None), text):
                if issue.code is not IssueCode.FONT_GLYPH_MISSING:
                    continue
                issues.append(
                    issue.model_copy(
                        update={"element_id": el.id, "page": el.page, "bbox": el.bbox}
                    )
                )
        return issues


# --------------------------------------------------------------------------- #
# Đi qua LayoutPlan
# --------------------------------------------------------------------------- #


def _iter_pages(plan: LayoutPlan):
    """(số trang, các khối đã đặt) — gộp mọi cột của trang theo thứ tự cột."""
    for page in plan.pages:
        page_no = page.get("page")
        if page_no is None:
            continue
        items = [it for col in page.get("columns", []) for it in col.get("placed", [])]
        yield int(page_no), items


def _iter_placed(plan: LayoutPlan):
    for page_no, items in _iter_pages(plan):
        for it in items:
            yield page_no, it


def _bbox(item: dict) -> BBox | None:
    raw = item.get("bbox")
    if not isinstance(raw, dict):
        return None
    try:
        return BBox(x0=raw["x0"], y0=raw["y0"], x1=raw["x1"], y1=raw["y1"])
    except (KeyError, ValueError):
        return None
