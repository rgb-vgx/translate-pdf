"""IR Builder — biến RawExtraction + reading order thành DocumentIR.

Data flow:
  RawExtraction (blocks/ spans/ fonts)
    → LayoutBlock[] (reading_order module)
    → order_page() → blocks có band_index, column_index
    → _classify_block() → ElementType
    → Element[] (TextElement, FigureElement, TableElement...)
    → PageIR[] + DocumentMeta + DocumentProfile
    → DocumentIR

Element classification:
  - Dùng heuristics: font size, position, text pattern, bold/italic
  - Dùng font info để phát hiện equation (math fonts)
  - Dùng pattern matching: "Abstract", "Figure 1", "Table 2", numbered headings
  - HEADER/FOOTER từ marginalia detection
"""

from __future__ import annotations

import re
from typing import Sequence

from app.domain.ir.enums import (
    Alignment,
    IssueCode,
    Severity,
    ElementType,
    PageClass,
    ParserTier,
    PrimaryClass,
    Script,
)
from app.domain.ir.geometry import BBox, Color, Margins, Point, Size
from app.domain.ir.inline import Inline, InlineText, TextStyle
from app.domain.ir.models import (
    Asset,
    DocumentIR,
    DocumentMeta,
    DocumentProfile,
    Element,
    EquationElement,
    FigureElement,
    Issue,
    LayoutHints,
    LineBox,
    PageIR,
    SourceRef,
    TextElement,
)
from app.domain.ports import RawExtraction
from app.parsers.spans import (
    document_vocabulary,
    join_lines as _join_lines_shared,
    spans_to_multiline_content,
)
from app.parsers.pdf.tables import build_table_element
from app.layout.reading_order import (
    LayoutBlock,
    LineBlock,
    detect_columns,
    detect_marginalia,
    is_list_item,
    merge_lines_into_paragraphs,
    order_page,
)

# --------------------------------------------------------------------------- #
# Heuristics thresholds — cần calibrate trên golden corpus
# --------------------------------------------------------------------------- #

# Title detection
TITLE_MIN_FONT_RATIO = 1.35
"""Title phải có font size >= tỷ lệ này so với body text."""
TITLE_MAX_LINES = 3
"""Title thường 1-3 dòng."""

# Heading detection
HEADING_NUMBERED_RE = re.compile(r"^\s*(?:\d+(?:\.\d+)*|[A-Z])\s*\.?$")
"""Số mục đứng MỘT MÌNH: '1', '1.1', 'A.'.

Chỉ còn đúng khi PDF vẽ số và tiêu đề thành hai dòng riêng. Với text đã gộp
fragment thì dùng HEADING_TITLED_RE."""

HEADING_TITLED_RE = re.compile(r"^\s*(\d+(?:\.\d+)*|[A-Z](?:\.\d+)*)\.?\s+(\S.*)$")
"""Số mục ĐI KÈM tiêu đề: '1 Introduction', '3.2 Attention', 'A.1 Proof'.

Đây là dạng thật sau khi các fragment của một dòng được gộp lại. Bản trước dựa
vào việc PyMuPDF cắt '1' và 'Introduction' thành hai fragment rồi khớp
HEADING_NUMBERED_RE với fragment đầu — tức là dựa vào một ARTEFACT của trình
trích xuất. Sửa chỗ gộp fragment làm mất luôn tín hiệu đó, nên nhận diện phải
đứng trên chính nội dung."""
HEADING_ROMAN_RE = re.compile(r"^\s*(?:I{1,3}|IV|V|VI{1,3}|IX|X{1,3})\.\s+")

HEADING_MIN_FONT_RATIO = 0.98
"""Heading phải có cỡ chữ ít nhất bằng thân bài."""

ABSTRACT_RE = re.compile(r"^\s*(A[bB][sS][tT][rR][aA][cC][tT])\s*")
KEYWORDS_RE = re.compile(r"^\s*[Kk]eywords?\s*:?\s*")
REFERENCE_RE = re.compile(r"^\s*(R[eE][fF][eE][rR][eE][nN][cC][eE][sS])\s*$")
APPENDIX_RE = re.compile(r"^\s*[Aa]ppendix\s")
#: Caption thật LUÔN có dấu phân cách sau số: "Figure 1:", "Table 3 —".
#:
#: Hai lỗi của bản trước, đều lộ ra trên bài NIPS 2017:
#:   - `[Ff][iI][gG]\.?\s*\d+` KHÔNG khớp "Figure 1" (sau "Fig" là "u" chứ
#:     không phải số hay dấu chấm) -> mọi caption hình bị bỏ sót.
#:   - `Table\s*\d+` khớp cả câu thân bài "Table 2 summarizes our results..."
#:     -> đoạn văn bị gán nhầm thành caption.
_CAPTION_TAIL = r"\s*\d+(?:\.\d+)?\s*[:.–—-]"
FIGURE_CAPTION_RE = re.compile(rf"^\s*(?:Fig(?:ure)?)\.?{_CAPTION_TAIL}", re.I)
TABLE_CAPTION_RE = re.compile(rf"^\s*(?:Table|Bảng){_CAPTION_TAIL}", re.I)

#: Có nhà xuất bản KHÔNG dùng dấu phân cách: "Figure 1 ReWorld follows camera
#: intents". Mẫu này một mình quá rộng — nó khớp luôn câu thân bài "Table 2
#: summarizes our results" — nên chỉ dùng kèm HAI chốt:
#:
#:   - sau số phải là chữ HOA hoặc "(", tức chỗ bắt đầu một câu mới;
#:   - cỡ chữ phải NHỎ HƠN thân bài.
#:
#: Chốt thứ hai mới là chốt thật: hầu hết nhà xuất bản đặt caption nhỏ hơn thân
#: bài, còn câu thân bài nhắc đến bảng thì đương nhiên cùng cỡ với thân bài.
_CAPTION_TAIL_BARE = r"\s+\d+(?:\.\d+)?\s+(?=[A-Z(])"
FIGURE_CAPTION_BARE_RE = re.compile(rf"^\s*(?:Fig(?:ure)?)\.?{_CAPTION_TAIL_BARE}")
TABLE_CAPTION_BARE_RE = re.compile(rf"^\s*(?:Table|Bảng){_CAPTION_TAIL_BARE}")

CAPTION_MAX_FONT_RATIO = 0.97
"""Caption không dấu phân cách chỉ được nhận khi cỡ chữ dưới ngưỡng này so với
thân bài."""


def looks_like_caption(text: str, font_size: float, body_font_size: float) -> bool:
    """Block này là caption của hình/bảng?

    Dùng chung cho mọi nhánh phân loại — hai định nghĩa lệch nhau sẽ cho ra
    caption được nhận ở chỗ này và bị bỏ ở chỗ kia.
    """
    if FIGURE_CAPTION_RE.match(text) or TABLE_CAPTION_RE.match(text):
        return True
    # Chưa biết cỡ thân bài thì KHÔNG đoán: mẫu không dấu phân cách một mình
    # quá rộng, và đoán sai ở đây biến câu thân bài thành caption.
    if body_font_size <= 0 or font_size > body_font_size * CAPTION_MAX_FONT_RATIO:
        return False
    return bool(FIGURE_CAPTION_BARE_RE.match(text) or TABLE_CAPTION_BARE_RE.match(text))
EQUATION_NUMBER_RE = re.compile(r"\(\s*\d+(?:\.\d+)*\s*\)\s*$")
AUTHOR_AFFIL_RE = re.compile(r"[@]|(?:University|Institute|Laboratory|Inc\.|Corp\.|Ltd\.)")

#: Dấu mở đầu chú thích chân trang: ký hiệu quy ước hoặc số mũ.
FOOTNOTE_MARKER_RE = re.compile(r"^\s*[∗*†‡§¶‖#]|^\s*\d{1,2}\s+[A-Z]")
FOOTNOTE_MIN_REL_Y = 0.70
"""Footnote nằm ở phần dưới trang."""
FOOTNOTE_MAX_FONT_RATIO = 0.95
"""Footnote luôn nhỏ hơn cỡ chữ thân bài."""

MATH_FONT_NAMES = frozenset({
    "cmmi", "cmsy", "cmex", "msam", "msbm", "eusm", "eufm",
    "latinmodernmath", "stixgeneral", "xitsmath",
})
MONO_FONT_HINTS = frozenset({
    "courier", "consolas", "menlo", "monaco", "mono", "notomono",
    "lmmono", "cmtt",
})

# Element type assignments for marginalia
_MARGINALIA_LABELS: dict[str, ElementType] = {
    "page_number": ElementType.PAGE_NUMBER,
    "header": ElementType.HEADER,
    "footer": ElementType.FOOTER,
}


def _pymupdf_flags_to_textstyle(span: dict) -> TextStyle:
    return TextStyle(
        font_family=span.get("font", ""),
        raw_font_name=span.get("font", ""),
        size=span.get("size", 10.0),
        bold=span.get("bold", False),
        italic=span.get("italic", False),
        monospace=span.get("mono", False),
    )


def _classify_block_kind(
    text: str,
    font_name: str,
    font_size: float,
    is_bold: bool,
    is_italic: bool,
    is_mono: bool,
    block_bbox: BBox,
    page_center: float,
    page_top: float,
    page_bottom: float,
    *,
    body_font_size: float,
    is_marginal: bool,
    block_index: int,
    heading_candidates: list[int],
    block_data: dict,
) -> tuple[ElementType, int | None, str | None]:
    """Phân loại block thành ElementType.

    Args:
        block_data: dict block gốc từ PyMuPDF (có spans, lines...)

    Returns:
        (ElementType, level, language) — level chỉ có nghĩa với HEADING.
    """
    text_stripped = text.strip()
    if not text_stripped:
        return ElementType.UNKNOWN, None, None

    # ---------------------------------------------------------------
    # 1. Marginalia (header/footer/page_number)
    # ---------------------------------------------------------------
    if is_marginal:
        rel_y = block_bbox.cy / (page_bottom or 1)
        if font_size <= 12 and len(text_stripped) < 30:
            # Page number detection
            if re.match(r"^\d+$", text_stripped):
                return ElementType.PAGE_NUMBER, None, None
            # Header/footer — short text at page edges
            if rel_y < 0.10:
                return ElementType.HEADER, None, None
            if rel_y > 0.90:
                return ElementType.FOOTER, None, None

    # ---------------------------------------------------------------
    # 2. Equation (inline/display math via font detection)
    # ---------------------------------------------------------------
    low_font = font_name.lower()
    for mf in MATH_FONT_NAMES:
        if mf in low_font:
            return ElementType.EQUATION, None, None

    # Display equation: isolated line with equation number
    if is_italic and EQUATION_NUMBER_RE.search(text_stripped):
        if len(text_stripped) < 120:
            return ElementType.EQUATION, None, None

    # ---------------------------------------------------------------
    # 3. Title
    # ---------------------------------------------------------------
    if body_font_size > 0 and font_size >= body_font_size * TITLE_MIN_FONT_RATIO:
        # Title is usually at the top of first page, centered
        rel_center = abs(block_bbox.cx - page_center) / (page_center or 1)
        if rel_center < 0.30 and block_bbox.y0 < page_top + page_bottom * 0.35:
            return ElementType.TITLE, None, None

    # ---------------------------------------------------------------
    # 4. Abstract
    # ---------------------------------------------------------------
    if ABSTRACT_RE.match(text_stripped):
        return ElementType.ABSTRACT, None, None

    # ---------------------------------------------------------------
    # 5. Keywords
    # ---------------------------------------------------------------
    if KEYWORDS_RE.match(text_stripped):
        return ElementType.KEYWORDS, None, None

    # ---------------------------------------------------------------
    # 6. Author/Affiliation (detect by email, university patterns)
    # ---------------------------------------------------------------
    if AUTHOR_AFFIL_RE.search(text_stripped) and font_size < body_font_size * 1.2:
        if "@" in text_stripped or "University" in text_stripped:
            return ElementType.AUTHOR, None, None

    # ---------------------------------------------------------------
    # 7. Code block
    # ---------------------------------------------------------------
    if is_mono:
        for mh in MONO_FONT_HINTS:
            if mh in low_font:
                return ElementType.CODE_BLOCK, None, None

    # ---------------------------------------------------------------
    # 8. Figure/Table caption
    # ---------------------------------------------------------------
    if looks_like_caption(text_stripped, font_size, body_font_size):
        return ElementType.CAPTION, None, None

    # ---------------------------------------------------------------
    # 9. Heading (numbered or font-size based)
    # ---------------------------------------------------------------
    if HEADING_NUMBERED_RE.match(text_stripped) or HEADING_ROMAN_RE.match(text_stripped):
        level = _infer_heading_level(text_stripped, font_size, body_font_size)
        return ElementType.HEADING, level, None

    # Short line with larger/bold font -> heading candidate
    if is_bold and len(text_stripped) < 80:
        if font_size > body_font_size * 1.15:
            level = _infer_heading_level(text_stripped, font_size, body_font_size)
            return ElementType.HEADING, level, None

    # ---------------------------------------------------------------
    # 10. References section
    # ---------------------------------------------------------------
    if REFERENCE_RE.match(text_stripped):
        return ElementType.REFERENCE_ENTRY, None, None

    # ---------------------------------------------------------------
    # 11. Paragraph (default)
    # ---------------------------------------------------------------
    return ElementType.PARAGRAPH, None, None


HEADING_MAX_NUMERIC_TOKEN_RATIO = 0.30


def _looks_like_section_title(title: str) -> bool:
    """Phần sau số mục có giống tiêu đề mục không?

    Cần chốt này vì hàng dữ liệu của bảng cũng khớp "số + khoảng trắng + chữ":

        "1 512 512 5.29 24.94 128 128 5.00 25.5 ..."      <- hàng số liệu Bảng 3
        "N dmodel dff h dk dv Pdrop train PPL BLEU"       <- hàng tiêu đề bảng

    Hai dấu hiệu phân biệt, đều rẻ:
      - tiêu đề mục viết hoa chữ đầu theo quy ước ("Introduction", "Attention")
      - tiêu đề mục hầu như không có token thuần số
    """
    t = title.strip()
    if not t or not t[0].isupper():
        return False
    tokens = t.split()
    if not tokens:
        return False
    numeric = sum(1 for tok in tokens if re.fullmatch(r"[\d.,%+-]+", tok))
    return numeric / len(tokens) <= HEADING_MAX_NUMERIC_TOKEN_RATIO


RUNIN_MIN_REST_CHARS = 60
"""Phần còn lại phải đủ dài mới coi là đoạn văn chạy liền, không phải tiêu đề dài."""

RUNIN_HEAD_MAX_CHARS = 90


def _spans_bbox(spans: list[dict]) -> BBox:
    xs = [s["bbox"] for s in spans]
    return BBox(
        x0=min(b[0] for b in xs), y0=min(b[1] for b in xs),
        x1=max(b[2] for b in xs), y1=max(b[3] for b in xs),
    )


def _split_heading_lines(
    lines: list[LineBlock], line_spans: dict[str, list[dict]]
) -> list[list[LineBlock]]:
    """Chia các dòng của một block heading thành từng tiêu đề riêng.

    Mỗi dòng bắt đầu bằng số mục mở một tiêu đề mới; dòng không có số là phần
    nối tiếp của tiêu đề phía trên (tiêu đề dài xuống dòng).
    """
    groups: list[list[LineBlock]] = []
    for ln in lines:
        text = ln.text.strip()
        starts_new = bool(HEADING_TITLED_RE.match(text) or HEADING_NUMBERED_RE.match(text))
        if starts_new or not groups:
            groups.append([ln])
        else:
            groups[-1].append(ln)
    return groups


def _split_runin_heading(
    spans: list[dict], body_font_size: float
) -> tuple[list[dict] | None, list[dict] | None]:
    """Tách tiêu đề chạy liền khỏi đoạn văn theo thay đổi KIỂU CHỮ.

    Tiêu đề run-in luôn đậm hoặc lớn hơn; câu tiếp theo thì không. Điểm chuyển
    kiểu chữ chính là ranh giới. Chỉ tách khi phần đầu trông như tiêu đề mục và
    phần sau đủ dài để là một đoạn văn thật.
    """
    if len(spans) < 2 or body_font_size <= 0:
        return None, None

    def is_head(sp: dict) -> bool:
        return bool(sp.get("bold")) or float(sp.get("size", 0) or 0) >= body_font_size * 1.08

    if not is_head(spans[0]):
        return None, None

    cut = 0
    for i, sp in enumerate(spans):
        if is_head(sp) or not sp.get("text", "").strip():
            cut = i + 1
        else:
            break
    if cut == 0 or cut >= len(spans):
        return None, None

    head, rest = spans[:cut], spans[cut:]
    head_text = _spans_text(head).strip()
    rest_text = _spans_text(rest).strip()
    if len(head_text) > RUNIN_HEAD_MAX_CHARS or len(rest_text) < RUNIN_MIN_REST_CHARS:
        return None, None

    # CHỈ tách khi phần đầu có ĐÁNH SỐ MỤC.
    #
    # Bản đầu còn chấp nhận "viết hoa chữ đầu, không kết thúc bằng dấu câu" —
    # điều kiện đó bắt luôn mọi đoạn mở đầu bằng cụm in đậm ("Setup. We train
    # the model...", "Note that ..."), làm precision tụt từ 1.00 xuống 0.82.
    # Đánh số là dấu hiệu chắc chắn và vẫn bắt được toàn bộ heading run-in thật.
    numbered = HEADING_TITLED_RE.match(head_text)
    if not (numbered and _looks_like_section_title(numbered.group(2))):
        return None, None
    return head, rest


def _infer_heading_level(text: str, font_size: float, body_font_size: float) -> int:
    """Suy ra heading level từ numbering pattern và font size.

    "1." or "1" -> level 1
    "1.1" -> level 2
    "1.1.1" -> level 3
    "A." -> level 1
    """
    # Numbering là tín hiệu MẠNH NHẤT, ưu tiên hơn cỡ chữ: nhiều template LaTeX
    # dùng cùng cỡ chữ cho \section và \subsection, chỉ khác đậm/nhạt.
    m = HEADING_NUMBERED_RE.match(text)
    if m:
        num_part = m.group(0).strip().rstrip(".")
        return min(6, len(num_part.split(".")))

    # Số La Mã luôn là mục CẤP CAO NHẤT ("I. ...", "II. ...").
    #
    # Phải xét TRƯỚC nhánh dưới, và phải xét tường minh. Nhánh dưới khớp một
    # chữ hoa đơn lẻ, nên nó nhận đúng "I.", "V.", "X." hoàn toàn do trùng hợp
    # rồi trượt "II.", "III.", "IV." xuống nhánh đoán theo cỡ chữ. Kết quả trên
    # một văn bản tiếng Việt thật: I -> cấp 1, II -> cấp 3, III -> cấp 3, tức là
    # các mục ngang hàng nhau lại nằm ở ba cấp khác nhau, và cây tài liệu sai.
    if HEADING_ROMAN_RE.match(text):
        return 1

    m = HEADING_TITLED_RE.match(text)
    if m:
        num_part = m.group(1).strip().rstrip(".")
        return min(6, len(num_part.split(".")))

    # Fallback: font size ratio
    if body_font_size > 0:
        ratio = font_size / body_font_size
        if ratio >= 1.5:
            return 1
        elif ratio >= 1.2:
            return 2
        else:
            return 3
    return 1  # default heading level


def raw_blocks_to_layout_blocks(raw: RawExtraction, *, include_images: bool = True) -> list[LayoutBlock]:
    """Chuyển blocks từ PyMuPDF format sang LayoutBlock (reading_order)."""
    out: list[LayoutBlock] = []
    for bidx, block in enumerate(raw.blocks):
        btype = block.get("type")
        bbox_data = block["bbox"]
        bbox = BBox(x0=bbox_data[0], y0=bbox_data[1], x1=bbox_data[2], y1=bbox_data[3])

        # PyMuPDF uses string types: "text" for text, "image" for images
        if btype == "image" or (isinstance(btype, int) and btype == 1):
            # Image block
            if not include_images:
                continue
            out.append(
                LayoutBlock(
                    # Cùng lược đồ id với block text: "p{trang}_b{chỉ số block}".
                    # Chỉ số block trong id là thứ vòng dựng element dùng để tra
                    # ngược raw.blocks. Dùng "_img_" như trước thì regex tra
                    # không khớp, raw_idx = -1, và MỌI HÌNH bị bỏ im lặng.
                    id=f"p{raw.page}_b{bidx}",
                    bbox=bbox,
                    text="",
                    kind="figure",
                    font_size=0,
                )
            )
            continue

        if btype != "text":
            continue

        # Text block
        #
        # Cỡ chữ phải lấy từ CHÍNH các span, không phải max với giá trị mặc
        # định: gieo max bằng 10.0 tạo ra một SÀN 10pt, nên mọi khối chữ nhỏ
        # hơn thân bài — caption, chú thích chân trang, nhãn trong hình — đều
        # báo về đúng 10.0. Mọi chốt kiểu "nhỏ hơn thân bài" vì thế im lặng
        # không bao giờ đúng.
        text_parts: list[str] = []
        sizes: list[float] = []
        font_family = ""
        line_height = 12.0
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                text_parts.append(span.get("text", ""))
                sizes.append(float(span.get("size", 10.0) or 10.0))
                font_family = span.get("font", font_family)
            text_parts.append("\n")
        font_size = max(sizes) if sizes else 10.0
        text = "".join(text_parts).strip()

        if not text:
            continue

        # Compute line height from actual lines
        lines_in_block = block.get("lines", [])
        if len(lines_in_block) >= 2:
            first_y0 = lines_in_block[0].get("bbox", [0, 0, 0, 0])[1]
            last_y1 = lines_in_block[-1].get("bbox", [0, 0, 0, 0])[3]
            n = max(1, len(lines_in_block))
            line_height = (last_y1 - first_y0) / n
        else:
            line_height = font_size * 1.2

        out.append(
            LayoutBlock(
                id=f"p{raw.page}_b{bidx}",
                bbox=bbox,
                text=text,
                font_size=font_size,
                font_family=font_family,
                kind="text",
                line_height=line_height,
            )
        )
    return out


def _classify_block_text_type(
    first_line_text: str,
    all_text: str,
    font_sizes: list[float],
    font_names: list[str],
    bold_flags: list[bool],
    italic_flags: list[bool],
    mono_flags: list[bool],
    block_bbox: BBox,
    page_width: float,
    page_height: float,
    body_font_size: float,
    is_marginal: bool,
    is_first_page: bool,
    page_center_x: float,
    avg_font_size: float,
) -> tuple[ElementType, int | None]:
    """Classify a text block into ElementType using combined signals."""
    text_stripped = all_text.strip()
    if not text_stripped:
        return ElementType.UNKNOWN, None

    low_fonts = [f.lower() for f in font_names]
    is_bold = any(bold_flags)
    is_italic = any(italic_flags)
    is_mono = any(mono_flags)
    max_fs = max(font_sizes) if font_sizes else 10.0
    avg_fs = sum(font_sizes) / max(1, len(font_sizes))

    # --- Marginalia ---
    if is_marginal:
        if re.match(r"^\d+$", text_stripped):
            return ElementType.PAGE_NUMBER, None
        rel_y = block_bbox.cy / max(1, page_height)
        if rel_y < 0.10:
            return ElementType.HEADER, None
        if rel_y > 0.90:
            return ElementType.FOOTER, None

    # --- Footnote: đáy trang + cỡ chữ nhỏ + mở đầu bằng dấu chú thích ---
    # Ba điều kiện phải cùng đúng. Chỉ xét dấu mở đầu thì mọi công thức bắt đầu
    # bằng ký hiệu sẽ thành footnote; chỉ xét vị trí thì dòng cuối đoạn văn bình
    # thường cũng dính.
    if (
        block_bbox.y0 > page_height * FOOTNOTE_MIN_REL_Y
        and body_font_size > 0
        and max_fs <= body_font_size * FOOTNOTE_MAX_FONT_RATIO
        and FOOTNOTE_MARKER_RE.match(text_stripped)
    ):
        return ElementType.FOOTNOTE, None

    # --- Equation via math fonts ---
    # Only classify as EQUATION if MOST spans use math fonts
    math_span_count = 0
    total_span_count = max(1, len(font_names))
    for fn in low_fonts:
        for mf in MATH_FONT_NAMES:
            if mf in fn:
                math_span_count += 1
                break
    if math_span_count >= total_span_count * 0.6:
        return ElementType.EQUATION, None

    # --- Title (large font, centered, first page, top half) ---
    if body_font_size > 0 and max_fs >= body_font_size * TITLE_MIN_FONT_RATIO:
        rel_cx = abs(block_bbox.cx - page_center_x) / max(1, page_center_x)
        if rel_cx < 0.30 and block_bbox.y0 < page_height * 0.35 and is_first_page:
            return ElementType.TITLE, None

    # --- Abstract ---
    # "Abstract" đứng một mình là TIÊU ĐỀ mục (cùng cỡ chữ với heading khác),
    # không phải nội dung tóm tắt. Gán nhầm thì cây logical mất mốc, và DOCX
    # xuất ra một đoạn văn vô nghĩa chỉ chứa đúng một từ.
    if ABSTRACT_RE.match(text_stripped):
        if len(text_stripped) <= 24:
            return ElementType.HEADING, 1
        return ElementType.ABSTRACT, None

    # --- Keywords ---
    if KEYWORDS_RE.match(text_stripped):
        return ElementType.KEYWORDS, None

    # --- Author (contains email or university) ---
    if is_first_page and (AUTHOR_AFFIL_RE.search(text_stripped)):
        return ElementType.AUTHOR, None
    if is_first_page and "@" in text_stripped and len(text_stripped) < 80:
        return ElementType.AUTHOR, None

    # --- Code block ---
    if is_mono:
        for mh in MONO_FONT_HINTS:
            if any(mh in fn for fn in low_fonts):
                return ElementType.CODE_BLOCK, None

    # --- Caption ---
    if looks_like_caption(text_stripped, max_fs, body_font_size):
        return ElementType.CAPTION, None

    # --- Heading: số mục ở đầu, có hoặc không kèm tiêu đề trên cùng dòng ---
    first_line_stripped = first_line_text.strip()
    is_short = len(text_stripped) < 120
    numbered_titled = HEADING_TITLED_RE.match(text_stripped)
    # Heading không bao giờ NHỎ HƠN thân bài. Thiếu chốt này thì nhãn trục của
    # biểu đồ ("100", "75", "50" cỡ 5.8pt) khớp mẫu "số đứng một mình" và thành
    # heading — trên hai tài liệu thử, chúng chiếm hơn nửa số heading tìm được.
    big_enough = body_font_size <= 0 or max_fs >= body_font_size * HEADING_MIN_FONT_RATIO
    if big_enough and (
        HEADING_NUMBERED_RE.match(first_line_stripped)
        or HEADING_ROMAN_RE.match(first_line_stripped)
        # "1 Introduction" / "3.2 Attention": chỉ tính là heading khi ngắn và
        # chữ không nhỏ hơn body — nếu không thì mọi mục danh sách đánh số và
        # mọi câu mở đầu bằng số đều thành heading.
        or (numbered_titled and is_short and max_fs >= body_font_size * 0.98
            and _looks_like_section_title(numbered_titled.group(2)))
    ):
        level = _infer_heading_level(text_stripped, max_fs, body_font_size)
        return ElementType.HEADING, level

    # --- Heading (bold + font size larger, or just larger font with short text) ---
    if len(text_stripped) < 80:
        if is_bold and max_fs > body_font_size * 1.1:
            level = _infer_heading_level(first_line_stripped, max_fs, body_font_size)
            return ElementType.HEADING, level
        # Short line with significantly larger font (section "1", "2" etc.)
        if max_fs > body_font_size * 1.15 and first_line_stripped != text_stripped:
            # Multi-line block where first line is short number: heading
            level = _infer_heading_level(first_line_stripped, max_fs, body_font_size)
            return ElementType.HEADING, level

    # --- Reference section ---
    if REFERENCE_RE.match(text_stripped):
        return ElementType.REFERENCE_ENTRY, None

    # --- Equation with trailing number pattern like (1) ---
    if EQUATION_NUMBER_RE.search(text_stripped) and is_italic:
        return ElementType.EQUATION, None

    return ElementType.PARAGRAPH, None


BASELINE_TOLERANCE_RATIO = 0.25
"""Hai fragment lệch baseline dưới ngưỡng này (tính theo cỡ chữ) là CÙNG một dòng."""

BASELINE_TOLERANCE_MAX_PT = 2.5
"""Trần tuyệt đối. Fragment cùng dòng lệch dưới 1pt (làm tròn toạ độ); dòng khác
nhau cách nhau ~1.2 lần cỡ chữ. Trần này giữ khoảng an toàn cho cả hai phía kể
cả khi tài liệu đặt leading rất chặt."""


def _baseline_tolerance(font_size: float) -> float:
    return max(0.8, min(BASELINE_TOLERANCE_MAX_PT, BASELINE_TOLERANCE_RATIO * font_size))


def _merge_line_fragments(
    lines: list[LineBlock], line_spans: dict[str, list[dict]]
) -> tuple[list[LineBlock], dict[str, list[dict]]]:
    """Gộp các fragment của cùng một dòng nhìn thấy thành một LineBlock.

    Với text CĂN ĐỀU, PyMuPDF cắt một dòng thành nhiều "line" tại các khoảng
    giãn từ lớn. Ví dụ thật từ mục tham khảo (bài NIPS 2017):

        line0  y=345.8  x=113.0  "[9] Alex Graves."
        line1  y=345.8  x=198.0  "Generating sequences with recurrent neural networks."
        line2  y=345.7  x=443.2  "arXiv preprint"
        line3  y=356.6  x=129.6  "arXiv:1308.0850, 2013."

    Ba fragment đầu là MỘT dòng. Nếu để nguyên:

      - sort theo (round(y0,1), x0) đưa line2 lên TRƯỚC line0, vì 345.7 < 345.8.
        Chênh một phần mười point đảo ngược thứ tự đọc.
      - should_start_paragraph() thấy x0 nhảy 113 -> 198 và tưởng là thụt đầu
        dòng, nên cắt thành đoạn mới giữa chừng một câu.

    Kết quả quan sát được: "[9] Alex Graves..." biến thành
    "arXiv preprint[9] Alex Graves." và mục [9] biến mất khỏi danh sách tham
    khảo — mất nội dung IM LẶNG, đúng thứ nguyên tắc P6 cấm.

    Gộp ở đây thay vì sửa ngưỡng sort, vì đây là bản chất dữ liệu: chúng vốn là
    một dòng, và mọi tầng phía sau đều nên thấy nó là một dòng.
    """
    if len(lines) < 2:
        return lines, line_spans

    # Cluster theo baseline TRƯỚC, sắp theo x SAU.
    # Không được sort theo (y0, x0) rồi cluster: fragment cuối dòng thường lệch
    # baseline vài phần mười point, đủ để nó nhảy lên trước fragment đầu dòng và
    # thứ tự đọc bị đảo ngay từ bước sắp xếp.
    remaining = sorted(lines, key=lambda l: l.bbox.y0)
    groups: list[list[LineBlock]] = [[remaining[0]]]
    for ln in remaining[1:]:
        ref = groups[-1][0]
        tol = _baseline_tolerance(max(ref.font_size, ln.font_size))
        if abs(ln.bbox.y0 - ref.bbox.y0) <= tol:
            groups[-1].append(ln)
        else:
            groups.append([ln])

    merged: list[LineBlock] = []
    merged_spans: dict[str, list[dict]] = {}
    for group in groups:
        group.sort(key=lambda l: l.bbox.x0)
        head = group[0]
        if len(group) == 1:
            merged.append(head)
            merged_spans[head.id] = line_spans.get(head.id, [])
            continue

        # Nối span của các fragment, CHÈN dấu cách ở chỗ vốn là khoảng giãn từ.
        # Thiếu bước này thì "1" + "Introduction" dính thành "1Introduction":
        # regex đánh số mục cần khoảng trắng, không khớp thì heading tụt xuống
        # đoán theo cỡ chữ và mất đúng cấp.
        spans: list[dict] = []
        parts: list[str] = []
        prev_x1: float | None = None
        for frag in group:
            frag_spans = line_spans.get(frag.id, [])
            needs_gap = (
                spans
                and frag_spans
                and not spans[-1].get("text", "").endswith((" ", " "))
                and not frag_spans[0].get("text", "").startswith((" ", " "))
            )
            if needs_gap:
                # bbox của span khoảng trắng chỉ là chỗ giữ chỗ; sắp lại cho hợp
                # lệ vì fragment có thể chồng lấn ngang đôi chút.
                gx0 = min(prev_x1, frag.bbox.x0) if prev_x1 is not None else frag.bbox.x0
                gx1 = max(prev_x1, frag.bbox.x0) if prev_x1 is not None else frag.bbox.x0
                spans.append({
                    "text": " ",
                    "bbox": [gx0, frag.bbox.y0, gx1, frag.bbox.y1],
                    "font": frag_spans[0].get("font", ""),
                    "size": frag_spans[0].get("size", frag.font_size),
                    "flags": 0, "color": 0,
                    "bold": False, "italic": False, "mono": False,
                })
            spans.extend(frag_spans)
            prev_x1 = frag.bbox.x1
            parts.append(frag.text.strip())
        merged.append(
            LineBlock(
                id=head.id,
                bbox=BBox.hull([f.bbox for f in group]),
                text=" ".join(p for p in parts if p),
                font_size=max(f.font_size for f in group),
                font_family=head.font_family,
            )
        )
        merged_spans[head.id] = spans
    return merged, merged_spans


#: Mở đầu một mục tham khảo: "[12]", "12.", "(12)".
_REF_ITEM_START = re.compile(r"^\s*(?:\[\s*\d{1,3}\s*\]|\(\s*\d{1,3}\s*\)|\d{1,3}\.\s)")

#: Tiêu đề mục tham khảo, đứng một mình trên dòng.
_REF_HEADING = re.compile(
    r"^\s*(references?|bibliography|works\s+cited|tài\s+liệu\s+tham\s+khảo)\s*$", re.I
)

#: Tiêu đề đánh dấu KẾT THÚC mục tham khảo.
_AFTER_REF_HEADING = re.compile(r"^\s*(appendix|phụ\s+lục|supplementary)\b", re.I)


FRONT_MATTER_MAX_CHARS = 120
"""Dòng trong khối tác giả luôn ngắn: tên, nơi công tác, email."""


def _refine_front_matter(elements: dict) -> None:
    """Sửa phân loại phần đầu tài liệu: tác giả và nội dung tóm tắt.

    Hai chỗ heuristic theo từng-block không quyết định được, vì chúng cần biết
    block nằm ở ĐÂU trong tài liệu:

      - Dòng tác giả không có email hay tên trường ("Ashish Vaswani∗") trông y
        hệt một đoạn văn ngắn. Chỉ khi biết nó nằm giữa TITLE và tiêu đề
        "Abstract" mới kết luận được.
      - Nội dung tóm tắt là đoạn văn NGAY SAU tiêu đề "Abstract".

    Chạy sau khi toàn bộ element đã dựng xong, nên có đủ ngữ cảnh.
    """
    ordered = sorted(elements.values(), key=lambda e: e.reading_order)

    title_idx = next((i for i, e in enumerate(ordered) if e.type is ElementType.TITLE), None)
    abstract_idx = next(
        (i for i, e in enumerate(ordered)
         if e.type is ElementType.HEADING and ABSTRACT_RE.match((e.text or "").strip())),
        None,
    )

    # Tác giả: mọi block ngắn giữa title và mục tóm tắt
    if title_idx is not None and abstract_idx is not None and abstract_idx > title_idx:
        for e in ordered[title_idx + 1 : abstract_idx]:
            if e.type is ElementType.PARAGRAPH and len(e.text or "") <= FRONT_MATTER_MAX_CHARS:
                e.type = ElementType.AUTHOR

    # Nội dung tóm tắt: đoạn ngay sau tiêu đề "Abstract"
    if abstract_idx is not None:
        for e in ordered[abstract_idx + 1 :]:
            if e.type is ElementType.PARAGRAPH:
                e.type = ElementType.ABSTRACT
                break
            if e.type is ElementType.HEADING:
                break


CAPTION_MAX_GAP_PT = 90.0

CAPTION_WRONG_SIDE_PENALTY_PT = 60.0
"""Phạt khi caption nằm trái quy ước (bảng: caption ở trên; hình: ở dưới).
Đủ lớn để phía đúng quy ước luôn thắng khi có ứng viên ở cả hai phía, nhưng vẫn
cho phép gắn khi chỉ có một phía."""
"""Caption cách hình/bảng xa hơn ngưỡng này thì không phải của nó."""


SUBFIGURE_CAPTION_MAX_CHARS = 80
SUBFIGURE_CAPTION_GAP_PT = 14.0

_SUBFIGURE_LABEL_RE = re.compile(r"^\s*\(?([a-z])[).]\s+\S")


def _relabel_subfigure_captions(elements: dict) -> None:
    """Nhãn hình con — "(a) Without AI assistance" — là CAPTION, không phải mục
    danh sách.

    Chúng bắt đầu bằng "(a)", trùng dạng với dấu đầu dòng chữ cái, nên bộ dò
    danh sách nhận nhầm và Word thụt lề chúng như một danh sách trôi nổi ngay
    dưới hình.

    Phân biệt bằng NGỮ CẢNH chứ không bằng chữ: nhãn hình con ngắn và nằm sát
    ngay dưới một hình. Mục danh sách "(a) ..." thật thì không có hình ngay
    phía trên nó.
    """
    figures = [e for e in elements.values() if e.type is ElementType.FIGURE]
    if not figures:
        return

    for el in elements.values():
        if el.type not in (ElementType.LIST_ITEM, ElementType.PARAGRAPH):
            continue
        text = (el.text or "").strip()
        if len(text) > SUBFIGURE_CAPTION_MAX_CHARS or not _SUBFIGURE_LABEL_RE.match(text):
            continue
        for fig in figures:
            if fig.page != el.page:
                continue
            if fig.bbox.horizontal_overlap(el.bbox) < 0.25:
                continue
            if -4.0 <= el.bbox.y0 - fig.bbox.y1 <= SUBFIGURE_CAPTION_GAP_PT:
                el.type = ElementType.CAPTION
                break


def _anchor_captions(elements: dict) -> None:
    """Gắn caption với hình/bảng gần nhất theo quy ước LaTeX.

    Quy ước chuẩn: caption của FIGURE nằm DƯỚI, caption của TABLE nằm TRÊN
    (docs/03 §7). Chọn sai chiều thì caption "Figure 1" dính vào bảng ở trên nó.

    Không gắn được thì ghi Issue chứ không im lặng bỏ qua — caption mồ côi là
    dấu hiệu hình đã bị mất ở đâu đó.
    """
    captions = [e for e in elements.values() if e.type is ElementType.CAPTION]
    targets = [e for e in elements.values()
               if e.type in (ElementType.FIGURE, ElementType.TABLE)]
    if not captions:
        return

    for cap in captions:
        text = (cap.text or "").strip().lower()
        want_table = text.startswith("table") or text.startswith("bảng")
        want_kind = ElementType.TABLE if want_table else ElementType.FIGURE

        best, best_score = None, CAPTION_MAX_GAP_PT
        for t in targets:
            if t.page != cap.page or t.type is not want_kind:
                continue
            if t.bbox.horizontal_overlap(cap.bbox) < 0.25:
                continue
            # Quy ước LaTeX: caption của bảng ở TRÊN, của hình ở DƯỚI. Nhưng
            # đó là quy ước chứ không phải luật — Prime Agent đặt caption bảng
            # ở DƯỚI bảng. Bám cứng một chiều thì caption đó thành mồ côi dù
            # bảng nằm ngay trên nó.
            #
            # Xét cả hai chiều, cộng phạt cho chiều trái quy ước để khi có ứng
            # viên ở cả hai phía thì phía đúng quy ước vẫn thắng.
            above = cap.bbox.y0 - t.bbox.y1   # target ở TRÊN caption
            below = t.bbox.y0 - cap.bbox.y1   # target ở DƯỚI caption
            expected, unexpected = (below, above) if want_table else (above, below)

            for gap, penalty in ((expected, 0.0), (unexpected, CAPTION_WRONG_SIDE_PENALTY_PT)):
                score = gap + penalty
                if -4.0 <= gap and score < best_score:
                    best, best_score = t, score

        if best is None:
            cap.issues.append(
                Issue(code=IssueCode.CAPTION_UNANCHORED, severity=Severity.INFO,
                      element_id=cap.id, page=cap.page,
                      message=f"không tìm được {want_kind.value} cho caption")
            )
            continue
        cap.anchor_id = best.id
        best.caption_id = cap.id


MARGIN_BAND_RATIO = 0.08
"""Dải lề trên/dưới trang. Thứ nằm trọn trong đó là trang trí lặp lại, không
phải nội dung."""


def _in_margin_band(box: BBox, page_height: float) -> bool:
    if page_height <= 0:
        return False
    return box.y1 <= MARGIN_BAND_RATIO * page_height or box.y0 >= (
        1.0 - MARGIN_BAND_RATIO
    ) * page_height


def _regroup_reference_entries(elements: dict, pages: list) -> None:
    """Gom lại mục tham khảo: một entry = một tài liệu được trích dẫn.

    Ba lỗi được sửa cùng lúc, đều lộ ra khi chạy trên paper thật:

      1. Tiêu đề "References" bị gán REFERENCE_ENTRY. Nó là HEADING — nhầm chỗ
         này làm cây logical không tìm được mốc bắt đầu phần tham khảo.
      2. Các mục thật lại mang type PARAGRAPH, nên chính sách "không dịch
         references" không áp được vào đâu cả.
      3. Mỗi mục vỡ thành nhiều block vì dòng nối tiếp bị thụt lề khác dòng đầu,
         và reading_order coi đó là đoạn mới:
             "[1] Jimmy Lei Ba, ... Layer normalization."
             "arXiv:1607.06450, 2016."
         Dịch riêng hai mảnh đó cho ra hai câu vô nghĩa.

    Sửa tại chỗ trên `elements` và `pages` (mutate), giữ nguyên bất biến I3:
    reading_order vẫn duy nhất và tăng dần.
    """
    ordered = sorted(elements.values(), key=lambda e: e.reading_order)

    # 1. Tìm tiêu đề phần tham khảo
    heading_idx = None
    for i, el in enumerate(ordered):
        if el.type in (ElementType.REFERENCE_ENTRY, ElementType.HEADING,
                       ElementType.PARAGRAPH) and _REF_HEADING.match(el.text.strip()):
            heading_idx = i
            break
    if heading_idx is None:
        return

    heading = ordered[heading_idx]
    if heading.type is not ElementType.HEADING:
        heading.type = ElementType.HEADING
        heading.level = 1

    # 2. Thu thập các block thuộc phần tham khảo
    #
    # Phần tham khảo hầu như luôn trải nhiều trang, nên vòng này phải đi qua
    # được RANH GIỚI TRANG. Mọi thứ lặp lại ở đầu/cuối trang đều không được cắt
    # mạch: header, footer, số trang — và cả HÌNH trang trí ở dải lề, thứ mà bộ
    # dò marginalia không thấy vì nó chỉ soi block chữ.
    #
    # Trên ReWorld, dải logo ở đầu trang là một FigureElement. Nó cắt mạch ngay
    # sau trang đầu của phần tham khảo, nên chỉ 19/48 mục được nhận — 29 mục
    # còn lại nằm lại dưới dạng đoạn văn, mỗi mục vỡ làm đôi. Không cảnh báo,
    # không thiếu chữ, chỉ là danh sách tham khảo mất cấu trúc.
    page_heights = {pg.number: pg.size.height for pg in pages}
    tail: list = []
    for el in ordered[heading_idx + 1:]:
        if el.type is ElementType.HEADING and _AFTER_REF_HEADING.match(el.text.strip()):
            break
        if el.type in (ElementType.PARAGRAPH, ElementType.REFERENCE_ENTRY,
                       ElementType.LIST_ITEM):
            tail.append(el)
        elif el.type in (ElementType.HEADER, ElementType.FOOTER, ElementType.PAGE_NUMBER):
            continue  # marginalia xen giữa không cắt mạch mục tham khảo
        elif _in_margin_band(el.bbox, page_heights.get(el.page, 0.0)):
            continue
        else:
            break
    if not tail:
        return

    # 3. Gom: block bắt đầu bằng "[N]" mở mục mới, còn lại nối vào mục hiện tại
    groups: list[list] = []
    for el in tail:
        if _REF_ITEM_START.match(el.text) or not groups:
            groups.append([el])
        else:
            groups[-1].append(el)

    # 4. Gộp từng nhóm thành một REFERENCE_ENTRY
    for group in groups:
        head = group[0]
        head.type = ElementType.REFERENCE_ENTRY
        head.level = None
        if len(group) == 1:
            continue

        merged_content = list(head.content)
        for cont in group[1:]:
            if merged_content and cont.content:
                merged_content.append(InlineText(text=" "))
            merged_content.extend(cont.content)
        head.content = merged_content
        head.bbox = BBox.hull([head.bbox] + [c.bbox for c in group[1:]])

        for cont in group[1:]:
            elements.pop(cont.id, None)
            for pg in pages:
                if cont.id in pg.element_ids:
                    pg.element_ids.remove(cont.id)


TABLE_IN_FIGURE_MAX_OVERLAP = 0.50


def _mostly_inside_any(box: BBox, others: list[BBox]) -> bool:
    """`box` nằm phần lớn bên trong một trong các vùng kia?

    Dùng để loại "bảng" thực ra là nhãn bên trong một hình: chú giải biểu đồ,
    nhãn trục, khối chữ trong sơ đồ. Chúng nằm thẳng hàng theo lưới nên qua
    được mọi chốt hình học, rồi vào bản Word thành một bảng vô nghĩa CHỒNG lên
    chính hình đang chứa chúng.

    Đo bằng ĐỘ CHỨA chứ không phải IoU: một khối nhãn nhỏ nằm gọn trong một
    hình lớn có IoU rất thấp nhưng độ chứa bằng 1.

    Một mình chốt này chưa đủ — xem _has_adjacent_caption().
    """
    if box.area <= 0:
        return False
    for other in others:
        inter = box.intersection(other)
        if inter is not None and inter.area / box.area >= TABLE_IN_FIGURE_MAX_OVERLAP:
            return True
    return False


MIN_SPLIT_REGION_HEIGHT_PT = 18.0
"""Mảnh còn lại sau khi cắt bỏ caption phải cao hơn ngưỡng này mới là bảng."""


def _split_regions_at_captions(regions: list, captions: list[BBox]) -> list:
    """Caption nằm trong vùng bảng là RANH GIỚI, không phải nội dung.

    Một quy tắc chữa hai lỗi cùng lúc, vì cả hai đều là cùng một chuyện:

      - caption ở MÉP vùng -> chữ của nó lọt vào hàng đầu của lưới. Bảng 1 và
        Bảng 5 của ReWorld có hàng tiêu đề lẫn "Table 1 Pose conditioning..."
        và "clips normalized to 32 frames...".
      - caption ở GIỮA vùng -> vùng đang trùm lên HAI bảng. Bảng 6 và 7 của
        ReWorld nằm sát nhau, ra thành một lưới 18 hàng vô nghĩa.

    Cắt vùng tại mọi dải caption rồi giữ lại các mảnh đủ cao. Mảnh nào cũng đi
    qua bộ kiểm tra lưới như thường, nên cắt sai vẫn bị loại ở đó.
    """
    from app.parsers.pdf.tables import TableRegion

    out = []
    for reg in regions:
        cuts = sorted(
            (
                c
                for c in captions
                if c.y1 > reg.bbox.y0
                and c.y0 < reg.bbox.y1
                and reg.bbox.horizontal_overlap(c) >= 0.50
            ),
            key=lambda c: c.y0,
        )
        if not cuts:
            out.append(reg)
            continue

        bands: list[tuple[float, float]] = []
        y = reg.bbox.y0
        for cap in cuts:
            if cap.y0 - y >= MIN_SPLIT_REGION_HEIGHT_PT:
                bands.append((y, cap.y0))
            y = max(y, cap.y1)
        if reg.bbox.y1 - y >= MIN_SPLIT_REGION_HEIGHT_PT:
            bands.append((y, reg.bbox.y1))

        for y0, y1 in bands:
            out.append(
                TableRegion(
                    bbox=BBox(x0=reg.bbox.x0, y0=y0, x1=reg.bbox.x1, y1=y1),
                    source=reg.source,
                    hint_cols=reg.hint_cols,
                    header_names=reg.header_names,
                    vrules=list(reg.vrules),
                )
            )
    return out


CAPTION_TABLE_MAX_GAP_PT = 30.0
"""Khoảng cách tối đa giữa caption và thân bảng nó chú thích."""

CAPTION_TABLE_ROW_GAP_PT = 20.0
"""Khoảng hở dọc tối đa giữa hai block cùng thuộc một bảng."""

CAPTION_TABLE_MAX_BLOCKS = 6
"""Trần số block gom vào một bảng không kẻ. Đi xa hơn là đang nuốt văn xuôi."""


def _regions_from_captions(
    blocks: list, captions: list[BBox], *, body_font_size: float, covered: list[BBox]
) -> list:
    """Đề xuất vùng bảng cho những caption "Table N" chưa có bảng nào bên cạnh.

    Bảng KHÔNG KẺ không để lại dấu vết nào cho hai nguồn kia: find_tables() dựa
    vào lưới, nhánh dự phòng dựa vào đường kẻ ngang. Bảng 1 của Prime Agent —
    10 hàng, 8 cột số liệu — không có lấy một nét vẽ, nên nó vào bản Word thành
    một loạt đoạn văn rời rạc mỗi ô một dòng.

    Đảo ngược hướng suy luận: đi từ CAPTION ra. Caption "Table N" là lời hứa
    rằng có một bảng ngay cạnh; nếu chưa tìm được bảng nào ở đó thì gom các
    block chữ liền kề lại và để bộ dựng lưới phán quyết. Bước kiểm tra lưới
    (_looks_like_grid) vẫn giữ nguyên, nên đề xuất sai sẽ bị loại ở đó.

    Chỉ nhận block NHỎ HƠN thân bài: nội dung bảng luôn được đặt nhỏ hơn, và
    chốt này là thứ ngăn không cho gom cả đoạn văn phía trên vào bảng.
    """
    from app.parsers.pdf.tables import TableRegion

    text_blocks = [b for b in blocks if b.kind != "figure" and b.text.strip()]
    out = []

    for cap in captions:
        if any(_has_adjacent_caption(reg, [cap]) for reg in covered):
            continue

        picked: list = []
        frontier = cap
        while len(picked) < CAPTION_TABLE_MAX_BLOCKS:
            nxt = _nearest_table_block(
                text_blocks, frontier, cap,
                body_font_size=body_font_size,
                max_gap=CAPTION_TABLE_MAX_GAP_PT if not picked else CAPTION_TABLE_ROW_GAP_PT,
                exclude=picked,
            )
            if nxt is None:
                break
            picked.append(nxt)
            frontier = nxt.bbox

        if len(picked) < 2:
            continue
        box = BBox.hull([b.bbox for b in picked])
        out.append(TableRegion(bbox=box, source="caption"))

    return out


def _nearest_table_block(
    blocks: list, frontier: BBox, caption: BBox, *,
    body_font_size: float, max_gap: float, exclude: list,
):
    """Block chữ ngay TRÊN `frontier`, đủ điều kiện thuộc cùng bảng với caption."""
    excluded = {id(b) for b in exclude}
    best, best_gap = None, max_gap
    for b in blocks:
        if id(b) in excluded or b.bbox.y1 > frontier.y0 + 1.0:
            continue
        # Phải nằm cùng dải ngang với CẢ caption lẫn phần đã gom. Chỉ so với
        # caption là chưa đủ: caption trải hết bề rộng cột nên mọi khối ở hai
        # bên đều "trùng" với nó, kể cả khối thuộc cột khác.
        if b.bbox.horizontal_overlap(caption) < 0.50:
            continue
        if b.bbox.horizontal_overlap(frontier) < 0.50:
            continue
        if body_font_size > 0 and b.font_size > body_font_size * CAPTION_MAX_FONT_RATIO:
            continue
        gap = frontier.y0 - b.bbox.y1
        if 0 <= gap < best_gap:
            best, best_gap = b, gap
    return best


def _has_adjacent_caption(box: BBox, captions: list[BBox]) -> bool:
    """Có caption "Table N" ngay trên hoặc ngay dưới vùng này không?

    Cần chốt thứ hai vì độ chứa một mình cắt nhầm bảng thật: bảng có tô nền
    hoặc kẻ khung được vẽ bằng vector, nên bộ dò hình vector phủ một "hình" lên
    đúng chỗ bảng. Bảng 1 của Prime Agent (10x14, số liệu thật) nằm trọn trong
    một hình như vậy.

    Caption là dấu hiệu NGỮ NGHĨA, không phải hình học, nên nó cắt đúng chỗ hai
    trường hợp nhìn giống hệt nhau về hình học: bảng thật luôn có "Table N";
    nhãn trong sơ đồ thì không bao giờ.
    """
    for cap in captions:
        if box.horizontal_overlap(cap) < 0.25:
            continue
        gap = min(abs(cap.y0 - box.y1), abs(box.y0 - cap.y1))
        if gap <= CAPTION_MAX_GAP_PT:
            return True
    return False


def _inside(inner: BBox, outer: BBox, tol: float = 2.0) -> bool:
    """inner nằm gọn trong outer (có dung sai)."""
    return (
        inner.x0 >= outer.x0 - tol
        and inner.x1 <= outer.x1 + tol
        and inner.y0 >= outer.y0 - tol
        and inner.y1 <= outer.y1 + tol
    )


def _page_level_columns(order_result, page_w: float, page_h: float) -> list:
    """Hình học cột ở mức TRANG — khác với cột trong từng band.

    Vì sao cần riêng: trên trang một cột, MỌI khối body đều rộng gần hết vùng
    text, nên cut_bands coi từng khối là một ranh giới band. Kết quả là 7–13
    band mỗi trang, mỗi band đúng một khối.

    Nếu layout engine lấy cột từ band, nó nhận về N "cột" bé xíu, mỗi cột đúng
    bằng hộp gốc của một đoạn. Text khi đó chỉ reflow được trong đúng hộp cũ và
    tràn ngay sang "cột" kế tiếp — đúng thứ ADR-5 tồn tại để tránh.

    Cột ở mức trang lấy cấu trúc ngang của band có nhiều khối nhất (band body),
    rồi kéo dài theo chiều dọc hết vùng text của trang.
    """
    from app.domain.ir.geometry import BBox as IRBBox, Column as IRColumn

    bands = [b for b in order_result.bands if b.blocks]
    if not bands:
        return []

    top = min(b.bbox.y0 for b in bands)
    bottom = max(b.bbox.y1 for b in bands)
    if bottom - top < 1.0:
        return []

    # Band "body" = band nhiều khối nhất; nó mang cấu trúc cột thật của trang.
    body = max(bands, key=lambda b: len(b.blocks))
    spans = [(c.x0, c.x1) for c in body.columns] or [
        (min(b.bbox.x0 for b in bands), max(b.bbox.x1 for b in bands))
    ]
    spans.sort()

    return [
        IRColumn(index=i, bbox=IRBBox(x0=x0, y0=top, x1=x1, y1=bottom))
        for i, (x0, x1) in enumerate(spans)
        if x1 - x0 > 1.0
    ]


def _estimate_body_font_size(raw_pages: list[RawExtraction]) -> float:
    """Ước lượng cỡ chữ body từ toàn bộ tài liệu."""
    sizes: list[float] = []
    for raw in raw_pages:
        for block in raw.blocks:
            # extractor ghi "text"/"image" (chuỗi), không phải mã số của PyMuPDF
            if block.get("type") != "text":
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    sz = span.get("size", 10.0)
                    sizes.append(sz)
    if not sizes:
        return 10.0
    # Body font size is typically the most common size
    from collections import Counter
    rounded = [round(s * 2) / 2 for s in sizes]  # round to 0.5
    most_common = Counter(rounded).most_common(1)
    return float(most_common[0][0]) if most_common else 10.0


def _build_logical_tree(
    elements: dict[str, Element],
    pages: list[PageIR],
) -> "LogicalNode | None":
    """Xây dựng logical tree từ elements đã phân loại.

    Duyệt elements theo reading order, phát hiện heading structure,
    section hierarchy, references block.
    """
    from app.domain.ir.models import LogicalNode
    from app.domain.ir.enums import LogicalType

    ordered = sorted(elements.values(), key=lambda e: e.reading_order)
    if not ordered:
        return None

    # Collect heading elements and their levels
    headings: list[Element] = []
    section_refs: dict[str, list[str]] = {}
    current_section_id: str | None = None

    for elem in ordered:
        if elem.type is ElementType.HEADING:
            headings.append(elem)
            current_section_id = elem.id
            section_refs[current_section_id] = []
        elif current_section_id:
            section_refs[current_section_id].append(elem.id)

    # Build logical tree
    root = LogicalNode(
        id="root",
        type=LogicalType.DOCUMENT,
        level=0,
        title="Document",
    )

    # Determine document sections
    stacks: list[tuple[int, LogicalNode]] = []  # (level, node)
    title_node = None
    abstract_node = None
    references_node = None

    for elem in ordered:
        if elem.type is ElementType.TITLE:
            title_node = LogicalNode(
                id="title",
                type=LogicalType.TITLE,
                level=0,
                title=elem.text[:80],
                element_refs=[elem.id],
            )
            root.children.append(title_node)
        elif elem.type is ElementType.ABSTRACT:
            abstract_node = LogicalNode(
                id="abstract",
                type=LogicalType.ABSTRACT,
                level=0,
                title="Abstract",
                element_refs=[elem.id],
            )
            root.children.append(abstract_node)
        elif elem.type is ElementType.HEADING:
            level = elem.level or 1
            node = LogicalNode(
                id=elem.id,
                type=LogicalType.SECTION,
                level=level,
                title=elem.text[:120],
                element_refs=[elem.id] + section_refs.get(elem.id, []),
            )
            # Place in hierarchy
            while stacks and stacks[-1][0] >= level:
                stacks.pop()
            if stacks:
                parent = stacks[-1][1]
                parent.children.append(node)
            else:
                root.children.append(node)
            stacks.append((level, node))
        elif elem.type is ElementType.REFERENCE_ENTRY:
            if references_node is None:
                references_node = LogicalNode(
                    id="references",
                    type=LogicalType.REFERENCES,
                    level=0,
                    title="References",
                    element_refs=[elem.id],
                )
                root.children.append(references_node)
            elif references_node:
                references_node.element_refs.append(elem.id)

    # Add remaining orphan elements under a generic section
    mapped_ids = set()
    for node in root.walk():
        for ref in node.element_refs:
            mapped_ids.add(ref)

    # Unmapped paragraphs go under their closest logical parent
    for elem in ordered:
        if elem.id not in mapped_ids and elem.type not in (
            ElementType.PAGE_NUMBER, ElementType.HEADER, ElementType.FOOTER,
        ):
            # Find closest parent by page
            if root.children:
                # Attach to last section on same page
                for node in reversed(root.children):
                    if hasattr(node, 'element_refs'):
                        node.element_refs.append(elem.id)
                        break
                else:
                    root.element_refs.append(elem.id)
            else:
                root.element_refs.append(elem.id)

    return root


def _element_text(block: dict) -> str:
    """Trích xuất toàn bộ text từ một block PyMuPDF."""
    parts: list[str] = []
    for line in block.get("lines", []):
        for span in line.get("spans", []):
            parts.append(span.get("text", ""))
    return "".join(parts)


def _block_to_elements(
    block: dict,
    page: int,
    page_width: float,
    page_height: float,
    reading_order_start: int,
    *,
    body_font_size: float,
    is_marginal: bool,
    is_first_page: bool,
    page_center_x: float,
    vocabulary: set[str] | None = None,
) -> tuple[list[Element], int]:
    """Chuyển một text block PyMuPDF thành list Element (có thể nhiều paragraph)."""
    elements: list[Element] = []
    order = reading_order_start
    bbox_data = block["bbox"]
    block_bbox = BBox(x0=bbox_data[0], y0=bbox_data[1], x1=bbox_data[2], y1=bbox_data[3])

    # Gom spans thành lines.
    # id phải chứa cả số block: chỉ dùng chỉ số dòng trong block thì mọi block
    # trên cùng trang đều có "p9_l0", và mọi tra cứu theo id sẽ lấy nhầm dòng.
    block_no = block.get("number", 0)
    lines: list[LineBlock] = []
    line_spans: dict[str, list[dict]] = {}
    for li, line in enumerate(block.get("lines", [])):
        lb = line["bbox"]
        spans = line.get("spans", [])
        line_id = f"p{page}_b{block_no}_l{li}"
        line_spans[line_id] = spans
        lines.append(
            LineBlock(
                id=line_id,
                bbox=BBox(x0=lb[0], y0=lb[1], x1=lb[2], y1=lb[3]),
                text=_spans_text(spans),
                font_size=max((s.get("size", 10.0) for s in spans), default=10.0),
            )
        )

    lines, line_spans = _merge_line_fragments(lines, line_spans)

    if not lines:
        return [], order

    # Heading CHẠY LIỀN đoạn văn: LaTeX đặt \subsection kiểu run-in làm tiêu đề
    # và câu đầu tiên nằm chung một block:
    #
    #     "2.1  Architecture overview  Prime Agent separates planning from ..."
    #
    # Cả khối khi đó quá dài để nhận là heading, nên tiêu đề mất hẳn. Trên hai
    # tài liệu thử, đây là nguyên nhân của phần lớn heading bị bỏ sót.
    head_spans, rest_spans = _split_runin_heading(
        [sp for ln in block.get("lines", []) for sp in ln.get("spans", [])],
        body_font_size,
    )
    if head_spans and rest_spans:
        head_text = _spans_text(head_spans)
        hb = _spans_bbox(head_spans)
        elements.append(
            TextElement(
                id=f"p{page}_elem_{order}",
                type=ElementType.HEADING,
                page=page,
                bbox=hb,
                reading_order=order,
                content=spans_to_multiline_content(head_spans, vocabulary=vocabulary),
                level=_infer_heading_level(head_text, max(s.get("size", 10.0) for s in head_spans),
                                           body_font_size),
                style=TextStyle(size=head_spans[0].get("size", 10.0), bold=True),
                confidence=0.95,
                source_ref=SourceRef(tier=ParserTier.NATIVE, parser="pymupdf", version="1.28"),
            )
        )
        order += 1
        rb = _spans_bbox(rest_spans)
        elements.append(
            TextElement(
                id=f"p{page}_par_{order}",
                type=ElementType.PARAGRAPH,
                page=page,
                bbox=rb,
                reading_order=order,
                content=spans_to_multiline_content(rest_spans, vocabulary=vocabulary),
                style=TextStyle(size=rest_spans[0].get("size", 10.0)),
                confidence=0.95,
                source_ref=SourceRef(tier=ParserTier.NATIVE, parser="pymupdf", version="1.28"),
            )
        )
        order += 1
        return elements, order

    # Extract font info for classification
    all_spans: list[dict] = []
    for line in block.get("lines", []):
        for span in line.get("spans", []):
            all_spans.append(span)

    font_sizes = [s.get("size", 10.0) for s in all_spans] or [10.0]
    font_names = [s.get("font", "") for s in all_spans] or [""]
    bold_flags = [s.get("bold", False) for s in all_spans]
    italic_flags = [s.get("italic", False) for s in all_spans]
    mono_flags = [s.get("mono", False) for s in all_spans]
    first_line_text = lines[0].text if lines else ""
    all_text = _spans_text(all_spans)

    # Classify block type
    block_type, heading_level = _classify_block_text_type(
        first_line_text=first_line_text,
        all_text=all_text,
        font_sizes=font_sizes,
        font_names=font_names,
        bold_flags=bold_flags,
        italic_flags=italic_flags,
        mono_flags=mono_flags,
        block_bbox=block_bbox,
        page_width=page_width,
        page_height=page_height,
        body_font_size=body_font_size,
        is_marginal=is_marginal,
        is_first_page=is_first_page,
        page_center_x=page_center_x,
        avg_font_size=sum(font_sizes) / max(1, len(font_sizes)),
    )

    # For code blocks and equations, keep whole block as one element
    # Những loại này giữ nguyên MỘT khối, không tách thành nhiều đoạn.
    # Thiếu tên nào ở đây thì loại đó rơi xuống nhánh tách đoạn phía dưới, nơi
    # type bị ghi đè cứng thành PARAGRAPH — phân loại ở trên thành vô nghĩa.
    if block_type in (ElementType.CODE_BLOCK, ElementType.REFERENCE_ENTRY,
                      ElementType.TITLE, ElementType.AUTHOR, ElementType.ABSTRACT,
                      ElementType.KEYWORDS, ElementType.HEADER, ElementType.FOOTER,
                      ElementType.PAGE_NUMBER, ElementType.CAPTION,
                      ElementType.FOOTNOTE, ElementType.QUOTE):
        content = spans_to_multiline_content(all_spans, vocabulary=vocabulary)
        element_id = f"p{page}_elem_{order}"
        elem = TextElement(
            id=element_id,
            type=block_type,
            page=page,
            bbox=block_bbox,
            reading_order=order,
            content=content,
            level=heading_level,
            style=TextStyle(
                size=font_sizes[0],
                bold=any(bold_flags),
                italic=any(italic_flags),
            ),
            layout_hints=LayoutHints(line_height=font_sizes[0] * 1.2),
            confidence=0.95 if block_type == ElementType.CAPTION else 0.98,
            source_ref=SourceRef(
                tier=ParserTier.NATIVE,
                parser="pymupdf",
                version="1.28",
            ),
        )
        elements.append(elem)
        order += 1
        return elements, order

    # Equation: use EquationElement
    if block_type is ElementType.EQUATION:
        element_id = f"p{page}_elem_{order}"
        elem = EquationElement(
            id=element_id,
            page=page,
            bbox=block_bbox,
            reading_order=order,
            source_glyphs=all_text,
            display=True,
            confidence=0.85,
            source_ref=SourceRef(
                tier=ParserTier.NATIVE,
                parser="pymupdf",
                version="1.28",
            ),
        )
        elements.append(elem)
        order += 1
        return elements, order

    # Heading: một block CÓ THỂ chứa nhiều tiêu đề liên tiếp.
    #
    # Tiêu đề phụ lục và mục con đầu tiên của nó thường nằm chung một block:
    #     "A Bayesian Modeling and Inference Details" + "A.1 Prior Specification"
    # Giữ nguyên khối thì cả hai dính làm một và mất một mục trong cây tài liệu.
    if block_type is ElementType.HEADING:
        groups = _split_heading_lines(lines, line_spans)
        if len(groups) > 1:
            for grp in groups:
                grp_spans = [sp for ln in grp for sp in line_spans.get(ln.id, [])]
                if not grp_spans:
                    continue
                gt = _spans_text(grp_spans).strip()
                elements.append(
                    TextElement(
                        id=f"p{page}_elem_{order}",
                        type=ElementType.HEADING,
                        page=page,
                        bbox=BBox.hull([ln.bbox for ln in grp]),
                        reading_order=order,
                        content=spans_to_multiline_content(grp_spans, vocabulary=vocabulary),
                        level=_infer_heading_level(
                            gt, max(s.get("size", 10.0) for s in grp_spans), body_font_size
                        ),
                        style=TextStyle(size=grp_spans[0].get("size", 10.0), bold=any(bold_flags)),
                        confidence=0.96,
                        source_ref=SourceRef(tier=ParserTier.NATIVE, parser="pymupdf", version="1.28"),
                    )
                )
                order += 1
            return elements, order

        content = spans_to_multiline_content(all_spans, vocabulary=vocabulary)
        element_id = f"p{page}_elem_{order}"
        elem = TextElement(
            id=element_id,
            type=ElementType.HEADING,
            page=page,
            bbox=block_bbox,
            reading_order=order,
            content=content,
            level=heading_level or 1,
            style=TextStyle(
                size=font_sizes[0],
                bold=any(bold_flags),
                italic=any(italic_flags),
            ),
            layout_hints=LayoutHints(line_height=font_sizes[0] * 1.2),
            confidence=0.97,
            source_ref=SourceRef(tier=ParserTier.NATIVE, parser="pymupdf", version="1.28"),
        )
        elements.append(elem)
        order += 1
        return elements, order

    # For paragraphs: merge lines into paragraphs
    column_width = page_width * 0.7
    paras = merge_lines_into_paragraphs(lines, column_width=column_width)
    if not paras:
        paras = [lines]

    for para in paras:
        content: list[Inline] = []
        line_boxes: list[LineBox] = []

        for line_idx, line in enumerate(para):
            if line_idx:
                # Nối dòng: PDF không lưu ký tự xuống dòng, nên nối thô cho ra
                # "or" + "convolutional" = "orconvolutional". Với từ bị ngắt bằng
                # gạch nối cuối dòng thì phải ghép LẠI thành một từ — TeX ngắt
                # rất nhiều, để nguyên sẽ có "Convolu- tional" trong bản dịch.
                _join_lines_shared(content, line.text, vocabulary)

            # Tra span theo DANH TÍNH của dòng, không phải theo toạ độ.
            #
            # Bản cũ dò `block["lines"]` tìm dòng có bbox lệch < 0.5pt rồi lấy
            # span của dòng đó. Text căn đều có nhiều dòng cùng x0/y0 gần nhau
            # (PyMuPDF cắt một dòng nhìn thấy thành nhiều "line" ở các khoảng
            # giãn từ lớn), nên dòng này lấy nhầm span của dòng kia — và một
            # dòng khác không bao giờ được dùng.
            #
            # Hậu quả quan sát được trên mục tham khảo:
            #     "[9] Alex Graves..."  ->  "arXiv preprint[9] Alex Graves."
            # Mục [9] mất hẳn khỏi danh sách tham khảo vì marker không còn ở
            # đầu chuỗi. Nội dung bị xáo trộn IM LẶNG, không có cảnh báo nào.
            spans = line_spans.get(line.id)
            if spans:
                content.extend(_spans_to_inline_content(spans))
            else:
                content.append(InlineText(text=line.text))

            line_boxes.append(LineBox(bbox=line.bbox, baseline_y=line.bbox.y1))

        # Mục danh sách nhận đúng loại của nó. Word có style riêng cho danh
        # sách, và dấu đầu dòng vẫn giữ nguyên trong nội dung — style của Word
        # chỉ thụt lề chứ không tự sinh dấu, nên bỏ dấu đi là mất luôn.
        element_id = f"p{page}_par_{order}"
        elem = TextElement(
            id=element_id,
            type=(
                ElementType.LIST_ITEM
                if is_list_item(para[0].text)
                else ElementType.PARAGRAPH
            ),
            page=page,
            bbox=BBox.hull([line.bbox for line in para]),
            reading_order=order,
            content=content,
            style=TextStyle(size=para[0].font_size),
            layout_hints=LayoutHints(
                lines=line_boxes,
                line_height=para[0].font_size * 1.2,
            ),
            confidence=0.98,
            source_ref=SourceRef(tier=ParserTier.NATIVE, parser="pymupdf", version="1.28"),
        )
        elements.append(elem)
        order += 1

    return elements, order


SPAN_GAP_SPACE_RATIO = 0.20
"""Khoảng hở ngang giữa hai span vượt tỉ lệ này của cỡ chữ = có dấu cách."""


def _needs_space_between(prev_text: str, prev_x1: float, text: str, x0: float,
                         size: float) -> bool:
    if not prev_text or not text:
        return False
    if prev_text.endswith((" ", " ")) or text.startswith((" ", " ")):
        return False
    return (x0 - prev_x1) > SPAN_GAP_SPACE_RATIO * max(size, 1.0)


_SOFT_HYPHENS = ("-", "‐", "­")


def _join_lines(content: list[Inline], next_line_text: str) -> None:
    """Nối dòng kế tiếp vào `content` (mutate) với dấu phân cách đúng.

    Hai trường hợp:
      - dòng trước kết thúc bằng gạch nối và dòng sau bắt đầu bằng chữ thường
        -> đó là một từ bị ngắt: BỎ gạch nối, nối liền, không thêm dấu cách.
      - còn lại -> chèn một dấu cách.

    TeX hyphenate rất mạnh (8–20% số dòng, xem docs/01 §6), nên bỏ qua bước này
    sẽ rải "Convolu- tional" khắp bản dịch và làm hỏng cả thuật ngữ.
    """
    last_text = next(
        (r for r in reversed(content) if isinstance(r, InlineText) and r.text), None
    )
    if last_text is None:
        return

    stripped = last_text.text.rstrip()
    nxt = next_line_text.lstrip()
    if stripped.endswith(_SOFT_HYPHENS) and len(stripped) > 1 and nxt[:1].islower():
        last_text.text = stripped[:-1]
        return

    if not last_text.text.endswith((" ", " ")):
        content.append(InlineText(text=" "))


def _spans_text(spans: list[dict]) -> str:
    """Nối text của span, khôi phục dấu cách bị mất giữa các lệnh vẽ chữ.

    Phải dùng CHUNG một quy tắc với _spans_to_inline_content, nếu không phần
    phân loại (đọc chuỗi này) và phần nội dung (đọc inline) sẽ bất đồng: heading
    "1 Introduction" bị phân loại theo chuỗi "1Introduction" và trượt regex đánh
    số mục.
    """
    out: list[str] = []
    prev_x1: float | None = None
    prev_text = ""
    for s in spans:
        sb = s.get("bbox") or [0.0, 0.0, 0.0, 0.0]
        text = s.get("text", "")
        if prev_x1 is not None and _needs_space_between(
            prev_text, prev_x1, text, sb[0], float(s.get("size", 10.0) or 10.0)
        ):
            out.append(" ")
        out.append(text)
        prev_x1, prev_text = sb[2], text
    return "".join(out)


def _spans_to_inline_content(spans: list[dict]) -> list[Inline]:
    """Chuyển list PyMuPDF spans thành list[Inline], khôi phục dấu cách bị mất.

    PDF không lưu "từ" — nó lưu lệnh vẽ chữ tại toạ độ. Một tiêu đề mục thường
    được vẽ thành hai lệnh riêng cho số và cho chữ, KHÔNG có ký tự space nào ở
    giữa; khoảng cách là do toạ độ. Nối span thô sẽ cho "1Introduction".

    Hậu quả không chỉ là xấu: regex đánh số mục cần khoảng trắng, không khớp thì
    heading tụt xuống đoán theo cỡ chữ và mất đúng cấp trong cây logical.
    """
    content: list[Inline] = []
    prev_x1: float | None = None
    prev_text = ""

    for span in spans:
        sb = span["bbox"]
        text = span.get("text", "")
        size = float(span.get("size", 10.0) or 10.0)

        if prev_x1 is not None and _needs_space_between(
            prev_text, prev_x1, text, sb[0], size
        ):
            content.append(InlineText(text=" "))

        content.append(InlineText(
            text=text,
            style=_pymupdf_flags_to_textstyle(span),
            bbox=BBox(x0=sb[0], y0=sb[1], x1=sb[2], y1=sb[3]),
        ))
        prev_x1, prev_text = sb[2], text
    return content


def build_ir(
    raw_pages: list[RawExtraction],
    *,
    source_filename: str = "",
    profile: DocumentProfile | None = None,
    table_regions: dict[int, list] | None = None,
) -> DocumentIR:
    """Build DocumentIR từ list RawExtraction (kết quả của NativeExtractor).

    Args:
        raw_pages: Kết quả native extraction từng trang.
        source_filename: Tên file gốc.
        profile: DocumentProfile từ classifier (nếu có). Nếu None, dùng heuristic.
        table_regions: {số trang: [TableRegion]} do app.parsers.pdf.tables tìm.
            Builder không tự dò vì việc đó cần đối tượng trang của PyMuPDF, còn
            builder chỉ làm việc trên RawExtraction. Block nằm trong vùng bảng
            bị loại khỏi luồng text để nội dung không xuất hiện hai lần.

    Returns:
        DocumentIR hoàn chỉnh.
    """
    all_pages: list[PageIR] = []
    all_elements: dict[str, Element] = {}
    global_issues: list[Issue] = []
    reading_order = 0
    total_chars = 0
    total_fonts: set[str] = set()
    has_equations = False
    has_tables = False
    has_figures = False

    # Estimate body font size
    body_font_size = _estimate_body_font_size(raw_pages)
    page_center_x = 306.0  # default A4 center

    # Xác định marginalia (header/footer) bằng cách so giữa các trang
    pages_for_marginal: list[tuple[Sequence[LayoutBlock], float]] = []
    page_sizes: list[Size] = []

    for raw in raw_pages:
        page_sizes.append(raw.size)
        blocks = raw_blocks_to_layout_blocks(raw)
        pages_for_marginal.append((blocks, raw.size.height))

    marginal_ids = detect_marginalia(pages_for_marginal)

    table_regions = table_regions or {}
    embedded_text: dict[str, list[str]] = {}

    # Từ vựng của chính tài liệu, dùng để phân biệt gạch nối ngắt dòng với gạch
    # nối của từ ghép thật. Xem app/parsers/spans.py::join_lines.
    vocabulary = document_vocabulary(
        "".join(sp.get("text", "") for sp in ln.get("spans", []))
        for raw in raw_pages
        for b in raw.blocks
        if b.get("type") == "text"
        for ln in b.get("lines", [])
    )

    for page_idx, raw in enumerate(raw_pages):
        blocks = raw_blocks_to_layout_blocks(raw)
        page_w = raw.size.width
        page_h = raw.size.height
        page_cx = page_w / 2
        is_first_page = (page_idx == 0)

        # Gắn cờ marginal
        for b in blocks:
            if b.id in marginal_ids:
                b.is_marginal = True

        # Bảng: dựng trước, rồi loại block bên trong khỏi luồng text.
        # Không loại thì nội dung ô vừa nằm trong TableElement vừa nằm trong
        # các paragraph rời — dịch hai lần và render đè lên nhau.
        figure_boxes = [b.bbox for b in blocks if b.kind == "figure"]
        all_captions = [
            b
            for b in blocks
            if b.kind != "figure"
            and looks_like_caption(b.text.strip(), b.font_size, body_font_size)
        ]
        # Chỉ caption BẢNG mới là bằng chứng "có bảng ở đây"; caption hình thì
        # ngược lại. Nhưng cả hai đều là RANH GIỚI của vùng bảng.
        caption_boxes = [
            b.bbox
            for b in all_captions
            if TABLE_CAPTION_RE.match(b.text.strip())
            or TABLE_CAPTION_BARE_RE.match(b.text.strip())
        ]
        regions = [
            r
            for r in table_regions.get(raw.page, [])
            if not _mostly_inside_any(r.bbox, figure_boxes)
            or _has_adjacent_caption(r.bbox, caption_boxes)
        ]
        regions = _split_regions_at_captions(regions, [b.bbox for b in all_captions])
        # Caption "Table N" chưa có bảng nào bên cạnh là dấu hiệu của bảng
        # KHÔNG KẺ — thứ mà cả hai nguồn kia đều mù.
        regions += _regions_from_captions(
            blocks, caption_boxes,
            body_font_size=body_font_size,
            covered=[r.bbox for r in regions],
        )

        page_tables: list[Element] = []
        for t_i, region in enumerate(regions):
            tbl = build_table_element(
                region, raw.blocks, page=raw.page,
                element_id=f"p{raw.page}_tbl_{t_i}", reading_order=0,
            )
            if tbl is None:
                continue
            page_tables.append(tbl)
            has_tables = True
            # Chỉ loại block TEXT: nội dung của chúng đã nằm trong ô bảng nên
            # giữ lại sẽ bị dịch và vẽ hai lần. Block ẢNH thì không — vùng
            # "bảng" đôi khi bao trùm cả một lưới hình, và bỏ ảnh đi là mất
            # nội dung thật (trên tài liệu ReWorld, 20 hình biến mất vì luật này).
            blocks = [
                b for b in blocks
                if b.kind == "figure" or not _inside(b.bbox, tbl.bbox)
            ]

        # Reading order
        order_result = order_page(blocks, page_w, page_h)

        # Chuyển blocks đã sắp xếp thành elements
        page_elements: list[Element] = []
        page_element_ids: list[str] = []

        for ob in order_result.blocks:
            raw_idx_match = re.match(r"p\d+_b(\d+)", ob.id)
            raw_idx = int(raw_idx_match.group(1)) if raw_idx_match else -1

            if raw_idx < 0 or raw_idx >= len(raw.blocks):
                continue

            block = raw.blocks[raw_idx]

            # Image block
            if block.get("type") == "image":
                asset_id = block.get("asset_id", f"p{raw.page}_img_{raw_idx}")
                fig = FigureElement(
                    id=f"{asset_id}_fig",
                    page=raw.page,
                    bbox=ob.bbox,
                    reading_order=reading_order,
                    asset_id=asset_id,
                    source_ref=SourceRef(tier=ParserTier.NATIVE, parser="pymupdf"),
                    confidence=0.95,
                )
                page_elements.append(fig)
                page_element_ids.append(fig.id)
                all_elements[fig.id] = fig
                reading_order += 1
                has_figures = True
                continue

            in_fig = block.get("in_figure")

            is_marg = ob.id in marginal_ids
            elements, new_order = _block_to_elements(
                block, raw.page, page_w, page_h, reading_order,
                vocabulary=vocabulary,
                body_font_size=body_font_size,
                is_marginal=is_marg,
                is_first_page=is_first_page,
                page_center_x=page_cx,
            )
            for elem in elements:
                if in_fig:
                    # Chữ bên trong hình: giữ trong IR (P6) nhưng gắn vào hình,
                    # không thả vào luồng đọc chính.
                    embedded_text.setdefault(in_fig, []).append(elem.id)
                page_elements.append(elem)
                page_element_ids.append(elem.id)
                all_elements[elem.id] = elem
                if elem.type is ElementType.EQUATION:
                    has_equations = True
                if elem.type is ElementType.FIGURE:
                    has_figures = True
            reading_order = new_order

            total_chars += raw.char_count
            total_fonts |= set(raw.fonts)

        # Chèn bảng vào đúng vị trí đọc theo toạ độ y
        for tbl in page_tables:
            pos = sum(1 for e in page_elements if e.bbox.y0 < tbl.bbox.y0)
            tbl.reading_order = reading_order
            reading_order += 1
            page_elements.insert(pos, tbl)
            page_element_ids.insert(pos, tbl.id)
            all_elements[tbl.id] = tbl

        # Tạo PageIR với band và column info
        bands_for_page = []
        for band in order_result.bands:
            from app.domain.ir.geometry import Band as IRBand, Column as IRColumn

            cols = [
                IRColumn(index=c.index, bbox=BBox(x0=c.x0, y0=band.bbox.y0, x1=c.x1, y1=band.bbox.y1))
                for c in band.columns
            ]
            bands_for_page.append(
                IRBand(
                    index=band.index,
                    bbox=band.bbox,
                    columns=cols if cols else [IRColumn(index=0, bbox=band.bbox)],
                )
            )

        page_ir = PageIR(
            number=raw.page,
            size=raw.size,
            rotation=raw.rotation,
            page_class=PageClass.TEXT if not any(b.is_marginal for b in blocks) else PageClass.MIXED,
            margins=Margins(left=min(72, page_w * 0.15), right=min(72, page_w * 0.15),
                            top=min(72, page_h * 0.10), bottom=min(72, page_h * 0.10)),
            bands=bands_for_page,
            columns=_page_level_columns(order_result, page_w, page_h),
            element_ids=page_element_ids,
            reading_order_confidence=order_result.confidence,
        )
        all_pages.append(page_ir)

    # DocumentMeta
    meta = DocumentMeta(
        source_filename=source_filename or "document.pdf",
        n_pages=len(raw_pages),
        lang_detected="en",
    )

    # DocumentProfile
    if profile is None:
        profile = DocumentProfile(
            primary=PrimaryClass.TEXT_PDF,
            native_text_usable=True,
            n_columns=1,
            has_tables=has_tables,
            has_equations=has_equations,
            has_figures=has_figures,
            scanned_page_ratio=0.0,
        )

    # Gắn chữ nằm trong hình vào chính hình đó
    for el in all_elements.values():
        if el.type is ElementType.FIGURE and el.asset_id in embedded_text:
            el.embedded_text_ids = embedded_text[el.asset_id]

    _refine_front_matter(all_elements)
    # Phải chạy TRƯỚC _anchor_captions: nó chỉ gắn được những gì đã mang nhãn
    # CAPTION, nên đổi nhãn sau thì nhãn hình con vĩnh viễn mồ côi.
    _relabel_subfigure_captions(all_elements)
    _anchor_captions(all_elements)

    # Gộp mục tham khảo trước khi dựng cây logical: cây cần biết đâu là
    # REFERENCES, và việc đó chỉ đúng sau khi các mục đã được nhận diện.
    _regroup_reference_entries(all_elements, all_pages)

    # Build logical tree
    logical_root = _build_logical_tree(all_elements, all_pages)

    return DocumentIR(
        meta=meta,
        profile=profile,
        pages=all_pages,
        elements=all_elements,
        assets={a.id: a for raw in raw_pages for a in raw.images},
        issues=global_issues,
        logical_root=logical_root,
    )
