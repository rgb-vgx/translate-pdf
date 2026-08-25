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
from app.layout.reading_order import (
    LayoutBlock,
    LineBlock,
    detect_columns,
    detect_marginalia,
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
"""Section numbers like '1', '1.1', 'A.' — optionally with or without trailing dot."""
HEADING_ROMAN_RE = re.compile(r"^\s*(?:I{1,3}|IV|V|VI{1,3}|IX|X{1,3})\.\s+")

ABSTRACT_RE = re.compile(r"^\s*(A[bB][sS][tT][rR][aA][cC][tT])\s*")
KEYWORDS_RE = re.compile(r"^\s*[Kk]eywords?\s*:?\s*")
REFERENCE_RE = re.compile(r"^\s*(R[eE][fF][eE][rR][eE][nN][cC][eE][sS])\s*$")
APPENDIX_RE = re.compile(r"^\s*[Aa]ppendix\s")
FIGURE_CAPTION_RE = re.compile(r"^\s*(?:[Ff][iI][gG]\.?\s*\d+)")
TABLE_CAPTION_RE = re.compile(r"^\s*(?:[Tt][aA][bB][lL][eE]\s*\d+)")
EQUATION_NUMBER_RE = re.compile(r"\(\s*\d+(?:\.\d+)*\s*\)\s*$")
AUTHOR_AFFIL_RE = re.compile(r"[@]|(?:University|Institute|Laboratory|Inc\.|Corp\.|Ltd\.)")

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
    if FIGURE_CAPTION_RE.match(text_stripped):
        return ElementType.CAPTION, None, None
    if TABLE_CAPTION_RE.match(text_stripped):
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


def _infer_heading_level(text: str, font_size: float, body_font_size: float) -> int:
    """Suy ra heading level từ numbering pattern và font size.

    "1." or "1" -> level 1
    "1.1" -> level 2
    "1.1.1" -> level 3
    "A." -> level 1
    """
    m = HEADING_NUMBERED_RE.match(text)
    if m:
        num_part = m.group(0).strip().rstrip(".")
        levels = num_part.split(".")
        return min(6, len(levels))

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
                    id=f"p{raw.page}_img_{bidx}",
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
        text_parts: list[str] = []
        font_size = 10.0
        font_family = ""
        line_height = 12.0
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                text_parts.append(span.get("text", ""))
                font_size = max(font_size, span.get("size", 10.0))
                font_family = span.get("font", font_family)
            text_parts.append("\n")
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
    if ABSTRACT_RE.match(text_stripped):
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
    if FIGURE_CAPTION_RE.match(text_stripped) or TABLE_CAPTION_RE.match(text_stripped):
        return ElementType.CAPTION, None

    # --- Heading (numbered prefix on first line) ---
    first_line_stripped = first_line_text.strip()
    if HEADING_NUMBERED_RE.match(first_line_stripped) or HEADING_ROMAN_RE.match(first_line_stripped):
        level = _infer_heading_level(first_line_stripped, max_fs, body_font_size)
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
) -> tuple[list[Element], int]:
    """Chuyển một text block PyMuPDF thành list Element (có thể nhiều paragraph)."""
    elements: list[Element] = []
    order = reading_order_start
    bbox_data = block["bbox"]
    block_bbox = BBox(x0=bbox_data[0], y0=bbox_data[1], x1=bbox_data[2], y1=bbox_data[3])

    # Gom spans thành lines
    lines: list[LineBlock] = []
    for li, line in enumerate(block.get("lines", [])):
        lb = line["bbox"]
        text = "".join(s.get("text", "") for s in line.get("spans", []))
        font_size = max((s.get("size", 10.0) for s in line.get("spans", [])), default=10.0)
        lines.append(
            LineBlock(
                id=f"p{page}_l{li}",
                bbox=BBox(x0=lb[0], y0=lb[1], x1=lb[2], y1=lb[3]),
                text=text,
                font_size=font_size,
            )
        )

    if not lines:
        return [], order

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
    all_text = "".join(s.get("text", "") for s in all_spans)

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
    if block_type in (ElementType.CODE_BLOCK, ElementType.REFERENCE_ENTRY,
                      ElementType.TITLE, ElementType.AUTHOR, ElementType.ABSTRACT,
                      ElementType.KEYWORDS, ElementType.HEADER, ElementType.FOOTER,
                      ElementType.PAGE_NUMBER, ElementType.CAPTION):
        content = _spans_to_inline_content(all_spans)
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

    # For headings: keep as single element
    if block_type is ElementType.HEADING:
        content = _spans_to_inline_content(all_spans)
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

        for line in para:
            span_found = False
            for orig_line in block.get("lines", []):
                olb = orig_line["bbox"]
                if abs(olb[0] - line.bbox.x0) < 0.5 and abs(olb[1] - line.bbox.y0) < 0.5:
                    for span in orig_line.get("spans", []):
                        sb = span["bbox"]
                        text = span.get("text", "")
                        style = _pymupdf_flags_to_textstyle(span)
                        content.append(InlineText(
                            text=text, style=style,
                            bbox=BBox(x0=sb[0], y0=sb[1], x1=sb[2], y1=sb[3]),
                        ))
                    span_found = True
                    break

            if not span_found:
                content.append(InlineText(text=line.text))

            line_boxes.append(LineBox(bbox=line.bbox, baseline_y=line.bbox.y1))

        element_id = f"p{page}_par_{order}"
        elem = TextElement(
            id=element_id,
            type=ElementType.PARAGRAPH,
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


def _spans_to_inline_content(spans: list[dict]) -> list[Inline]:
    """Chuyển list PyMuPDF spans thành list[Inline]."""
    content: list[Inline] = []
    for span in spans:
        style = _pymupdf_flags_to_textstyle(span)
        sb = span["bbox"]
        content.append(InlineText(
            text=span.get("text", ""),
            style=style,
            bbox=BBox(x0=sb[0], y0=sb[1], x1=sb[2], y1=sb[3]),
        ))
    return content


def build_ir(
    raw_pages: list[RawExtraction],
    *,
    source_filename: str = "",
    profile: DocumentProfile | None = None,
) -> DocumentIR:
    """Build DocumentIR từ list RawExtraction (kết quả của NativeExtractor).

    Args:
        raw_pages: Kết quả native extraction từng trang.
        source_filename: Tên file gốc.
        profile: DocumentProfile từ classifier (nếu có). Nếu None, dùng heuristic.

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
                    id=asset_id,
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

            is_marg = ob.id in marginal_ids
            elements, new_order = _block_to_elements(
                block, raw.page, page_w, page_h, reading_order,
                body_font_size=body_font_size,
                is_marginal=is_marg,
                is_first_page=is_first_page,
                page_center_x=page_cx,
            )
            for elem in elements:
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

    # Build logical tree
    logical_root = _build_logical_tree(all_elements, all_pages)

    return DocumentIR(
        meta=meta,
        profile=profile,
        pages=all_pages,
        elements=all_elements,
        assets={},
        issues=global_issues,
        logical_root=logical_root,
    )
