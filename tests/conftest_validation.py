"""Dựng IR và LayoutPlan bằng tay cho test tầng validation.

Không dùng PDF thật: cả năm validator đều là hàm thuần hoặc nhận `Reparse` qua
hàm tạo, nên test dựng đúng hình dạng dữ liệu cần thiết và không gì hơn. Đó cũng
là lý do tầng này được thiết kế như vậy ngay từ đầu.
"""

from __future__ import annotations

from app.domain.ir.enums import ElementType, ParserTier, PrimaryClass
from app.domain.ir.geometry import BBox, Margins, Size
from app.domain.ir.inline import InlineText
from app.domain.ir.models import (
    DocumentIR,
    DocumentMeta,
    DocumentProfile,
    FigureElement,
    PageIR,
    SourceRef,
    TextElement,
)
from app.domain.ports import LayoutPlan
from app.validation.reparse import ExtractedText, ReparsedDoc, ReparsedPage

PAGE_W, PAGE_H = 595.0, 842.0
MARGINS = Margins(left=72.0, right=72.0, top=72.0, bottom=72.0)

_SRC = SourceRef(tier=ParserTier.NATIVE, parser="test", version="1")


def text_el(
    eid: str,
    text: str,
    *,
    page: int = 0,
    order: int = 0,
    bbox: tuple[float, float, float, float] = (72.0, 72.0, 523.0, 96.0),
    etype: ElementType = ElementType.PARAGRAPH,
    **kw,
) -> TextElement:
    return TextElement(
        id=eid,
        page=page,
        bbox=BBox.from_tuple(bbox),
        reading_order=order,
        type=etype,
        content=[InlineText(text=text)],
        source_ref=_SRC,
        **kw,
    )


def figure_el(
    eid: str,
    *,
    page: int = 0,
    order: int = 0,
    bbox: tuple[float, float, float, float] = (72.0, 300.0, 523.0, 500.0),
) -> FigureElement:
    return FigureElement(
        id=eid,
        page=page,
        bbox=BBox.from_tuple(bbox),
        reading_order=order,
        source_ref=_SRC,
    )


def make_ir(*elements, n_pages: int = 1, margins: Margins | None = MARGINS) -> DocumentIR:
    pages = [
        PageIR(
            number=i,
            size=Size(width=PAGE_W, height=PAGE_H),
            margins=margins,
            element_ids=[e.id for e in elements if e.page == i],
        )
        for i in range(n_pages)
    ]
    return DocumentIR(
        meta=DocumentMeta(source_filename="test.pdf", n_pages=n_pages),
        profile=DocumentProfile(primary=PrimaryClass.TEXT_PDF),
        pages=pages,
        elements={e.id: e for e in elements},
    )


def placed(eid: str, bbox: tuple[float, float, float, float], *, font_size: float = 10.0) -> dict:
    x0, y0, x1, y1 = bbox
    return {
        "id": eid,
        "bbox": {"x0": x0, "y0": y0, "x1": x1, "y1": y1},
        "lines": ["lorem"],
        "font_size": font_size,
        "line_height": font_size * 1.2,
        "tracking": 0.0,
    }


def make_plan(pages: dict[int, list[dict]], *, skipped: list[str] | None = None) -> LayoutPlan:
    """`pages` là {số trang: [placed(...)]} — một cột cho gọn."""
    return LayoutPlan(
        pages=[
            {
                "page": n,
                "columns": [
                    {
                        "bbox": {"x0": 72.0, "y0": 72.0, "x1": 523.0, "y1": 770.0},
                        "placed": items,
                        "relaxation": {"font_scale": 1.0, "leading_scale": 1.0,
                                       "tracking": 0.0, "space_scale": 1.0},
                        "fill_ratio": 0.5,
                    }
                ],
            }
            for n, items in sorted(pages.items())
        ],
        item_ids=[it["id"] for items in pages.values() for it in items],
        skipped_ids=skipped or [],
    )


def reparsed(pages: dict[int, list[tuple[str, tuple[float, float, float, float]]]],
             *, n_images: int = 0, file_size: int = 0) -> ReparsedDoc:
    """`pages` là {số trang: [(từ, bbox)]} — mô phỏng get_text("words")."""
    return ReparsedDoc(
        pages=[
            ReparsedPage(
                number=n,
                width=PAGE_W,
                height=PAGE_H,
                texts=[
                    ExtractedText(page=n, bbox=BBox.from_tuple(bb), text=w) for w, bb in words
                ],
                n_images=n_images,
            )
            for n, words in sorted(pages.items())
        ],
        file_size=file_size,
    )


def words_across(text: str, bbox: tuple[float, float, float, float]):
    """Rải các từ của `text` đều theo chiều ngang trong `bbox`."""
    x0, y0, x1, y1 = bbox
    parts = text.split()
    if not parts:
        return []
    step = (x1 - x0) / len(parts)
    return [
        (w, (x0 + i * step, y0, x0 + (i + 1) * step, y1)) for i, w in enumerate(parts)
    ]


def fake_reparse(doc: ReparsedDoc):
    """Bọc một `ReparsedDoc` dựng sẵn thành `Reparse` để tiêm vào validator."""

    def _reparse(pdf_path: str) -> ReparsedDoc:
        return doc

    return _reparse
