"""Layout engine — hàm THUẦN: IR vào, LayoutPlan ra.

KHÔNG chạm PDF, không cần font thật để test. Đây là quyết định đáng giá nhất
của module rendering: bug layout được debug bằng JSON, không phải bằng cách
mở PDF và nheo mắt nhìn. Xem docs/07-rendering.md §8.
"""

from __future__ import annotations

from app.domain.ir.enums import ElementType, IssueCode, Severity
from app.domain.ir.geometry import BBox
from app.domain.ir.models import DocumentIR, Issue
from app.domain.ports import LayoutEngine, LayoutPlan, RenderConfig
from app.rendering.fitting import (
    DEFAULT_POLICY,
    ApproxMeasurer,
    FitPolicy,
    FlowItem,
    flow_columns,
    growth_estimate,
)

#: Header/footer/số trang: renderer vẽ lại tại vị trí gốc, không tham gia flow.
_MARGINALIA_TYPES = frozenset({
    ElementType.HEADER,
    ElementType.FOOTER,
    ElementType.PAGE_NUMBER,
})


class ColumnFlowLayoutEngine:
    """LayoutEngine implementation: column-flow fitting.

    Biến TranslatedIR (content đã dịch) thành LayoutPlan với toạ độ, cỡ chữ,
    line breaks cho từng element trên từng trang.
    """

    name = "column_flow"

    def __init__(self, measurer=None, policy: FitPolicy = DEFAULT_POLICY):
        self._measurer = measurer or ApproxMeasurer()
        self._policy = policy

    def plan(self, ir: DocumentIR, cfg: RenderConfig | None = None) -> LayoutPlan:
        """Tính toán layout cho toàn bộ tài liệu."""
        issues: list[Issue] = []
        plan_pages: list[dict] = []
        all_ids: list[str] = []
        skipped_ids: list[str] = []
        strategy_per_page: dict[int, str] = {}
        extra_pages: list[int] = []

        elements = sorted(ir.elements.values(), key=lambda e: e.reading_order)

        for page in ir.pages:
            # Get columns for this page
            columns = self._page_columns(page)
            page_elements = [e for e in elements if e.page == page.number]

            # Convert elements to FlowItems
            flow_items: list[FlowItem] = []
            for elem in page_elements:
                item = self._element_to_flow_item(elem)
                if item is None:
                    # Bỏ qua CÓ CHỦ ĐÍCH — phải khai báo, nếu không
                    # completeness check của tầng validation sẽ coi là mất nội
                    # dung. Xem LayoutPlan.skipped_ids.
                    skipped_ids.append(elem.id)
                    continue
                flow_items.append(item)
                all_ids.append(elem.id)

            if not flow_items:
                # "page" phải luôn có mặt: validator định vị lỗi theo số trang,
                # và một dict không mang số trang thì lỗi trên nó vô danh.
                plan_pages.append({"page": page.number, "columns": []})
                continue

            # Estimate growth
            growth = growth_estimate(flow_items, columns, self._measurer, self._policy)
            strategy_per_page[page.number] = self._choose_strategy(growth)

            # Flow items through columns
            result = flow_columns(flow_items, columns, self._measurer,
                                  policy=self._policy)

            # Build page plan
            page_plan = {
                "page": page.number,
                "columns": [
                    {
                        "bbox": {
                            "x0": col.column.x0, "y0": col.column.y0,
                            "x1": col.column.x1, "y1": col.column.y1,
                        },
                        "placed": [
                            {
                                "id": item.id,
                                "bbox": {
                                    "x0": item.bbox.x0, "y0": item.bbox.y0,
                                    "x1": item.bbox.x1, "y1": item.bbox.y1,
                                },
                                "lines": item.lines,
                                "font_size": item.font_size,
                                "line_height": item.line_height,
                                "tracking": item.tracking,
                            }
                            for item in col.placed
                        ],
                        "relaxation": {
                            "font_scale": col.relaxation.font_scale,
                            "leading_scale": col.relaxation.leading_scale,
                            "tracking": col.relaxation.tracking,
                            "space_scale": col.relaxation.space_scale,
                        },
                        "fill_ratio": col.fill_ratio,
                    }
                    for col in result.columns
                ],
            }
            plan_pages.append(page_plan)

            # Handle overflow
            if result.unplaced:
                extra_pages.append(page.number)
                for u in result.unplaced:
                    issues.append(Issue(
                        code=IssueCode.CONTENT_PUSHED_TO_NEW_PAGE,
                        severity=Severity.INFO,
                        element_id=u.id,
                        message=f"Overflow on page {page.number}",
                    ))

        return LayoutPlan(
            pages=plan_pages,
            item_ids=all_ids,
            skipped_ids=skipped_ids,
            strategy_per_page=strategy_per_page,
            extra_pages=extra_pages,
            issues=issues,
        )

    def _page_columns(self, page) -> list:
        """Hình học cột để chảy nội dung — LẤY Ở MỨC TRANG, không phải mức band.

        Cột của band chỉ rộng bằng đúng khối gốc: trên trang một cột, cut_bands
        sinh ra một band cho mỗi đoạn, nên lấy cột từ band nghĩa là mỗi đoạn có
        một "cột" riêng cao 12pt. Text không reflow được đi đâu cả và tràn ngay
        sang đoạn kế tiếp — đúng thứ ADR-5 tồn tại để tránh.

        page.columns do builder tính, kéo dài hết vùng text của trang.
        """
        if page.columns:
            return [c.bbox for c in sorted(page.columns, key=lambda c: c.bbox.x0)]

        m = page.margins
        pw, ph = page.size.width, page.size.height
        if m is not None:
            return [BBox(x0=m.left, y0=m.top, x1=pw - m.right, y1=ph - m.bottom)]
        margin = 72.0
        return [BBox(x0=margin, y0=margin, x1=pw - margin, y1=ph - margin)]

    #: Element không mang text nhưng VẪN CHIẾM CHỖ trên trang. Bỏ chúng khỏi
    #: flow là để text được xếp đè lên hình và công thức — lỗi hiển thị rõ ràng
    #: nhất mà người dùng thấy ngay.
    _OPAQUE_TYPES = frozenset({
        ElementType.FIGURE,
        ElementType.TABLE,
        ElementType.EQUATION,
    })

    def _element_to_flow_item(self, elem) -> FlowItem | None:
        """Chuyển một element của IR thành FlowItem.

        Ba nhóm:
          - hình/bảng/công thức  -> khối đặc, chiều cao cố định bằng bbox gốc,
                                    không ngắt dòng, không co chữ
          - marginalia           -> bỏ qua: header/footer/số trang được renderer
                                    vẽ lại tại vị trí cũ, không tham gia flow
          - còn lại              -> khối text bình thường
        """
        if elem.type in self._OPAQUE_TYPES:
            height = elem.bbox.height
            if height <= 0:
                return None
            return FlowItem(
                id=elem.id,
                text="",
                fixed_height=height,
                unbreakable=True,
                space_before=self._space_before(elem, default=8.0),
            )

        if elem.type in _MARGINALIA_TYPES:
            return None

        if not getattr(elem, "content", None):
            return None
        text = elem.text
        if not text.strip():
            return None

        font_size = 10.0
        if elem.style and elem.style.size:
            font_size = elem.style.size

        is_heading = elem.type is ElementType.HEADING
        return FlowItem(
            id=elem.id,
            text=text,
            font_key="serif",
            font_size=font_size,
            is_heading=is_heading,
            keep_with_next=is_heading,
            space_before=self._space_before(elem, default=6.0),
        )

    @staticmethod
    def _space_before(elem, *, default: float) -> float:
        """Khoảng cách đứng TRƯỚC element.

        Dùng space_above chứ không phải space_below: space_below là khoảng trống
        nằm SAU khối, lấy nhầm sẽ làm mỗi đoạn thừa hưởng khoảng cách của đoạn
        liền trước và cả cột lệch đi một nhịp.
        """
        if elem.layout_hints and elem.layout_hints.space_above:
            return elem.layout_hints.space_above
        return default

    def _choose_strategy(self, growth: float) -> str:
        if growth <= 1.02:
            return "B_INPLACE"
        return "B_PLUS"
