"""Test cho phát hiện hình vector và chuẩn hoá ảnh.

Hồi quy cho hai kiểu mất hình, cả hai đều im lặng:

  1. Biểu đồ vẽ bằng đường/đa giác (matplotlib, TikZ) KHÔNG xuất hiện trong
     get_text("dict") — hàm đó chỉ trả block ảnh bitmap. Trên tài liệu thử,
     hơn nửa số hình biến mất khỏi bản Word.

  2. Ảnh nhúng trong PDF giữ nguyên bytes gốc. Bytes hợp lệ nhưng header có thể
     ở dạng trình đọc khác từ chối: 43/45 ảnh JPEG của một tài liệu bắt đầu bằng
     SOI + COM thay vì APP0/APP1, và python-docx bỏ qua tất cả.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

pymupdf = pytest.importorskip("pymupdf", reason="cần pymupdf")

from app.domain.ir.geometry import BBox  # noqa: E402
from app.parsers.pdf.figures import (  # noqa: E402
    MIN_FIGURE_HEIGHT_PT,
    MIN_FIGURE_WIDTH_PT,
    MIN_PRIMITIVES,
    _cluster,
    _text_density,
    find_vector_figures,
)

INPUT = Path("tests/input")
DOCS = sorted(INPUT.glob("*.pdf")) if INPUT.is_dir() else []


# --------------------------------------------------------------------------- #
# Gom cụm
# --------------------------------------------------------------------------- #


def test_nearby_rects_merge_into_one_cluster() -> None:
    """Các nét của một biểu đồ nằm sát nhau phải thành MỘT hình."""
    rects = [(100, 100, 150, 150), (152, 100, 200, 150), (100, 152, 200, 200)]
    clusters = _cluster(rects, gap=12.0)
    assert len(clusters) == 1
    box, count = clusters[0]
    assert count == 3
    assert box == [100, 100, 200, 200]


def test_distant_rects_stay_separate() -> None:
    clusters = _cluster([(0, 0, 50, 50), (400, 400, 450, 450)], gap=12.0)
    assert len(clusters) == 2


def test_cluster_is_transitive() -> None:
    """A gần B, B gần C, A xa C -> cả ba vẫn là một hình."""
    rects = [(0, 0, 30, 30), (35, 0, 65, 30), (70, 0, 100, 30)]
    assert len(_cluster(rects, gap=10.0)) == 1


# --------------------------------------------------------------------------- #
# Mật độ chữ
# --------------------------------------------------------------------------- #


def test_text_density_of_empty_region_is_zero() -> None:
    assert _text_density(BBox(x0=0, y0=0, x1=100, y1=100), []) == 0.0


def test_text_density_counts_overlap_only() -> None:
    region = BBox(x0=0, y0=0, x1=100, y1=100)
    assert _text_density(region, [(0, 0, 50, 100)]) == pytest.approx(0.5)
    assert _text_density(region, [(200, 200, 300, 300)]) == 0.0


def test_thresholds_reject_underlines_and_cell_borders() -> None:
    """Gạch chân và khung ô nhỏ hơn ngưỡng, không được nhận là hình."""
    assert MIN_FIGURE_WIDTH_PT >= 50 and MIN_FIGURE_HEIGHT_PT >= 30
    assert MIN_PRIMITIVES >= 2


# --------------------------------------------------------------------------- #
# Trên PDF thật
# --------------------------------------------------------------------------- #


@pytest.mark.skipif(not DOCS, reason="cần PDF mẫu trong tests/input/")
def test_vector_figures_found_in_real_documents() -> None:
    """Ít nhất một tài liệu trong corpus phải có hình vector.

    Nếu test này ngừng tìm thấy gì, nhiều khả năng bước rasterize đã hỏng chứ
    không phải corpus đổi.
    """
    total = 0
    for pdf in DOCS:
        doc = pymupdf.open(pdf)
        for page in doc:
            total += len(find_vector_figures(page))
    assert total > 0


@pytest.mark.skipif(not DOCS, reason="cần PDF mẫu trong tests/input/")
def test_vector_figures_do_not_swallow_body_text() -> None:
    """Vùng hình không được trùm lên vùng có mật độ chữ cao.

    Không có chốt này, khung quanh phần tóm tắt biến cả đoạn văn thành 'hình'.
    """
    for pdf in DOCS:
        doc = pymupdf.open(pdf)
        for page in doc:
            tb = [
                tuple(b["bbox"])
                for b in page.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT)["blocks"]
                if b["type"] == 0
            ]
            for fig in find_vector_figures(page, text_bboxes=tb):
                assert _text_density(fig.bbox, tb) <= 0.45, f"{pdf.name} tr{page.number}"


@pytest.mark.skipif(not DOCS, reason="cần PDF mẫu trong tests/input/")
def test_extracted_images_are_embeddable_in_word(tmp_path: Path) -> None:
    """Mọi ảnh trích ra phải nhúng được vào Word.

    Đây là hồi quy cho lỗi JPEG bắt đầu bằng SOI+COM: bytes hợp lệ, PIL đọc
    được, nhưng python-docx từ chối và bản Word mất sạch hình.
    """
    docx = pytest.importorskip("docx", reason="cần python-docx")
    from app.parsers.pdf.extractor import PyMuPDFExtractor, PyMuPDFPageSource

    pdf = max(DOCS, key=lambda p: p.stat().st_size)  # file nhiều ảnh nhất
    doc = pymupdf.open(pdf)
    src = PyMuPDFPageSource(doc)
    ex = PyMuPDFExtractor(asset_dir=tmp_path)

    assets = [a for i in range(src.page_count()) for a in ex.extract(src, i).images]
    assert assets, "tài liệu này phải có ảnh"
    assert not ex.asset_issues, [i.message for i in ex.asset_issues]

    for asset in assets:
        docx.Document().add_picture(asset.uri)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
