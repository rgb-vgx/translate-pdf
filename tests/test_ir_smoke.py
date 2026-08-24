"""Smoke test cho Document IR.

Chạy: python -m pytest tests/ -q   (hoặc python tests/test_ir_smoke.py)

Ba thứ được kiểm chứng ở đây là ba bất biến đắt nhất nếu vỡ trong production:
    - round-trip JSON không mất thông tin (ir.json là artifact lưu vĩnh viễn)
    - reading_order duy nhất
    - TranslatedIR có cùng bộ xương với DocumentIR
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app.domain.ir import (  # noqa: E402
    BBox,
    DocumentIR,
    DocumentMeta,
    DocumentProfile,
    ElementType,
    InlineCitation,
    InlineMath,
    InlineText,
    LayoutHints,
    LogicalNode,
    LogicalType,
    Margins,
    PageIR,
    ParserTier,
    PrimaryClass,
    Size,
    SourceRef,
    TableCell,
    TableElement,
    TextElement,
    TextStyle,
)


def _native(order: int = 0) -> SourceRef:
    return SourceRef(tier=ParserTier.NATIVE, parser="pymupdf", version="1.24.9", raw_ids=[str(order)])


def make_doc() -> DocumentIR:
    para = TextElement(
        id="p3_par_12",
        type=ElementType.PARAGRAPH,
        page=3,
        bbox=BBox(x0=108.0, y0=180.4, x1=504.0, y1=250.1),
        reading_order=12,
        content=[
            InlineText(text="The model computes "),
            InlineMath(
                latex=r"D = \{d_1,\dots,d_M\}",
                display=False,
                bbox=BBox(x0=214.2, y0=181.0, x1=288.7, y1=192.3),
                confidence=0.91,
            ),
            InlineText(text=" using "),
            InlineText(text="RAG", style=TextStyle(bold=True)),
            InlineCitation(raw="[12]", keys=["ref_12"]),
            InlineText(text="."),
        ],
        style=TextStyle(font_family="NimbusRomNo9L-Regu", size=10.0, line_height=12.0),
        layout_hints=LayoutHints(line_height=12.0, indent_first=15.0, is_justified=True, space_below=6.2),
        confidence=0.98,
        source_ref=_native(12),
    )
    heading = TextElement(
        id="p3_head_2",
        type=ElementType.HEADING,
        page=3,
        bbox=BBox(x0=108.0, y0=160.0, x1=504.0, y1=175.0),
        reading_order=11,
        level=2,
        content=[InlineText(text="3.1 Encoder")],
        source_ref=_native(11),
    )
    table = TableElement(
        id="p3_tbl_1",
        page=3,
        bbox=BBox(x0=108.0, y0=300.0, x1=504.0, y1=400.0),
        reading_order=13,
        n_rows=2,
        n_cols=2,
        header_rows=1,
        cells=[
            TableCell(id="c00", row=0, col=0, is_header=True, bbox=BBox(x0=108, y0=300, x1=306, y1=330),
                      content=[InlineText(text="Model")]),
            TableCell(id="c01", row=0, col=1, is_header=True, bbox=BBox(x0=306, y0=300, x1=504, y1=330),
                      content=[InlineText(text="BLEU")]),
            TableCell(id="c10", row=1, col=0, bbox=BBox(x0=108, y0=330, x1=306, y1=360),
                      content=[InlineText(text="Baseline")]),
            TableCell(id="c11", row=1, col=1, bbox=BBox(x0=306, y0=330, x1=504, y1=360),
                      content=[InlineText(text="27.3")]),
        ],
        source_ref=SourceRef(tier=ParserTier.SPECIALIST, parser="slanet", model_name="SLANet++"),
    )
    page = PageIR(
        number=3,
        size=Size(width=612, height=792),
        margins=Margins(left=108, right=108, top=72, bottom=72),
        element_ids=[heading.id, para.id, table.id],
    )
    root = LogicalNode(
        id="root",
        type=LogicalType.DOCUMENT,
        children=[
            LogicalNode(
                id="sec_3", type=LogicalType.SECTION, level=1, title="3 Method",
                children=[
                    LogicalNode(id="sec_3_1", type=LogicalType.SECTION, level=2,
                                title="3.1 Encoder", element_refs=["p3_head_2", "p3_par_12"]),
                ],
            )
        ],
    )
    return DocumentIR(
        meta=DocumentMeta(source_filename="paper.pdf", n_pages=11, lang_detected="en"),
        profile=DocumentProfile(primary=PrimaryClass.ACADEMIC_PDF, latex_origin=0.94,
                                academic_score=0.85, has_equations=True, has_tables=True),
        pages=[page],
        elements={heading.id: heading, para.id: para, table.id: table},
        logical_root=root,
    )


def test_build_and_query() -> None:
    doc = make_doc()
    assert [e.id for e in doc.in_reading_order()] == ["p3_head_2", "p3_par_12", "p3_tbl_1"]
    assert doc.elements["p3_par_12"].text == "The model computes D = \\{d_1,\\dots,d_M\\} using RAG[12]."
    assert doc.logical_path("p3_par_12") == ["3 Method", "3.1 Encoder"]


def test_confidence_capped_by_tier() -> None:
    """Element từ tier thấp không bao giờ được mang confidence 1.0."""
    doc = make_doc()
    assert doc.elements["p3_tbl_1"].confidence == pytest.approx(0.95)  # trần của SPECIALIST


def test_json_roundtrip_is_lossless() -> None:
    doc = make_doc()
    payload = doc.model_dump(mode="json")
    again = DocumentIR.model_validate(payload)
    assert again.model_dump(mode="json") == payload


def test_duplicate_reading_order_rejected() -> None:
    doc = make_doc()
    data = doc.model_dump(mode="json")
    data["elements"]["p3_tbl_1"]["reading_order"] = 12  # đụng với paragraph
    with pytest.raises(ValueError, match="reading_order trùng lặp"):
        DocumentIR.model_validate(data)


def test_table_cell_overlap_rejected() -> None:
    doc = make_doc()
    data = doc.model_dump(mode="json")
    data["elements"]["p3_tbl_1"]["cells"][3]["col"] = 0  # c11 đè lên c10
    with pytest.raises(ValueError, match="ô chồng nhau"):
        DocumentIR.model_validate(data)


def test_translated_ir_must_keep_skeleton() -> None:
    """Bất biến I1 — lỗi tệ nhất của hệ thống trở thành exception."""
    src = make_doc()
    data = src.model_dump(mode="json")
    del data["elements"]["p3_par_12"]
    data["pages"][0]["element_ids"].remove("p3_par_12")
    data["logical_root"]["children"][0]["children"][0]["element_refs"].remove("p3_par_12")
    dropped = DocumentIR.model_validate(data)
    with pytest.raises(ValueError, match="thiếu 1 element"):
        src.assert_same_skeleton(dropped)


def test_bbox_geometry() -> None:
    a = BBox(x0=0, y0=0, x1=10, y1=10)
    b = BBox(x0=5, y0=5, x1=15, y1=15)
    assert a.iou(b) == pytest.approx(25 / 175)
    assert a.contains_ratio(BBox(x0=0, y0=0, x1=5, y1=10)) == pytest.approx(1.0)
    assert a.vertical_gap(BBox(x0=0, y0=20, x1=10, y1=30)) == pytest.approx(10.0)
    assert a.horizontal_overlap(b) == pytest.approx(0.5)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
