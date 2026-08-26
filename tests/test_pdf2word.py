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
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

pytest.importorskip("pymupdf", reason="cần pymupdf")
pytest.importorskip("docx", reason="cần python-docx")

from app.domain.ir.enums import ElementType  # noqa: E402
from app.domain.ir.models import DocumentIR, TableElement, TextElement  # noqa: E402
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


# --------------------------------------------------------------------------- #
# Bất biến cấu trúc, đo trên chính tài liệu — không cần nhãn ngoài
# --------------------------------------------------------------------------- #


_IR_CACHE: dict[str, DocumentIR] = {}


def _ir_of(pdf: Path, tmp_path: Path) -> DocumentIR:
    """IR của một PDF, dựng MỘT lần rồi dùng lại.

    Các bất biến dưới đây chỉ ĐỌC IR, nên chuyển lại cho từng test là lãng phí
    thuần: tài liệu lớn nhất mất 15 giây, nhân với số bất biến thì cả bộ test
    chậm tới mức không ai chạy nó nữa — và một bộ test không ai chạy thì không
    bảo vệ được gì.
    """
    cached = _IR_CACHE.get(str(pdf))
    if cached is None:
        res = convert(pdf, tmp_path / f"{pdf.stem}.docx", save_ir=True)
        cached = DocumentIR.model_validate(
            json.loads(Path(res.ir_path or "").read_text(encoding="utf-8"))
        )
        _IR_CACHE[str(pdf)] = cached
    return cached


_TABLE_REF_RE = re.compile(r"(?i)(?<![A-Za-z])Table\s+(\d+)")
_REF_ENTRY_NUM_RE = re.compile(r"^\s*\[?(\d{1,3})[\].]")
_CAPTION_NUM_RE = re.compile(r"(?i)^\s*(figure|fig\.?|table|bảng)\s*(\d+)")
_FIGURE_MENTION_RE = re.compile(r"(?i)(?<![a-z])Figure\s+(\d+)")
_CAPTION_LABEL_RE = re.compile(r"(?i)^\s*(?:table|figure|fig\.?|bảng)(?![A-Za-z])")


@pytest.mark.parametrize("pdf", DOCS, ids=lambda p: p.stem[:24])
def test_table_count_matches_the_documents_own_numbering(pdf: Path, tmp_path: Path) -> None:
    """Số bảng phải khớp số hiệu "Table N" cao nhất mà chính tài liệu dùng.

    Đây là nhãn MIỄN PHÍ và đáng tin: tác giả tự đánh số bảng của mình. Thiếu
    bảng nghĩa là một bảng đã thành các đoạn văn rời rạc; thừa bảng nghĩa là
    một khối chữ nào đó đã bị biến thành lưới.
    """
    ir = _ir_of(pdf, tmp_path)
    text = " ".join(
        el.text for el in ir.elements.values() if isinstance(el, TextElement)
    )
    numbers = {int(n) for n in _TABLE_REF_RE.findall(text)}
    if not numbers:
        pytest.skip("tài liệu không có bảng được đánh số")

    found = sum(1 for el in ir.elements.values() if isinstance(el, TableElement))
    assert found == max(numbers), f"đánh số tới Table {max(numbers)} nhưng dựng được {found}"


@pytest.mark.parametrize("pdf", DOCS, ids=lambda p: p.stem[:24])
def test_reference_list_has_no_gaps(pdf: Path, tmp_path: Path) -> None:
    """Mục tham khảo phải đánh số liên tục 1..N, không thiếu số nào.

    Lại là nhãn lấy từ chính tài liệu. Thiếu một số nghĩa là hai mục đã dính
    làm một — mục sau biến mất khỏi danh sách vì marker "[7]" không còn ở đầu
    chuỗi, và không có cảnh báo nào vì chữ vẫn còn đủ.
    """
    ir = _ir_of(pdf, tmp_path)
    numbers = sorted(
        int(m.group(1))
        for el in ir.elements.values()
        if el.type is ElementType.REFERENCE_ENTRY
        and (m := _REF_ENTRY_NUM_RE.match(el.text))
    )
    if len(numbers) < 5:
        pytest.skip("tài liệu không có danh sách tham khảo đánh số")

    assert numbers == list(range(1, len(numbers) + 1)), (
        f"thiếu {sorted(set(range(1, max(numbers) + 1)) - set(numbers))}"
    )


@pytest.mark.parametrize("pdf", DOCS, ids=lambda p: p.stem[:24])
def test_every_figure_the_text_mentions_has_a_caption(pdf: Path, tmp_path: Path) -> None:
    """Mỗi "Figure N" thân bài nhắc tới phải có một caption mang đúng số đó.

    Bắt được kiểu hỏng mà không phép đo chữ nào thấy: caption viết không có dấu
    phân cách ("Figure 1 ReWorld follows...") từng không được nhận là caption
    nào cả — chữ vẫn còn nguyên, chỉ là trôi thành đoạn văn giữa hai hình.
    """
    ir = _ir_of(pdf, tmp_path)
    captioned = {
        int(m.group(2))
        for el in ir.elements.values()
        if el.type is ElementType.CAPTION
        and (m := _CAPTION_NUM_RE.match(el.text))
        and m.group(1).lower() not in ("table", "bảng")
    }
    text = " ".join(
        el.text for el in ir.elements.values() if isinstance(el, TextElement)
    )
    mentioned = {int(n) for n in _FIGURE_MENTION_RE.findall(text)}
    if not mentioned:
        pytest.skip("tài liệu không nhắc tới hình nào theo số")

    assert not (mentioned - captioned), f"thiếu caption cho {sorted(mentioned - captioned)}"


@pytest.mark.parametrize("pdf", DOCS, ids=lambda p: p.stem[:24])
def test_no_caption_is_left_orphaned(pdf: Path, tmp_path: Path) -> None:
    """Caption không gắn được vào hình/bảng nào = hình hoặc bảng đó đã mất."""
    ir = _ir_of(pdf, tmp_path)
    orphans = [
        el.text[:60]
        for el in ir.elements.values()
        if el.type is ElementType.CAPTION and not getattr(el, "anchor_id", None)
    ]
    assert not orphans, orphans


@pytest.mark.parametrize("pdf", DOCS, ids=lambda p: p.stem[:24])
def test_caption_text_does_not_leak_into_table_cells(pdf: Path, tmp_path: Path) -> None:
    """Ô bảng không được bắt đầu bằng "Table N" / "Figure N".

    Vùng bảng trùm lên caption thì chữ caption vào thẳng hàng tiêu đề, và lưới
    trông vẫn hợp lệ nên không có cảnh báo nào.
    """
    ir = _ir_of(pdf, tmp_path)
    leaked = [
        (el.id, "".join(getattr(i, "text", "") for i in cell.content)[:50])
        for el in ir.elements.values()
        if isinstance(el, TableElement)
        for cell in el.cells
        if _CAPTION_LABEL_RE.match("".join(getattr(i, "text", "") for i in cell.content))
    ]
    assert not leaked, leaked
