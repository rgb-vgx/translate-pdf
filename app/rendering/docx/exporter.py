"""IR -> DOCX.

Ánh xạ trực tiếp từ hai tầng của IR:

    tầng logical  ->  cấp heading, thứ tự mục
    tầng physical ->  nội dung, bảng, hình, caption

Không dùng bbox: DOCX là định dạng dòng chảy. Đó cũng là lý do đường này KHÔNG
thay thế được đường PDF khi mục tiêu là giữ nguyên layout bản gốc (docs/07 §2).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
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
from app.domain.ir.enums import IssueCode, Severity
from app.domain.ir.models import DocumentIR, Element, Issue, TableElement, TextElement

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

#: Ánh xạ họ font của PDF sang font Word THẬT SỰ CÓ trên máy người đọc.
#:
#: Không chép thẳng tên trong PDF được. Phần lớn là tên nội bộ của bộ chữ LaTeX
#: — SFRM1000, NimbusRomNo9L-Regu, LinLibertineT — và máy nào cũng không có
#: chúng, nên Word tự thay bằng một font tuỳ ý, thường tệ hơn hẳn một lựa chọn
#: có cân nhắc.
#:
#: Nói rõ giới hạn: bản Word KHÔNG dùng đúng font của bản PDF, và không thể.
#: Thứ giữ được là CỠ CHỮ, độ đậm/nghiêng, và đúng chất serif/sans/mono — ba
#: thứ chi phối hình thức trang giấy nhiều hơn danh tính chính xác của font.
_FONT_FAMILY_MAP: tuple[tuple[str, str], ...] = (
    ("nimbusrom", "Times New Roman"),
    ("timesnewroman", "Times New Roman"),
    ("times", "Times New Roman"),
    ("linlibertine", "Times New Roman"),
    ("libertine", "Times New Roman"),
    ("texgyrepagella", "Palatino Linotype"),
    ("palatino", "Palatino Linotype"),
    ("texgyretermes", "Times New Roman"),
    # Computer Modern và các biến thể của nó (CMR/CMMI/CMSY/SFRM/SFTI/SFBX...).
    ("cm", "Times New Roman"),
    ("sf", "Times New Roman"),
    ("nimbussan", "Arial"),
    ("helvetica", "Arial"),
    ("arial", "Arial"),
    ("calibri", "Calibri"),
    ("cambria", "Cambria"),
    ("georgia", "Georgia"),
    ("verdana", "Verdana"),
    ("tahoma", "Tahoma"),
    ("inconsolata", "Consolas"),
    ("menlo", "Consolas"),
    ("courier", "Courier New"),
    ("nimbusmon", "Courier New"),
)

FALLBACK_SERIF = "Times New Roman"
FALLBACK_MONO = "Consolas"

MIN_FONT_PT = 4.0
MAX_FONT_PT = 96.0
"""Chặn cỡ chữ vô lý. PDF hỏng có thể khai cỡ 0 hoặc hàng nghìn point, và Word
từ chối mở file khi gặp giá trị ngoài dải nó chấp nhận."""

_SUBSET_PREFIX = re.compile(r"^[A-Z]{6}\+")


def docx_font_name(raw: str | None, *, monospace: bool = False) -> str | None:
    """Tên font dùng được trong Word, suy từ tên font của PDF.

    Trả None khi không suy được gì — khi đó cứ để style của Word quyết định,
    còn hơn ép một font sai.
    """
    if monospace:
        return FALLBACK_MONO
    if not raw:
        return None

    name = _SUBSET_PREFIX.sub("", raw)          # bỏ tiền tố subset "ABCDEF+"
    name = re.split(r"[,\-]", name, 1)[0]       # bỏ hậu tố kiểu ",Bold" / "-Regu"
    key = re.sub(r"[^a-z]", "", name.lower())

    for prefix, mapped in _FONT_FAMILY_MAP:
        if key.startswith(prefix):
            return mapped
    return name or None

#: Ký tự hợp lệ trong XML 1.0. PDF là untrusted input và thường mang theo ký tự
#: điều khiển; lxml từ chối chúng và làm HỎNG TOÀN BỘ file xuất, không chỉ một
#: đoạn. Lọc ở đúng ranh giới ghi ra ngoài.
#: Dải ký tự hợp lệ của XML 1.0, dựng bằng chr() để không phải nhúng ký tự
#: điều khiển thật vào mã nguồn.
_XML_INVALID = re.compile(
    "[^"
    + chr(0x09) + chr(0x0A) + chr(0x0D)
    + chr(0x20) + "-" + chr(0xD7FF)
    + chr(0xE000) + "-" + chr(0xFFFD)
    + chr(0x10000) + "-" + chr(0x10FFFF)
    + "]"
)


def xml_safe(text: str) -> str:
    """Bỏ ký tự XML không chấp nhận được. Giữ tab/xuống dòng."""
    return _XML_INVALID.sub("", text) if text else text


class DocxExporter:
    """Sinh DOCX từ DocumentIR (đã dịch hoặc chưa)."""

    name = "docx"

    def __init__(self, *, include_equation_images: bool = True):
        self._include_equation_images = include_equation_images
        self.issues: list[Issue] = []
        self._text_frame: TextFrame | None = None

    def export(self, ir: DocumentIR, output_path: str | Path) -> Path:
        try:
            import docx
            from docx.enum.text import WD_ALIGN_PARAGRAPH
        except ImportError as e:  # pragma: no cover
            raise RuntimeError(
                "Cần python-docx để xuất DOCX: pip install python-docx"
            ) from e

        self.issues = []
        doc = docx.Document()
        self._set_core_properties(doc, ir)
        self._text_frame = _page_setup(doc, ir)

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

        # Chữ đã được nung vào ảnh hình vector (nhãn trục, chú giải). Nó vẫn nằm
        # trong IR để không mất nội dung, nhưng in lại vào Word thì vừa trùng
        # vừa rời rạc.
        in_figure = {
            eid
            for el in ir.elements.values()
            for eid in (getattr(el, "embedded_text_ids", None) or [])
        }

        for el in ir.in_reading_order():
            if el.type in _SKIP_TYPES or el.id in in_figure:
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
        props.title = xml_safe(ir.meta.title or Path(ir.meta.source_filename).stem)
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
        else:
            _apply_paragraph_layout(para, el, self._text_frame, align_enum)

        self._write_runs(para, el.content, monospace=el.type is ElementType.CODE_BLOCK)

    def _write_runs(self, para, content, *, monospace: bool = False) -> None:
        """Ghi inline stream thành run của Word, giữ đậm/nghiêng và nội dung
        được bảo vệ."""
        for item in content:
            match item:
                case InlineText() | InlineLink():
                    run = para.add_run(xml_safe(item.text))
                    _apply_run_style(run, getattr(item, "style", None), monospace=monospace)
                case InlineMath():
                    # Không có OMML: viết lại LaTeX dưới dạng text nghiêng và
                    # KHÔNG dịch. Đây đúng chỗ Solid Converter làm hỏng — nó bẹp
                    # công thức ra text vỡ; giữ nguyên LaTeX ít nhất là ĐÚNG.
                    run = para.add_run(xml_safe(item.latex or item.source_glyphs or ""))
                    run.italic = True
                case InlineCode():
                    run = para.add_run(xml_safe(item.text))
                    run.font.name = "Consolas"
                case InlineCitation() | InlineCrossRef():
                    para.add_run(xml_safe(item.raw))
                case InlineFootnoteMark():
                    run = para.add_run(xml_safe(item.marker))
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
            run = para.add_run(xml_safe(latex))
            run.italic = True
            if getattr(el, "number", None):
                para.add_run(xml_safe(f"    ({el.number})"))
            return
        if self._include_equation_images and getattr(el, "image_asset_id", None):
            doc.add_paragraph(xml_safe(f"[công thức: {el.image_asset_id}]"))

    def _add_figure(self, doc, ir: DocumentIR, el) -> None:
        asset = ir.assets.get(getattr(el, "asset_id", "") or "")
        reason = ""
        if not asset or not asset.uri:
            reason = "không có asset"
        elif not Path(asset.uri).is_file():
            reason = f"thiếu file {asset.uri}"
        else:
            try:
                doc.add_picture(asset.uri)
                return
            except Exception as e:  # noqa: BLE001 — ảnh hỏng không làm chết cả file
                reason = f"{type(e).__name__}: {e}"

        # Không nhúng được thì để lại chỗ trống CÓ TÊN và ghi Issue. Im lặng bỏ
        # qua sẽ cho ra một bản Word thiếu hình mà không ai biết (P6).
        doc.add_paragraph(xml_safe(f"[hình không nhúng được: {getattr(el, 'asset_id', el.id)}]"))
        self.issues.append(
            Issue(
                code=IssueCode.FIGURE_NOT_EMBEDDED,
                severity=Severity.WARNING,
                element_id=el.id,
                message=reason,
            )
        )


@dataclass(frozen=True)
class TextFrame:
    """Khung chữ ĐO ĐƯỢC của tài liệu, tính bằng point.

    Không lấy từ PageIR.margins: giá trị ở đó là mặc định 72pt chứ không phải
    số đo thật. Lấy từ chính bao hình của nội dung, và bỏ qua header/footer/số
    trang vì chúng nằm ngoài khung chữ theo định nghĩa.
    """

    page_width: float
    page_height: float
    left: float
    right: float
    top: float
    bottom: float

    @property
    def width(self) -> float:
        return max(1.0, self.page_width - self.left - self.right)


MIN_INDENT_PT = 6.0
"""Thụt lề nhỏ hơn ngưỡng này là nhiễu đo đạc, không phải ý đồ trình bày."""

MAX_INDENT_RATIO = 0.60
"""Thụt lề vượt tỉ lệ này của khung chữ gần như luôn là lỗi gộp cột, và áp vào
sẽ đẩy đoạn văn ra khỏi trang."""

CENTER_TOLERANCE_PT = 8.0
MAX_CENTERED_WIDTH_RATIO = 0.70
"""Hai chốt cho việc nhận căn giữa, cả hai đều cố tình CHẶT.

Chi phí hai loại sai lệch nhau rất xa: nhận nhầm căn giữa làm cả một khối văn
bản xô lệch, còn bỏ sót thì đoạn đó chỉ nằm căn trái như mặc định.

Trường hợp thật buộc phải siết: một bảng hai cột KHÔNG KẺ có các dòng rộng 77%
khung chữ mà tâm chỉ lệch 13pt so với tâm trang — trùng hợp thuần tuý, vì cột
trái và cột phải tình cờ cân nhau. Với ngưỡng rộng, cả bảng bị căn giữa."""


def _page_setup(doc, ir: DocumentIR) -> TextFrame | None:
    """Đặt khổ trang và lề theo ĐÚNG bản gốc.

    Không làm thì Word dùng lề mặc định 1 inch, và mọi dòng bắt đầu ở một chỗ
    khác hẳn bản PDF — kể cả khi nội dung đã đúng hoàn toàn.
    """
    from docx.shared import Pt

    if not ir.pages:
        return None

    page = ir.pages[0]
    pw, ph = page.size.width, page.size.height

    body = [
        el.bbox
        for el in ir.elements.values()
        if el.type not in _SKIP_TYPES and el.bbox is not None and el.bbox.width > 0
    ]
    if not body:
        return None

    left = max(0.0, min(b.x0 for b in body))
    right = max(0.0, pw - max(b.x1 for b in body))
    top = max(0.0, min(b.y0 for b in body))
    bottom = max(0.0, ph - max(b.y1 for b in body))

    section = doc.sections[0]
    section.page_width = Pt(pw)
    section.page_height = Pt(ph)
    section.left_margin = Pt(left)
    section.right_margin = Pt(right)
    section.top_margin = Pt(top)
    section.bottom_margin = Pt(bottom)
    return TextFrame(pw, ph, left, right, top, bottom)


def _apply_paragraph_layout(para, el, frame: TextFrame | None, align_enum) -> None:
    """Thụt lề và căn lề, suy từ bbox của element so với khung chữ.

    DOCX là định dạng DÒNG CHẢY: không thể đặt chữ vào đúng toạ độ như PDF, và
    cũng không nên thử — đó là việc của đường render PDF. Nhưng thụt lề và căn
    lề thì DOCX diễn đạt được, và chúng chi phối phần lớn cảm giác "giống bản
    gốc" khi nhìn vào trang giấy.
    """
    from docx.shared import Pt

    if frame is None or el.bbox is None:
        return

    # Căn giữa xét theo TÂM TRANG, không theo khung chữ đo được. Khung chữ lấy
    # từ bao hình của toàn tài liệu, nên chỉ cần một element tràn lề ở đâu đó là
    # tâm khung lệch khỏi tâm trang và mọi dòng căn giữa đều trượt. Tâm trang
    # thì không phụ thuộc vào nội dung.
    width = el.bbox.x1 - el.bbox.x0
    off_center = abs((el.bbox.x0 + el.bbox.x1) / 2 - frame.page_width / 2)
    if (
        width <= MAX_CENTERED_WIDTH_RATIO * frame.width
        and off_center <= CENTER_TOLERANCE_PT
    ):
        para.alignment = align_enum.CENTER
        return

    if getattr(getattr(el, "layout_hints", None), "is_justified", False):
        para.alignment = align_enum.JUSTIFY

    body_x0, first_x0 = _indent_anchors(el)
    indent = body_x0 - frame.left
    if MIN_INDENT_PT <= indent <= MAX_INDENT_RATIO * frame.width:
        para.paragraph_format.left_indent = Pt(round(indent, 1))

    # Thụt dòng đầu, âm hay dương đều được. Mục danh sách là thụt ÂM (dấu đầu
    # dòng thò ra ngoài); đoạn văn kiểu sách là thụt dương. Bỏ qua thì cả hai
    # cùng bẹp về một mép và trang giấy mất hẳn nhịp.
    first = first_x0 - body_x0
    if abs(first) >= MIN_INDENT_PT and abs(first) <= MAX_INDENT_RATIO * frame.width:
        para.paragraph_format.first_line_indent = Pt(round(first, 1))


def _indent_anchors(el) -> tuple[float, float]:
    """Trả (mép trái của THÂN đoạn, mép trái của DÒNG ĐẦU).

    Hai giá trị này khác nhau đúng ở chỗ tạo nên thụt dòng đầu. Lấy mép trái
    của thân từ các dòng SAU dòng đầu; đoạn một dòng thì hai giá trị bằng nhau.
    """
    lines = getattr(getattr(el, "layout_hints", None), "lines", None) or []
    xs = [ln.bbox.x0 for ln in lines if ln.bbox is not None]
    if len(xs) < 2:
        return el.bbox.x0, el.bbox.x0
    return min(xs[1:]), xs[0]


def _apply_run_style(run, style, *, monospace: bool = False) -> None:
    """Chép font, cỡ chữ, đậm/nghiêng từ IR sang run của Word.

    Không làm việc này thì MỌI chữ rơi về mặc định của template Word (Calibri
    11pt), bất kể bản gốc dùng gì. Trên một văn bản Times New Roman 14pt, đó là
    khác biệt thấy ngay từ dòng đầu — và là lý do bản Word "không giống bản PDF"
    dù không thiếu chữ nào.
    """
    # Import trong hàm: python-docx là phụ thuộc TUỲ CHỌN (extra "docx"), và
    # module này được import gián tiếp bởi worker. Đưa lên cấp module thì cài
    # thiếu extra là gãy ngay lúc import, thay vì gãy với thông báo rõ ràng lúc
    # thật sự xuất DOCX.
    from docx.oxml.ns import qn
    from docx.shared import Pt

    if style is None:
        if monospace:
            run.font.name = FALLBACK_MONO
        return

    run.bold = bool(style.bold)
    run.italic = bool(style.italic)
    if getattr(style, "underline", False):
        run.underline = True

    name = docx_font_name(
        getattr(style, "raw_font_name", None) or getattr(style, "font_family", None),
        monospace=monospace or bool(getattr(style, "monospace", False)),
    )
    if name:
        run.font.name = name
        # Word tra font cho chữ không-Latin qua một thuộc tính RIÊNG (eastAsia).
        # Bỏ qua nó thì tiếng Việt có dấu bị đẩy sang font thay thế và trông
        # lệch hẳn so với phần chữ Latin liền kề trong cùng một dòng.
        run.font.element.rPr.rFonts.set(qn("w:eastAsia"), name)

    size = getattr(style, "size", None)
    if size and MIN_FONT_PT <= size <= MAX_FONT_PT:
        run.font.size = Pt(round(size, 1))


def export_docx(ir: DocumentIR, output_path: str | Path) -> Path:
    return DocxExporter().export(ir, output_path)
