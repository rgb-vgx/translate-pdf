"""Vẽ issue đè lên ảnh trang — biến report thành thứ nhìn được.

`out.quality.json` nói "trang 5: 15 va chạm". Đó là thông tin, nhưng chưa dùng
được: người đọc vẫn phải tự hình dung 15 va chạm ấy nằm ở đâu, rồi mở PDF ra dò
bằng mắt — đúng cái việc mà cả tầng validation sinh ra để khỏi phải làm.

Module này khép vòng đó lại: render trang thành PNG rồi vẽ khung của từng khối
đã đặt và từng issue lên trên. Một cái nhìn là thấy hai khối nào chồng nhau.

(Ý tưởng lấy từ `PageImage.debug_tablefinder` / `outline_words` của pdfplumber —
nơi trình dò bảng được debug bằng cách VẼ thứ nó tìm được lên trang, thay vì đọc
toạ độ. Cùng bài toán, cùng lời giải.)

Đây là công cụ debug, không nằm trên đường chạy chính: chỉ gọi khi người dùng
yêu cầu, và không bao giờ được làm hỏng một lần chạy đã ghi xong PDF.
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from app.domain.ir.enums import IssueCode, Severity
from app.domain.ir.geometry import BBox
from app.domain.ir.models import Issue
from app.domain.ports import LayoutPlan
from app.validation.pre_render import _iter_pages

#: RGB 0–1. Khối đã đặt vẽ mảnh và nhạt; issue vẽ đậm và dày — mắt phải bắt được
#: lỗi trước, còn khung khối chỉ là bối cảnh.
_PLACED = (0.55, 0.65, 0.80)
_BY_SEVERITY = {
    Severity.ERROR: (0.90, 0.15, 0.15),
    Severity.WARNING: (0.95, 0.60, 0.10),
    Severity.INFO: (0.45, 0.45, 0.45),
}


def render_issue_overlay(
    pdf_path: str | Path,
    issues: Sequence[Issue],
    *,
    plan: LayoutPlan | None = None,
    out_dir: str | Path,
    pages: Sequence[int] | None = None,
    dpi: int = 110,
    max_pages: int = 8,
) -> list[Path]:
    """Ghi PNG cho các trang có issue. Trả về danh sách file đã ghi.

    Mặc định chỉ vẽ trang CÓ LỖI và giới hạn `max_pages`: mục đích là xem chỗ
    hỏng, không phải xuất lại cả tài liệu thành ảnh.
    """
    import pymupdf

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    by_page: dict[int, list[Issue]] = {}
    for issue in issues:
        if issue.page is not None and issue.bbox is not None:
            by_page.setdefault(issue.page, []).append(issue)

    if pages is None:
        # Trang nhiều lỗi nhất trước — đó là trang đáng mở ra xem đầu tiên.
        pages = [p for p, _ in sorted(by_page.items(), key=lambda kv: -len(kv[1]))][:max_pages]

    placed_by_page = dict(_iter_pages(plan)) if plan is not None else {}
    written: list[Path] = []
    scale = dpi / 72.0

    doc = pymupdf.open(pdf_path)
    try:
        for page_no in sorted(pages):
            if page_no >= doc.page_count:
                continue
            page = doc[page_no]
            shape = page.new_shape()

            for item in placed_by_page.get(page_no, []):
                box = _item_bbox(item)
                if box is not None:
                    shape.draw_rect(pymupdf.Rect(*box.as_tuple()))
            shape.finish(color=_PLACED, width=0.4, dashes="[2 2] 0")

            for issue in by_page.get(page_no, []):
                s = page.new_shape()
                s.draw_rect(pymupdf.Rect(*issue.bbox.as_tuple()))
                s.finish(color=_BY_SEVERITY.get(issue.severity, _BY_SEVERITY[Severity.INFO]),
                         width=1.4)
                s.commit()
                page.insert_text(
                    (issue.bbox.x0, max(6.0, issue.bbox.y0 - 2.0)),
                    _label(issue),
                    fontsize=5.5,
                    color=_BY_SEVERITY.get(issue.severity, _BY_SEVERITY[Severity.INFO]),
                )
            shape.commit()

            out = out_dir / f"page-{page_no:03d}.png"
            page.get_pixmap(matrix=pymupdf.Matrix(scale, scale)).save(out)
            written.append(out)
    finally:
        doc.close()
    return written


def _label(issue: Issue) -> str:
    """Nhãn ngắn. Mã lỗi đủ để tra ngược sang quality.json, tên dài che mất trang."""
    short = {
        IssueCode.TEXT_COLLISION: "collision",
        IssueCode.TEXT_OVERFLOW: "overflow",
        IssueCode.ELEMENT_MISSING_IN_OUTPUT: "missing",
        IssueCode.ROUNDTRIP_MISMATCH: "mismatch",
        IssueCode.SHRINK_LIMIT_REACHED: "too-small",
        IssueCode.FONT_GLYPH_MISSING: "no-glyph",
    }.get(issue.code, issue.code.value)
    return f"{short} {issue.element_id or ''}".strip()


def _item_bbox(item: dict) -> BBox | None:
    raw = item.get("bbox")
    if not isinstance(raw, dict):
        return None
    try:
        return BBox(x0=raw["x0"], y0=raw["y0"], x1=raw["x1"], y1=raw["y1"])
    except (KeyError, ValueError):
        return None
