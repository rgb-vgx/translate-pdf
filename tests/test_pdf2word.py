"""Test cho đường PDF -> Word (không dịch).

Đây là đường ngắn nhất chạm vào TOÀN BỘ khâu hiểu tài liệu: extract, phân loại,
dò bảng, dựng IR, xuất DOCX. Vì không có bước dịch nào chen vào, mọi khác biệt
giữa PDF gốc và DOCX ra đều là lỗi của khâu hiểu tài liệu — nên bộ test này
cũng là lưới an toàn cho đường dịch.

Các bất biến được chốt ở đây:

  * DOCX mở được bằng python-docx (không phải chỉ "file tồn tại")
  * số trang và số element khớp với IR
  * hình được NHÚNG THẬT, không phải chỗ trống có tên
  * IR ghi kèm đọc lại được và cho ra đúng tài liệu đó
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

pytest.importorskip("pymupdf", reason="cần pymupdf")
pytest.importorskip("docx", reason="cần python-docx")

from app.domain.ir.models import DocumentIR  # noqa: E402
from app.workers.pdf2word import Pdf2WordResult, convert, convert_ir  # noqa: E402

INPUT = Path(__file__).resolve().parents[1] / "tests" / "input"
DOCS = sorted(INPUT.glob("*.pdf")) if INPUT.is_dir() else []

pytestmark = pytest.mark.skipif(not DOCS, reason="cần PDF mẫu trong tests/input/")


@pytest.fixture(scope="module")
def converted(tmp_path_factory) -> Pdf2WordResult:
    """Chuyển một tài liệu, dùng lại cho nhiều test.

    Chọn file NHỎ NHẤT: bộ test phải chạy nhanh, và các bất biến ở đây không
    phụ thuộc vào độ phức tạp của tài liệu.
    """
    out_dir = tmp_path_factory.mktemp("pdf2word")
    pdf = min(DOCS, key=lambda p: p.stat().st_size)
    return convert(pdf, out_dir / "out.docx", save_ir=True)


# --------------------------------------------------------------------------- #
# File ra
# --------------------------------------------------------------------------- #


def test_docx_opens_in_word_reader(converted: Pdf2WordResult) -> None:
    """File phải MỞ ĐƯỢC, không chỉ tồn tại.

    Ký tự điều khiển lọt từ PDF vào từng làm hỏng cả file: lxml từ chối, và lỗi
    chỉ lộ ra khi người dùng mở lên.
    """
    import docx

    doc = docx.Document(converted.output_docx)
    assert doc.paragraphs, "tài liệu rỗng"


def test_output_carries_visible_text(converted: Pdf2WordResult) -> None:
    import docx

    doc = docx.Document(converted.output_docx)
    text = "\n".join(p.text for p in doc.paragraphs)
    assert len(text.strip()) > 500, "quá ít chữ — nhiều khả năng mất nội dung"


def test_result_counts_match_document(converted: Pdf2WordResult) -> None:
    assert converted.pages > 0
    assert converted.elements > 0
    assert sum(converted.type_counts.values()) == converted.elements
    assert converted.seconds > 0


def test_summary_is_human_readable(converted: Pdf2WordResult) -> None:
    s = converted.summary
    assert str(converted.pages) in s and str(converted.elements) in s


# --------------------------------------------------------------------------- #
# Hình: nhúng thật hay chỉ còn chỗ trống
# --------------------------------------------------------------------------- #


def test_figures_are_embedded_not_placeholders(converted: Pdf2WordResult) -> None:
    """Không được có 'hình không nhúng được' nào.

    Hồi quy cho lỗi JPEG SOI+COM: python-docx từ chối ảnh, bản Word mất sạch
    hình mà pipeline vẫn báo thành công.
    """
    import docx

    doc = docx.Document(converted.output_docx)
    bad = [p.text for p in doc.paragraphs if "không nhúng được" in p.text]
    assert not bad, bad


def test_assets_written_to_disk(converted: Pdf2WordResult) -> None:
    assets = Path(converted.output_docx).parent / "out_assets"
    if converted.assets:
        assert assets.is_dir()
        assert len(list(assets.iterdir())) >= converted.assets


# --------------------------------------------------------------------------- #
# IR ghi kèm
# --------------------------------------------------------------------------- #


def test_saved_ir_round_trips(converted: Pdf2WordResult) -> None:
    """IR ghi ra phải parse lại được thành đúng tài liệu đó.

    Đây là điều kiện để render lại mà không phải chạy lại cả pipeline.
    """
    assert converted.ir_path
    raw = json.loads(Path(converted.ir_path).read_text(encoding="utf-8"))
    ir = DocumentIR.model_validate(raw)
    assert len(ir.elements) == converted.elements
    assert len(ir.pages) == converted.pages


def test_convert_ir_renders_without_touching_pdf(
    converted: Pdf2WordResult, tmp_path: Path
) -> None:
    ir = DocumentIR.model_validate(
        json.loads(Path(converted.ir_path or "").read_text(encoding="utf-8"))
    )
    out = convert_ir(ir, tmp_path / "again.docx")
    assert out.is_file() and out.stat().st_size > 0


def test_ir_not_written_unless_requested(tmp_path: Path) -> None:
    res = convert(min(DOCS, key=lambda p: p.stat().st_size), tmp_path / "x.docx")
    assert res.ir_path is None
    assert not (tmp_path / "x.ir.json").exists()


# --------------------------------------------------------------------------- #
# Toàn corpus — rẻ hơn nghe tưởng, và bắt được lỗi riêng của từng tài liệu
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("pdf", DOCS, ids=lambda p: p.stem[:24])
def test_every_sample_converts(pdf: Path, tmp_path: Path) -> None:
    """Mỗi PDF mẫu phải chuyển được, không văng exception, không mất hình."""
    res = convert(pdf, tmp_path / f"{pdf.stem}.docx")
    assert Path(res.output_docx).is_file()
    assert res.elements > 0

    import docx

    doc = docx.Document(res.output_docx)
    assert not [p.text for p in doc.paragraphs if "không nhúng được" in p.text]
