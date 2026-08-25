"""IR -> DOCX.

Ánh xạ trực tiếp từ hai tầng của IR:

    tầng logical  ->  cấp heading, thứ tự mục
    tầng physical ->  nội dung, bảng, hình, caption

Không dùng bbox: DOCX là định dạng dòng chảy. Đó cũng là lý do đường này KHÔNG
thay thế được đường PDF khi mục tiêu là giữ nguyên layout bản gốc (docs/07 §2).
"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from app.domain.ir.enums import ElementType
from app.domain.ir.inline import (
    InlineCitation,
    InlineCode,
    InlineCrossRef,
    InlineFootnoteMark,
    InlineLineBreak,
    InlineLink,
    InlineMath,
    InlineText,
)
from app.domain.ir.models import DocumentIR, Element, TableElement, TextElement

#: Element không đưa vào DOCX: Word tự quản lý header/footer và số trang, chèn
#: chúng vào thân bài sẽ thành rác giữa văn bản.
_SKIP_TYPES = frozenset(
    {ElementType.HEADER, ElementType.FOOTER, ElementType.PAGE_NUMBER, ElementType.UNKNOWN}
)

_HEADING_STYLE = {1: "Heading 1", 2: "Heading 2", 3: "Heading 3",
                  4: "Heading 4", 5: "Heading 5", 6: "Heading 6"}

#: Style đặt tên cho từng loại. Dùng style thay vì định dạng cứng để người đọc
#: sửa được toàn bộ tài liệu từ một chỗ — đó là điểm mạnh của DOCX so với PDF.
_TYPE_STYLE: dict[ElementType, str] = {
    ElementType.TITLE: "Title",
    ElementType.CAPTION: "Caption",
    ElementType.QUOTE: "Quote",
    ElementType.LIST_ITEM: "List Paragraph",
    ElementType.ABSTRACT: "Intense Quote",
    ElementType.PARAGRAPH: "Body Text",
    ElementType.REFERENCE_ENTRY: "Body Text",
    ElementType.FOOTNOTE: "Footnote Text",
}

FOOTNOTES_HEADING = "Footnotes"


class DocxExporter:
    """Sinh DOCX từ DocumentIR (đã dịch hoặc chưa)."""

    name = "docx"

    def __init__(self, *, include_equation_images: bool = True):
        self._include_equation_images = include_equation_images

    def export(self, ir: DocumentIR, output_path: str | Path) -> Path:
        try:
            import docx
            from docx.enum.text import WD_ALIGN_PARAGRAPH
        except ImportError as e:  # pragma: no cover
            raise RuntimeError(
                "Cần python-docx để xuất DOCX: pip install python-docx"
            ) from e

        doc = docx.Document()
        self._set_core_properties(doc, ir)

        # Footnote gom lại, phát ở cuối tài liệu.
        #
        # Trong PDF chúng gắn với ĐÁY MỘT TRANG cụ thể. DOCX là định dạng dòng
        # chảy: ranh giới trang sẽ khác hẳn sau khi reflow, nên giữ nguyên vị trí
        # cũ có nghĩa là chèn chú thích vào giữa thân bài. Dồn xuống cuối là cách
        # xử lý đúng của tài liệu reflow (endnote).
        #
        # (Footnote THẬT của Word cần thêm part footnotes.xml — python-docx không
        # có API cho việc đó. Ghi chú lại như một hướng nâng cấp.)
        footnotes: list[TextElement] = []

        for el in ir.in_reading_order():
            if el.type in _SKIP_TYPES:
                continue
            if el.type is ElementType.FOOTNOTE and isinstance(el, TextElement):
                footnotes.append(el)
                continue
            if isinstance(el, TableElement):
                self._add_table(doc, el)
            elif el.type is ElementType.EQUATION:
                self._add_equation(doc, el)
            elif el.type is ElementType.FIGURE:
                self._add_figure(doc, ir, el)
            elif isinstance(el, TextElement):
                self._add_text(doc, el, WD_ALIGN_PARAGRAPH)

        if footnotes:
            self._add_footnotes(doc, footnotes)

        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        doc.save(str(out))
        return out

    # -- từng loại element ------------------------------------------------- #

    def _set_core_properties(self, doc, ir: DocumentIR) -> None:
        props = doc.core_properties
        props.title = ir.meta.title or Path(ir.meta.source_filename).stem
        if ir.meta.authors:
            props.author = "; ".join(ir.meta.authors)
        props.comments = (
            f"Sinh từ Document IR v{ir.ir_version}"
            + (f", dịch sang {ir.target_lang}" if ir.target_lang else "")
        )

    def _add_footnotes(self, doc, footnotes: list) -> None:
        doc.add_page_break()
        try:
            doc.add_paragraph(FOOTNOTES_HEADING, style="Heading 1")
        except KeyError:
            doc.add_paragraph(FOOTNOTES_HEADING)
        for fn in footnotes:
            try:
                para = doc.add_paragraph(style="Footnote Text")
            except KeyError:
                para = doc.add_paragraph()
            self._write_runs(para, fn.content)

    def _add_text(self, doc, el: TextElement, align_enum) -> None:
        if el.type is ElementType.HEADING:
            style = _HEADING_STYLE.get(el.level or 1, "Heading 1")
        else:
            style = _TYPE_STYLE.get(el.type)

        try:
            para = doc.add_paragraph(style=style) if style else doc.add_paragraph()
        except KeyError:
            # Style không có trong template mặc định của python-docx
            para = doc.add_paragraph()

        if el.type in (ElementType.TITLE, ElementType.AUTHOR, ElementType.AFFILIATION):
            para.alignment = align_enum.CENTER

        self._write_runs(para, el.content, monospace=el.type is ElementType.CODE_BLOCK)

    def _write_runs(self, para, content, *, monospace: bool = False) -> None:
        """Ghi inline stream thành run của Word, giữ đậm/nghiêng và nội dung
        được bảo vệ."""
        for item in content:
            match item:
                case InlineText() | InlineLink():
                    run = para.add_run(item.text)
                    st = getattr(item, "style", None)
                    if st is not None:
                        run.bold = bool(st.bold)
                        run.italic = bool(st.italic)
                    if monospace:
                        run.font.name = "Consolas"
                case InlineMath():
                    # Không có OMML: viết lại LaTeX dưới dạng text nghiêng và
                    # KHÔNG dịch. Đây đúng chỗ Solid Converter làm hỏng — nó bẹp
                    # công thức ra text vỡ; giữ nguyên LaTeX ít nhất là ĐÚNG.
                    run = para.add_run(item.latex or item.source_glyphs or "")
                    run.italic = True
                case InlineCode():
                    run = para.add_run(item.text)
                    run.font.name = "Consolas"
                case InlineCitation() | InlineCrossRef():
                    para.add_run(item.raw)
                case InlineFootnoteMark():
                    run = para.add_run(item.marker)
                    run.font.superscript = True
                case InlineLineBreak():
                    para.add_run().add_break()

    def _add_table(self, doc, el: TableElement) -> None:
        if el.n_rows <= 0 or el.n_cols <= 0:
            return
        table = doc.add_table(rows=el.n_rows, cols=el.n_cols)
        try:
            table.style = "Table Grid"
        except KeyError:
            pass

        for cell in el.cells:
            if cell.row >= el.n_rows or cell.col >= el.n_cols:
                continue
            target = table.cell(cell.row, cell.col)

            # colspan/rowspan: Word gộp ô bằng merge
            r2 = min(cell.row + cell.rowspan - 1, el.n_rows - 1)
            c2 = min(cell.col + cell.colspan - 1, el.n_cols - 1)
            if (r2, c2) != (cell.row, cell.col):
                try:
                    target = target.merge(table.cell(r2, c2))
                except Exception:  # noqa: BLE001 — merge chồng nhau: bỏ qua, giữ nội dung
                    pass

            para = target.paragraphs[0]
            self._write_runs(para, cell.content)
            if cell.is_header:
                for run in para.runs:
                    run.bold = True

    def _add_equation(self, doc, el) -> None:
        latex = getattr(el, "latex", None) or getattr(el, "source_glyphs", None)
        if latex:
            para = doc.add_paragraph()
            run = para.add_run(latex)
            run.italic = True
            if getattr(el, "number", None):
                para.add_run(f"    ({el.number})")
            return
        if self._include_equation_images and getattr(el, "image_asset_id", None):
            doc.add_paragraph(f"[công thức: {el.image_asset_id}]")

    def _add_figure(self, doc, ir: DocumentIR, el) -> None:
        asset = ir.assets.get(getattr(el, "asset_id", "") or "")
        placed = False
        if asset and asset.uri and Path(asset.uri).is_file():
            try:
                doc.add_picture(asset.uri)
                placed = True
            except Exception:  # noqa: BLE001 — ảnh hỏng không được làm chết cả file
                placed = False
        if not placed:
            doc.add_paragraph(f"[hình: {getattr(el, 'asset_id', el.id)}]")


def export_docx(ir: DocumentIR, output_path: str | Path) -> Path:
    return DocxExporter().export(ir, output_path)
