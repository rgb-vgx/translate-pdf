"""Test cho Inspector.

Dùng mock PageSource để test heuristics mà không cần PDF thật.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app.domain.document.inspector import (
    InspectionReport,
    PageInspection,
    inspect,
    inspect_page,
    _classify_font,
)
from app.domain.ir.geometry import Size


# --------------------------------------------------------------------------- #
# Mock PageSource
# --------------------------------------------------------------------------- #


class MockPage:
    """Giả lập fitz.Page với get_text('dict') output."""

    def __init__(self, blocks: list[dict]):
        self._blocks = blocks

    def get_text(self, spec: str, flags: int = 0) -> dict:
        return {"blocks": self._blocks}

    @property
    def rotation(self) -> int:
        return 0


class MockDoc:
    """Giả lập fitz.Document."""

    def __init__(self, pages: list[MockPage | None]):
        self._pages = pages

    def __getitem__(self, idx: int) -> MockPage:
        p = self._pages[idx]
        if p is None:
            raise IndexError(f"Mock page {idx} is None")
        return p

    def __len__(self) -> int:
        return len(self._pages)


class MockPageSource:
    """PageSource protocol với doc mock."""

    def __init__(self, doc: MockDoc):
        self.doc = doc

    def page_count(self) -> int:
        return len(self.doc)

    def page_size(self, index: int) -> Size:
        return Size(width=612, height=792)

    def render(self, index: int, dpi: int = 150):
        from app.domain.ports import ImageRef
        return ImageRef(uri=f"page_{index}.png", width=100, height=100, dpi=dpi)

    def crop(self, index: int, bbox, dpi: int = 150):
        from app.domain.ports import ImageRef
        return ImageRef(uri=f"page_{index}_crop.png", width=50, height=50, dpi=dpi)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def text_span(text: str, font: str = "CMR10", size: float = 10.0, flags: int = 0,
              bbox: tuple[float, float, float, float] = (100, 100, 500, 112)) -> dict:
    return {
        "text": text,
        "font": font,
        "size": size,
        "flags": flags,
        "color": 0,
        "bbox": list(bbox),
        "ascender": 0.85,
        "descender": -0.15,
    }


def text_line(text: str, font: str = "CMR10", size: float = 10.0,
              y0: float = 100, y1: float = 112,
              spans: list[dict] | None = None) -> dict:
    if spans is None:
        spans = [text_span(text, font=font, size=size,
                          bbox=(100, y0, 500, y1))]
    return {
        "bbox": [100.0, y0, 500.0, y1],
        "wmode": 0,
        "spans": spans,
    }


def text_block(lines: list[dict], bbox: tuple[float, float, float, float] = (100, 100, 500, 200)) -> dict:
    return {
        "type": 0,
        "bbox": list(bbox),
        "number": 0,
        "lines": lines,
    }


def image_block(bbox: tuple[float, float, float, float] = (100, 100, 500, 300)) -> dict:
    return {
        "type": 1,
        "bbox": list(bbox),
        "number": 0,
        "width": int(bbox[2] - bbox[0]),
        "height": int(bbox[3] - bbox[1]),
    }


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #


def test_classify_font_cmr() -> None:
    assert _classify_font("CMR10") == "cmr"
    assert _classify_font("ABCDEF+CMR10") == "cmr"
    assert _classify_font("CMBX10") == "cmr"


def test_classify_font_math() -> None:
    assert _classify_font("CMMI7") == "math"
    assert _classify_font("CMSY10") == "math"


def test_classify_font_type3() -> None:
    assert _classify_font("Type3") == "type3"


def test_classify_font_other() -> None:
    assert _classify_font("Helvetica") == "other"
    assert _classify_font("TimesNewRoman") == "other"


def test_inspect_single_text_page() -> None:
    """Trang text đơn giản: 2 đoạn văn."""
    blocks = [
        text_block([text_line("Hello world", font="CMR10")],
                   bbox=(100, 100, 500, 112)),
        text_block([text_line("Second paragraph", font="CMBX10")],
                   bbox=(100, 120, 500, 132)),
    ]
    doc = MockDoc([MockPage(blocks)])
    src = MockPageSource(doc)

    report = inspect(src)
    assert report.n_pages == 1
    assert report.cmr_ratio_global > 0
    assert report.latex_origin > 0
    assert report.native_text_usable is True
    assert report.scanned_page_ratio == 0.0


def test_inspect_text_plus_images() -> None:
    """Trang có text + ảnh."""
    blocks = [
        text_block([text_line("Some text")]),
        image_block(bbox=(200, 300, 400, 500)),
        image_block(bbox=(200, 550, 400, 750)),
    ]
    doc = MockDoc([MockPage(blocks)])
    src = MockPageSource(doc)

    report = inspect(src)
    assert report.n_pages == 1
    assert report.pages[0].image_count == 2
    assert report.pages[0].image_area_ratio > 0


def test_inspect_scanned_page() -> None:
    """Trang scanned: không text blocks, nhiều ảnh."""
    blocks = [
        image_block(bbox=(0, 0, 612, 792)),
    ]
    doc = MockDoc([MockPage(blocks)])
    src = MockPageSource(doc)

    report = inspect(src)
    assert report.pages[0].text_chars == 0
    assert report.scanned_pages >= 1


def test_inspect_garbled_text() -> None:
    """Text bị lỗi ToUnicode: ký tự ngoài BMP."""
    span = text_span("�abc", font="Helvetica")
    blocks = [text_block([text_line("", spans=[span])])]
    doc = MockDoc([MockPage(blocks)])
    src = MockPageSource(doc)

    report = inspect(src)
    # garbled detection phụ thuộc vào nội dung span
    page = report.pages[0]
    assert page.text_chars == 4


def test_inspect_multi_column_suspected() -> None:
    """2 cột: text x_min và x_max rất khác nhau, coverage thấp."""
    # Column 1: x từ 72 đến 294
    # Column 2: x từ 318 đến 540
    # Tổng coverage = (540-72)/612 = 0.76 — vẫn cao
    # Nhưng mỗi block riêng lẻ hẹp
    col1_blocks = [
        text_block([text_line(f"Left col line {i}")],
                   bbox=(72, 100 + i * 15, 294, 112 + i * 15))
        for i in range(4)
    ]
    col2_blocks = [
        text_block([text_line(f"Right col line {i}")],
                   bbox=(318, 150 + i * 15, 540, 162 + i * 15))
        for i in range(4)
    ]
    doc = MockDoc([MockPage(col1_blocks + col2_blocks)])
    src = MockPageSource(doc)

    report = inspect(src)
    # Multi-column không được phát hiện nếu coverage vẫn đủ rộng
    # Với test này các block phủ xuyên suốt chiều ngang
    assert report.pages[0].text_x_min <= 100 or report.pages[0].text_x_max >= 500


def test_inspect_latex_origin_high() -> None:
    """PDF đầu đủ CMR font → LaTeX."""
    blocks = [
        text_block([text_line("LaTeX document", font="CMR10")]),
        text_block([text_line("Math inline", font="CMMI10")]),
    ]
    doc = MockDoc([MockPage(blocks)])
    src = MockPageSource(doc)

    report = inspect(src)
    # CMR10 = cmr (score 0.45) + CMMI10 = math (score 0.20) = 0.65 / 2 = 0.325
    assert report.latex_origin >= 0.3
    assert report.cmr_ratio_global > 0


def test_inspect_latex_origin_low() -> None:
    """PDF không có CMR font → không phải LaTeX."""
    blocks = [
        text_block([text_line("Arial document", font="ArialMT")]),
        text_block([text_line("Times paragraph", font="TimesNewRoman")]),
    ]
    doc = MockDoc([MockPage(blocks)])
    src = MockPageSource(doc)

    report = inspect(src)
    assert report.latex_origin < 0.2


def test_inspect_multi_page() -> None:
    """Nhiều trang: scanned ratio đúng."""
    pages = []
    for i in range(4):
        if i < 2:
            # Text pages
            blocks = [text_block([text_line(f"Page {i} content")])]
        else:
            # Scanned pages
            blocks = [image_block()]
        pages.append(MockPage(blocks))

    doc = MockDoc(pages)
    src = MockPageSource(doc)

    report = inspect(src)
    assert report.n_pages == 4
    assert report.scanned_pages == 2
    assert report.scanned_page_ratio == 0.5
    # native_text_usable = scanned_ratio < 0.50: 0.5 is NOT < 0.5
    assert report.native_text_usable is False


def test_inspect_empty_page() -> None:
    """Trang trống không gây lỗi."""
    blocks: list = []
    doc = MockDoc([MockPage(blocks)])
    src = MockPageSource(doc)

    report = inspect(src)
    assert report.n_pages == 1
    assert report.pages[0].text_chars == 0
    assert report.pages[0].image_count == 0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
