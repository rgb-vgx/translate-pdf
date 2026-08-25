"""Enum cho Document IR.

Module này KHÔNG được import bất cứ thứ gì ngoài stdlib — nó là tầng sâu nhất
của domain và bị import bởi mọi thứ khác.
"""

from __future__ import annotations

from enum import StrEnum

# --------------------------------------------------------------------------- #
# Phân loại tài liệu
# --------------------------------------------------------------------------- #


class PrimaryClass(StrEnum):
    """Nhãn chính quyết định đường parser. Xem docs/01-classification.md."""

    TEXT_PDF = "text_pdf"
    COMPLEX_TEXT_PDF = "complex_text_pdf"
    ACADEMIC_PDF = "academic_pdf"
    SCANNED_PDF = "scanned_pdf"
    MIXED_PDF = "mixed_pdf"


class PageClass(StrEnum):
    """Phân loại ở mức trang — cần cho MIXED_PDF."""

    TEXT = "text"
    SCANNED = "scanned"
    MIXED = "mixed"
    BLANK = "blank"
    COVER = "cover"


# --------------------------------------------------------------------------- #
# Element / inline taxonomy
# --------------------------------------------------------------------------- #


class ElementType(StrEnum):
    """Loại element ở tầng physical.

    Lưu ý: inline math và citation KHÔNG có ở đây — chúng là InlineType,
    vì tách chúng thành element riêng sẽ làm vỡ câu khi dịch.
    """

    # text-bearing
    TITLE = "title"
    AUTHOR = "author"
    AFFILIATION = "affiliation"
    ABSTRACT = "abstract"
    KEYWORDS = "keywords"
    HEADING = "heading"
    PARAGRAPH = "paragraph"
    LIST_ITEM = "list_item"
    CAPTION = "caption"
    FOOTNOTE = "footnote"
    HEADER = "header"
    FOOTER = "footer"
    PAGE_NUMBER = "page_number"
    REFERENCE_ENTRY = "reference_entry"
    TOC_ENTRY = "toc_entry"
    CODE_BLOCK = "code_block"
    QUOTE = "quote"

    # container / non-text
    LIST = "list"
    TABLE = "table"
    FIGURE = "figure"
    EQUATION = "equation"

    # thùng rác có kiểm soát: vùng không phân loại được, giữ nguyên khi render
    UNKNOWN = "unknown"


#: Những element mà nội dung KHÔNG bao giờ được gửi cho translation engine.
NON_TRANSLATABLE_TYPES: frozenset[ElementType] = frozenset(
    {
        ElementType.EQUATION,
        ElementType.CODE_BLOCK,
        ElementType.PAGE_NUMBER,
        ElementType.UNKNOWN,
    }
)

#: Những element mặc định KHÔNG dịch nhưng người dùng có thể bật.
OPT_IN_TRANSLATABLE_TYPES: frozenset[ElementType] = frozenset(
    {
        ElementType.AUTHOR,
        ElementType.AFFILIATION,
        ElementType.REFERENCE_ENTRY,
        ElementType.HEADER,
        ElementType.FOOTER,
    }
)


class InlineType(StrEnum):
    TEXT = "text"
    MATH = "math"
    CODE = "code"
    LINK = "link"
    CITATION = "citation"
    CROSS_REF = "cross_ref"
    FOOTNOTE_MARK = "footnote_mark"
    LINE_BREAK = "line_break"


class LogicalType(StrEnum):
    """Loại node ở tầng logical (semantic hierarchy)."""

    DOCUMENT = "document"
    TITLE = "title"
    AUTHOR_BLOCK = "author_block"
    ABSTRACT = "abstract"
    KEYWORDS = "keywords"
    SECTION = "section"
    PARAGRAPH_GROUP = "paragraph_group"
    FIGURE_BLOCK = "figure_block"
    TABLE_BLOCK = "table_block"
    EQUATION_BLOCK = "equation_block"
    LIST_BLOCK = "list_block"
    REFERENCES = "references"
    APPENDIX = "appendix"
    FOOTNOTES = "footnotes"


# --------------------------------------------------------------------------- #
# Style
# --------------------------------------------------------------------------- #


class Alignment(StrEnum):
    LEFT = "left"
    CENTER = "center"
    RIGHT = "right"
    JUSTIFY = "justify"


class VAlign(StrEnum):
    TOP = "top"
    MIDDLE = "middle"
    BOTTOM = "bottom"


class Script(StrEnum):
    """Vị trí baseline của một inline run."""

    NORMAL = "normal"
    SUPER = "super"
    SUB = "sub"


class ListStyle(StrEnum):
    BULLET = "bullet"
    DECIMAL = "decimal"
    ALPHA_LOWER = "alpha_lower"
    ALPHA_UPPER = "alpha_upper"
    ROMAN_LOWER = "roman_lower"
    ROMAN_UPPER = "roman_upper"
    NONE = "none"


# --------------------------------------------------------------------------- #
# Provenance / chất lượng
# --------------------------------------------------------------------------- #


class ParserTier(StrEnum):
    """Tầng nào đã tạo ra element này. Dùng cho cost accounting và replay."""

    INSPECTOR = "inspector"
    NATIVE = "native"
    LAYOUT = "layout"
    SPECIALIST = "specialist"
    OCR = "ocr"
    VLM = "vlm"
    SYNTHETIC = "synthetic"  # do hệ thống suy ra, không đến từ PDF


#: Confidence trần theo tier — một element từ VLM không bao giờ đạt 1.0.
TIER_CONFIDENCE_CEILING: dict[ParserTier, float] = {
    ParserTier.NATIVE: 1.00,
    ParserTier.LAYOUT: 0.97,
    ParserTier.SPECIALIST: 0.95,
    ParserTier.OCR: 0.92,
    ParserTier.VLM: 0.88,
    ParserTier.SYNTHETIC: 0.80,
    ParserTier.INSPECTOR: 0.80,
}


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class IssueCode(StrEnum):
    """Mã lỗi có cấu trúc. Không dùng free-text — report phải aggregate được."""

    # understanding
    TOUNICODE_MISSING = "tounicode_missing"
    TEXT_GARBLED = "text_garbled"
    TYPE3_FONT = "type3_font"
    LAYOUT_REGION_WITHOUT_TEXT = "layout_region_without_text"
    NO_LAYOUT_MATCH = "no_layout_match"
    COLUMN_AMBIGUOUS = "column_ambiguous"
    READING_ORDER_LOW_CONFIDENCE = "reading_order_low_confidence"
    ORPHAN_LINE = "orphan_line"
    TABLE_HOLES = "table_holes"
    TABLE_STRUCTURE_UNCERTAIN = "table_structure_uncertain"
    EQUATION_NOT_RECOGNIZED = "equation_not_recognized"
    CAPTION_UNANCHORED = "caption_unanchored"
    ESCALATION_BUDGET_EXHAUSTED = "escalation_budget_exhausted"
    PAGE_SIZE_INVALID = "page_size_invalid"
    INSPECTION_ERROR = "inspection_error"
    ASSET_WRITE_FAILED = "asset_write_failed"
    FIGURE_NOT_EMBEDDED = "figure_not_embedded"

    # translation
    PLACEHOLDER_LOST = "placeholder_lost"
    PLACEHOLDER_DUPLICATED = "placeholder_duplicated"
    PLACEHOLDER_MUTATED = "placeholder_mutated"
    TRANSLATION_FAILED = "translation_failed"
    TRANSLATION_UNTRANSLATED = "translation_untranslated"
    LENGTH_RATIO_ANOMALY = "length_ratio_anomaly"
    GLOSSARY_VIOLATION = "glossary_violation"

    # rendering
    FONT_GLYPH_MISSING = "font_glyph_missing"
    FONT_SUBSTITUTED = "font_substituted"
    TEXT_OVERFLOW = "text_overflow"
    TEXT_COLLISION = "text_collision"
    SHRINK_LIMIT_REACHED = "shrink_limit_reached"
    CONTENT_PUSHED_TO_NEW_PAGE = "content_pushed_to_new_page"
    TABLE_OVERFLOW = "table_overflow"

    # validation
    ELEMENT_MISSING_IN_OUTPUT = "element_missing_in_output"
    ROUNDTRIP_MISMATCH = "roundtrip_mismatch"
    VISUAL_REGRESSION = "visual_regression"
    VLM_RENDER_ERROR = "vlm_render_error"
    VLM_REVIEW_ERROR = "vlm_review_error"
    VLM_FONT_ISSUE = "vlm_font_issue"
    VLM_BLANK_PAGE = "vlm_blank_page"
    VLM_OVERFLOW = "vlm_overflow"
    VLM_MISSING_TEXT = "vlm_missing_text"
    VLM_COLLISION = "vlm_collision"
    VLM_LAYOUT_BROKEN = "vlm_layout_broken"


class AssetKind(StrEnum):
    IMAGE = "image"
    PAGE_RENDER = "page_render"
    PAGE_CANVAS = "page_canvas"  # trang đã xoá text, giữ vector/ảnh — nền cho Strategy B
    EQUATION_CROP = "equation_crop"
    TABLE_CROP = "table_crop"
    FONT = "font"


class ProtectedKind(StrEnum):
    """Loại nội dung được thay bằng placeholder trước khi dịch."""

    MATH_INLINE = "math_inline"
    MATH_DISPLAY = "math_display"
    CODE = "code"
    URL = "url"
    EMAIL = "email"
    CITATION = "citation"
    CROSS_REF = "cross_ref"
    IDENTIFIER = "identifier"
    NUMBER_UNIT = "number_unit"
    FOOTNOTE_MARK = "footnote_mark"
    GLOSSARY_TERM = "glossary_term"
    VERBATIM = "verbatim"  # người dùng chỉ định giữ nguyên
