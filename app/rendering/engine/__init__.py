"""Layout engine — hàm THUẦN: IR vào, LayoutPlan ra.

KHÔNG chạm PDF, không cần font thật để test. Đây là quyết định đáng giá nhất
của module rendering: bug layout được debug bằng JSON, không phải bằng cách
mở PDF và nheo mắt nhìn. Xem docs/07-rendering.md §8.
"""

from __future__ import annotations

from app.domain.ir.enums import NON_TRANSLATABLE_TYPES, ElementType
from app.domain.ir.models import DocumentIR, Issue
from app.domain.ports import LayoutEngine, LayoutPlan, RenderConfig
from app.rendering.fitting import (
    DEFAULT_POLICY,
    ApproxMeasurer,
    FlowItem,
    FitPolicy,
    flow_columns,
    growth_estimate,
)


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
        from app.domain.ir.enums import IssueCode, Severity
        from app.domain.ir.geometry import BBox

        issues: list[Issue] = []
        plan_pages: list[dict] = []
        all_ids: list[str] = []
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
                if elem.type in NON_TRANSLATABLE_TYPES:
                    continue
                if not getattr(elem, 'content', None):
                    continue
                item = self._element_to_flow_item(elem)
                if item is not None:
                    flow_items.append(item)
                    all_ids.append(elem.id)

            if not flow_items:
                plan_pages.append({"columns": [], "items": []})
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
            strategy_per_page=strategy_per_page,
            extra_pages=extra_pages,
            issues=issues,
        )

    def _page_columns(self, page) -> list:
        """Get column BBoxes for a page from bands data."""
        from app.domain.ir.geometry import BBox

        margin = 72
        pw = page.size.width
        ph = page.size.height

        if page.bands:
            columns = []
            for band in page.bands:
                for col in band.columns:
                    # col.bbox từ builder có y1=0; dùng band bbox để lấy chiều cao
                    bb = col.bbox
                    cy = band.bbox.y1 if band.bbox.y1 > 0 else ph - margin
                    columns.append(BBox(
                        x0=bb.x0,
                        y0=band.bbox.y0 if band.bbox.y0 > 0 else margin,
                        x1=bb.x1 if bb.x1 > 0 else pw - margin,
                        y1=cy,
                    ))
            if columns:
                return columns

        # Fallback: single column A4
        return [BBox(
            x0=margin,
            y0=margin,
            x1=pw - margin,
            y1=ph - margin,
        )]

    def _element_to_flow_item(self, elem) -> FlowItem | None:
        """Convert an IR element to a FlowItem for layout calculation."""
        if not getattr(elem, 'content', None):
            return None

        text = elem.text
        if not text.strip():
            return None

        font_size = 10.0
        if elem.style and elem.style.size:
            font_size = elem.style.size

        is_heading = elem.type is ElementType.HEADING

        space_before = 0.0
        if elem.layout_hints:
            # space_ABOVE mới là khoảng cách đứng trước element này.
            # Dùng space_below là lấy khoảng trống nằm SAU nó — lệch một nhịp.
            space_before = elem.layout_hints.space_above or 0.0

        return FlowItem(
            id=elem.id,
            text=text,
            font_key="serif",
            font_size=font_size,
            is_heading=is_heading,
            keep_with_next=is_heading,
            space_before=space_before if space_before > 0 else 6.0,
        )

    def _choose_strategy(self, growth: float) -> str:
        if growth <= 1.02:
            return "B_INPLACE"
        return "B_PLUS"
