"""Test cho việc trích hình và gắn caption.

Hồi quy cho một chuỗi lỗi làm MẤT TRẮNG mọi hình mà không báo gì:

  1. get_text("dict", flags=TEXT_PRESERVE_WHITESPACE) ghi đè cờ mặc định, tắt
     luôn TEXT_PRESERVE_IMAGES -> không block ảnh nào được trả về.
  2. LayoutBlock của ảnh mang id "p2_img_5" trong khi vòng dựng element tra
     ngược bằng regex "p\\d+_b(\\d+)" -> không khớp -> bỏ qua.
  3. Asset chỉ có tên file, không có bytes -> DOCX/PDF không nhúng lại được.
  4. FIGURE_CAPTION_RE không khớp "Figure 1" (chỉ khớp "Fig 1"/"Fig. 1").
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

pymupdf = pytest.importorskip("pymupdf", reason="cần pymupdf")

from app.domain.ir.enums import ElementType  # noqa: E402
from app.parsers.builder import (  # noqa: E402
    FIGURE_CAPTION_RE,
    TABLE_CAPTION_RE,
    raw_blocks_to_layout_blocks,
)
from app.parsers.pdf.extractor import PyMuPDFExtractor, PyMuPDFPageSource  # noqa: E402

PDF = Path("tests/input/NIPS-2017-attention-is-all-you-need-Paper.pdf")
_HAS_PDF = PDF.is_file()


# --------------------------------------------------------------------------- #
# Regex caption
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("text", [
    "Figure 1: The Transformer - model architecture.",
    "Figure 2: (left) Scaled Dot-Product Attention.",
    "Fig. 3: something",
    "fig 4 - another",
])
def test_figure_caption_matches(text: str) -> None:
    assert FIGURE_CAPTION_RE.match(text)


@pytest.mark.parametrize("text", [
    "Table 2: The Transformer achieves better BLEU",
    "Bảng 3: Biến thể",
    "Table 3 - Variations",
])
def test_table_caption_matches(text: str) -> None:
    assert TABLE_CAPTION_RE.match(text)


@pytest.mark.parametrize("text", [
    "Table 2 summarizes our results and compares translation quality",
    "Figure 3 shows that attention heads learn different tasks",
    "In Table 1 we compare",
])
def test_body_sentences_are_not_captions(text: str) -> None:
    """Caption thật luôn có dấu phân cách sau số. Không có chốt này thì câu thân
    bài 'Table 2 summarizes...' bị gán nhầm thành caption."""
    assert not FIGURE_CAPTION_RE.match(text)
    assert not TABLE_CAPTION_RE.match(text)


# --------------------------------------------------------------------------- #
# Trích hình từ PDF thật
# --------------------------------------------------------------------------- #


@pytest.mark.skipif(not _HAS_PDF, reason="cần PDF mẫu trong tests/input/")
def test_image_blocks_are_extracted(tmp_path: Path) -> None:
    """Cờ mặc định của get_text('dict') phải giữ block ảnh."""
    doc = pymupdf.open(PDF)
    src = PyMuPDFPageSource(doc)
    ex = PyMuPDFExtractor(asset_dir=tmp_path)
    total = sum(len(ex.extract(src, i).images) for i in range(src.page_count()))
    assert total == 3, "bài NIPS 2017 có đúng 3 ảnh"


@pytest.mark.skipif(not _HAS_PDF, reason="cần PDF mẫu trong tests/input/")
def test_asset_files_are_written(tmp_path: Path) -> None:
    """Asset phải trỏ tới file CÓ THẬT, nếu không DOCX/PDF không nhúng lại được."""
    doc = pymupdf.open(PDF)
    src = PyMuPDFPageSource(doc)
    ex = PyMuPDFExtractor(asset_dir=tmp_path)
    for i in range(src.page_count()):
        for asset in ex.extract(src, i).images:
            p = Path(asset.uri)
            assert p.is_file() and p.stat().st_size > 0, asset.id


@pytest.mark.skipif(not _HAS_PDF, reason="cần PDF mẫu trong tests/input/")
def test_image_block_id_matches_lookup_scheme(tmp_path: Path) -> None:
    """id của LayoutBlock ảnh phải cùng lược đồ 'p{trang}_b{idx}' với block text.

    Dùng lược đồ khác thì vòng dựng element tra ngược không ra và bỏ im lặng.
    """
    import re

    doc = pymupdf.open(PDF)
    src = PyMuPDFPageSource(doc)
    ex = PyMuPDFExtractor(asset_dir=tmp_path)
    raw = ex.extract(src, 2)
    figs = [b for b in raw_blocks_to_layout_blocks(raw) if b.kind == "figure"]
    assert figs, "trang 3 của bài có một hình"
    for b in figs:
        assert re.match(r"p\d+_b\d+$", b.id), b.id


@pytest.mark.skipif(not _HAS_PDF, reason="cần PDF mẫu trong tests/input/")
def test_figures_reach_the_ir_with_captions(tmp_path: Path) -> None:
    """Chạy đúng đường mà worker chạy — KHÔNG import pymupdf.layout.

    `import pymupdf.layout` bật model ONNX cho find_tables() ở phạm vi TOÀN
    TIẾN TRÌNH. Import nó ở đây làm mọi test chạy sau đó thấy một bộ dò bảng
    khác với bộ mà production dùng, nên bộ test đo nhầm hệ thống. Xem
    app/parsers/pdf/tables.py để biết vì sao production không bật nó.
    """
    from app.domain.document.classifier import classify_to_profile
    from app.domain.document.inspector import inspect
    from app.parsers.builder import build_ir
    from app.parsers.pdf.tables import find_table_regions

    doc = pymupdf.open(PDF)
    src = PyMuPDFPageSource(doc)
    ex = PyMuPDFExtractor(asset_dir=tmp_path)
    raws = [ex.extract(src, i) for i in range(src.page_count())]
    profile, _ = classify_to_profile(inspect(raws))
    regions = {i: find_table_regions(doc[i]) for i in range(src.page_count())}
    ir = build_ir(raws, source_filename="a.pdf", profile=profile, table_regions=regions)

    figs = [e for e in ir.elements.values() if e.type is ElementType.FIGURE]
    assert len(figs) == 3
    assert len(ir.assets) == 3
    assert all(Path(a.uri).is_file() for a in ir.assets.values())

    # Figure 1 và Figure 2 phải có caption; ảnh con thứ hai của Figure 2 thì không
    captioned = [f for f in figs if f.caption_id]
    assert len(captioned) == 2
    for f in captioned:
        assert ir.elements[f.caption_id].text.lower().startswith("figure")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
