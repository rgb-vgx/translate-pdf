"""Test cho bộ xuất IR -> DOCX và bộ chấm điểm theo nhãn DOCX."""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

pytest.importorskip("docx", reason="cần python-docx")

from app.domain.ir.enums import ElementType, ParserTier, PrimaryClass  # noqa: E402
from app.domain.ir.geometry import BBox, Size  # noqa: E402
from app.domain.ir.inline import InlineCitation, InlineMath, InlineText, TextStyle  # noqa: E402
from app.domain.ir.models import (  # noqa: E402
    DocumentIR,
    DocumentMeta,
    DocumentProfile,
    PageIR,
    SourceRef,
    TableCell,
    TableElement,
    TextElement,
)
from app.rendering.docx import export_docx  # noqa: E402
from tests.golden.from_docx import extract_labels, score_ir  # noqa: E402

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
LATEX = r"D = \{d_1,\dots,d_M\}"


def _src() -> SourceRef:
    return SourceRef(tier=ParserTier.NATIVE, parser="test")


def make_ir() -> DocumentIR:
    els = {
        "t": TextElement(id="t", type=ElementType.TITLE, page=0,
                         bbox=BBox(x0=0, y0=0, x1=100, y1=20), reading_order=0,
                         content=[InlineText(text="Attention Is All You Need")],
                         source_ref=_src()),
        "h1": TextElement(id="h1", type=ElementType.HEADING, level=1, page=0,
                          bbox=BBox(x0=0, y0=30, x1=100, y1=40), reading_order=1,
                          content=[InlineText(text="1 Introduction")], source_ref=_src()),
        "h2": TextElement(id="h2", type=ElementType.HEADING, level=2, page=0,
                          bbox=BBox(x0=0, y0=50, x1=100, y1=60), reading_order=2,
                          content=[InlineText(text="1.1 Motivation")], source_ref=_src()),
        "p": TextElement(id="p", type=ElementType.PARAGRAPH, page=0,
                         bbox=BBox(x0=0, y0=70, x1=100, y1=90), reading_order=3,
                         content=[
                             InlineText(text="Mô hình tính toán "),
                             InlineMath(latex=LATEX),
                             InlineText(text=" bằng "),
                             InlineText(text="RAG", style=TextStyle(bold=True)),
                             InlineCitation(raw="[12]"),
                         ],
                         source_ref=_src()),
        "tbl": TableElement(id="tbl", page=0, bbox=BBox(x0=0, y0=100, x1=100, y1=140),
                            reading_order=4, n_rows=2, n_cols=2, header_rows=1,
                            cells=[
                                TableCell(id="c00", row=0, col=0, is_header=True,
                                          bbox=BBox(x0=0, y0=100, x1=50, y1=120),
                                          content=[InlineText(text="Mô hình")]),
                                TableCell(id="c01", row=0, col=1, is_header=True,
                                          bbox=BBox(x0=50, y0=100, x1=100, y1=120),
                                          content=[InlineText(text="BLEU")]),
                                TableCell(id="c10", row=1, col=0,
                                          bbox=BBox(x0=0, y0=120, x1=50, y1=140),
                                          content=[InlineText(text="Cơ sở")]),
                                TableCell(id="c11", row=1, col=1,
                                          bbox=BBox(x0=50, y0=120, x1=100, y1=140),
                                          content=[InlineText(text="27.3")]),
                            ],
                            source_ref=_src()),
    }
    return DocumentIR(
        meta=DocumentMeta(source_filename="a.pdf", n_pages=1, title="Attention Is All You Need"),
        profile=DocumentProfile(primary=PrimaryClass.ACADEMIC_PDF),
        pages=[PageIR(number=0, size=Size(width=612, height=792),
                      element_ids=list(els))],
        elements=els,
        target_lang="vi",
    )


def _read(path: Path):
    root = ET.fromstring(zipfile.ZipFile(path).read("word/document.xml"))
    def ptext(e): return "".join(t.text or "" for t in e.iter(f"{W}t")).strip()
    paras = [(p.find(f"./{W}pPr/{W}pStyle"), ptext(p)) for p in root.iter(f"{W}p")]
    # styleId trong XML không có dấu cách ("Heading1"), còn python-docx nhận
    # tên hiển thị ("Heading 1"). Chuẩn hoá để test không phụ thuộc chi tiết đó.
    styled = [
        ((st.get(f"{W}val") if st is not None else "").replace(" ", ""), txt)
        for st, txt in paras
    ]
    return root, styled, ptext


def test_export_produces_valid_docx(tmp_path: Path) -> None:
    out = export_docx(make_ir(), tmp_path / "o.docx")
    assert out.is_file() and zipfile.is_zipfile(out)


def test_heading_levels_are_preserved(tmp_path: Path) -> None:
    _, styled, _ = _read(export_docx(make_ir(), tmp_path / "o.docx"))
    assert ("Heading1", "1 Introduction") in styled
    assert ("Heading2", "1.1 Motivation") in styled


def test_title_uses_title_style(tmp_path: Path) -> None:
    _, styled, _ = _read(export_docx(make_ir(), tmp_path / "o.docx"))
    assert any(s == "Title" and t == "Attention Is All You Need" for s, t in styled)


def test_table_becomes_a_real_word_table(tmp_path: Path) -> None:
    """Bảng phải là w:tbl thật, không phải text canh bằng khoảng trắng."""
    root, _, ptext = _read(export_docx(make_ir(), tmp_path / "o.docx"))
    tbls = list(root.iter(f"{W}tbl"))
    assert len(tbls) == 1
    rows = list(tbls[0].iter(f"{W}tr"))
    assert len(rows) == 2
    assert [ptext(c) for c in rows[0].iter(f"{W}tc")] == ["Mô hình", "BLEU"]
    assert [ptext(c) for c in rows[1].iter(f"{W}tc")] == ["Cơ sở", "27.3"]


def test_math_is_written_as_latex_not_mangled(tmp_path: Path) -> None:
    """Đây đúng chỗ công cụ PDF->Word thương mại làm hỏng: công thức bị bẹp
    thành text vỡ. Giữ nguyên LaTeX thì xấu nhưng ĐÚNG."""
    root, _, ptext = _read(export_docx(make_ir(), tmp_path / "o.docx"))
    body = "\n".join(ptext(p) for p in root.iter(f"{W}p"))
    assert LATEX in body


def test_citation_and_bold_survive(tmp_path: Path) -> None:
    root, _, ptext = _read(export_docx(make_ir(), tmp_path / "o.docx"))
    body = "\n".join(ptext(p) for p in root.iter(f"{W}p"))
    assert "[12]" in body and "RAG" in body


def test_marginalia_excluded(tmp_path: Path) -> None:
    """Word tự quản lý số trang; chèn vào thân bài là rác giữa văn bản."""
    ir = make_ir()
    ir.elements["pn"] = TextElement(
        id="pn", type=ElementType.PAGE_NUMBER, page=0,
        bbox=BBox(x0=0, y0=700, x1=20, y1=710), reading_order=99,
        content=[InlineText(text="7")], source_ref=_src())
    ir.pages[0].element_ids.append("pn")
    root, _, ptext = _read(export_docx(ir, tmp_path / "o.docx"))
    body = [ptext(p) for p in root.iter(f"{W}p")]
    assert "7" not in body


# --------------------------------------------------------------------------- #
# Bộ chấm điểm
# --------------------------------------------------------------------------- #


def test_scorer_roundtrips_own_output(tmp_path: Path) -> None:
    """Xuất IR ra DOCX rồi lấy chính nó làm nhãn -> phải khớp tuyệt đối."""
    ir = make_ir()
    labels = extract_labels(export_docx(ir, tmp_path / "o.docx"))
    report = score_ir(ir.model_dump(mode="json"), labels)
    assert report["heading_f1"] == 1.0
    assert report["tables_ir"] == report["tables_gold"]


def test_scorer_normalizes_section_numbering(tmp_path: Path) -> None:
    """Nhãn tham chiếu bỏ số mục, IR thì giữ — so thô sẽ ra 0% dù cả hai đúng."""
    ir = make_ir()
    labels = extract_labels(export_docx(ir, tmp_path / "o.docx"))
    labels.headings = [(1, "Introduction"), (2, "Motivation")]
    assert score_ir(ir.model_dump(mode="json"), labels)["heading_recall"] == 1.0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


# --------------------------------------------------------------------------- #
# Làm sạch ký tự cho XML
# --------------------------------------------------------------------------- #


def test_control_characters_are_stripped() -> None:
    """PDF là untrusted input và hay mang ký tự điều khiển. lxml từ chối chúng
    và làm HỎNG TOÀN BỘ file xuất, không chỉ một đoạn."""
    from app.rendering.docx.exporter import xml_safe

    out = xml_safe("xin" + chr(0x0B) + "chào" + chr(0x00) + " thế giới")
    assert chr(0x0B) not in out and chr(0x00) not in out
    assert out == "xinchào thế giới"


def test_tab_and_newline_survive() -> None:
    from app.rendering.docx.exporter import xml_safe

    assert xml_safe("a\tb\nc\rd") == "a\tb\nc\rd"


def test_export_survives_control_characters(tmp_path: Path) -> None:
    ir = make_ir()
    ir.elements["p"].content = [InlineText(text="trước" + chr(0x07) + "sau")]
    out = export_docx(ir, tmp_path / "ctrl.docx")
    assert zipfile.is_zipfile(out)


def test_missing_figure_is_reported_not_silent(tmp_path: Path) -> None:
    """Hình không nhúng được phải thành Issue. Im lặng bỏ qua sẽ cho ra bản Word
    thiếu hình mà không ai biết (P6)."""
    from app.domain.ir.enums import IssueCode
    from app.domain.ir.models import Asset, FigureElement
    from app.rendering.docx import DocxExporter

    ir = make_ir()
    ir.elements["fig"] = FigureElement(
        id="fig", page=0, bbox=BBox(x0=0, y0=200, x1=100, y1=300),
        reading_order=50, asset_id="missing", source_ref=_src(),
    )
    ir.assets["missing"] = Asset(id="missing", kind="image", uri="khong/ton/tai.png")
    ir.pages[0].element_ids.append("fig")

    exporter = DocxExporter()
    exporter.export(ir, tmp_path / "fig.docx")
    assert any(i.code is IssueCode.FIGURE_NOT_EMBEDDED for i in exporter.issues)


def test_text_inside_figures_is_kept_in_ir_but_not_printed(tmp_path: Path) -> None:
    """Nhãn trục đã nung vào ảnh: giữ trong IR (P6) nhưng không in lại vào Word."""
    from app.domain.ir.models import FigureElement

    ir = make_ir()
    ir.elements["label"] = TextElement(
        id="label", type=ElementType.PARAGRAPH, page=0,
        bbox=BBox(x0=10, y0=210, x1=60, y1=220), reading_order=51,
        content=[InlineText(text="NHAN_TRUC_TRONG_HINH")], source_ref=_src(),
    )
    ir.elements["fig2"] = FigureElement(
        id="fig2", page=0, bbox=BBox(x0=0, y0=200, x1=100, y1=300),
        reading_order=52, asset_id=None, embedded_text_ids=["label"], source_ref=_src(),
    )
    ir.pages[0].element_ids += ["label", "fig2"]

    root, _, ptext = _read(export_docx(ir, tmp_path / "emb.docx"))
    body = "\n".join(ptext(p) for p in root.iter(f"{W}p"))
    assert "NHAN_TRUC_TRONG_HINH" not in body
    assert ir.elements["label"].text == "NHAN_TRUC_TRONG_HINH"
