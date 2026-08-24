"""Document IR — abstraction trung tâm của toàn hệ thống.

Bất biến cấp hệ thống:
    I1. `TranslatedIR` có CÙNG tập element id với `DocumentIR`. Dịch chỉ đổi
        `content`, không tạo/xoá element. Nhờ vậy kiểm tra completeness chỉ là
        so sánh tập hợp id.
    I2. Mọi bbox theo quy ước trong geometry.py (gốc trên-trái, point, đã khử rotation).
    I3. `reading_order` là số nguyên duy nhất, tăng dần, trên toàn tài liệu.
    I4. Mọi element mang `source_ref` (provenance) và `confidence`.
    I5. Mất mát nội dung phải xuất hiện dưới dạng Issue, không bao giờ biến mất im lặng.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Self, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .enums import (
    TIER_CONFIDENCE_CEILING,
    Alignment,
    AssetKind,
    ElementType,
    IssueCode,
    ListStyle,
    LogicalType,
    PageClass,
    ParserTier,
    PrimaryClass,
    Severity,
    VAlign,
)
from .geometry import Band, BBox, Color, Column, Margins, Size
from .inline import Inline, TextStyle, plain_text, translatable_char_count

IR_VERSION = "1.0"


# --------------------------------------------------------------------------- #
# Provenance & issue
# --------------------------------------------------------------------------- #


class SourceRef(BaseModel):
    """Element này đến từ đâu. Cho phép debug, audit và replay có chọn lọc."""

    model_config = ConfigDict(extra="forbid")

    tier: ParserTier
    parser: str
    version: str = ""
    model_name: str | None = None
    #: id nội bộ của parser (block index của PyMuPDF, region index của layout model...)
    raw_ids: list[str] = Field(default_factory=list)
    #: chi phí đã bỏ ra để tạo element này, dùng cho cost accounting
    gpu_ms: float = 0.0


class Issue(BaseModel):
    """Vấn đề có cấu trúc. Không dùng free-text để report aggregate được."""

    model_config = ConfigDict(extra="forbid")

    code: IssueCode
    severity: Severity = Severity.WARNING
    message: str = ""
    element_id: str | None = None
    page: int | None = None
    bbox: BBox | None = None
    detail: dict[str, float | int | str | bool] = Field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Layout hints — cầu nối tới renderer
# --------------------------------------------------------------------------- #


class LineBox(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bbox: BBox
    baseline_y: float
    #: offset ký tự trong plain_text(content) mà dòng này bắt đầu — cho phép
    #: renderer so sánh cách ngắt dòng mới với cách ngắt dòng gốc
    char_start: int = 0
    char_end: int = 0


class LayoutHints(BaseModel):
    """Thông tin hình học đo được từ bản gốc, để layout engine tái tạo."""

    model_config = ConfigDict(extra="forbid")

    lines: list[LineBox] = Field(default_factory=list)
    line_height: float | None = Field(default=None, gt=0)
    indent_first: float = 0.0
    align: Alignment = Alignment.LEFT
    is_justified: bool = False
    baseline_grid: float | None = None
    column_index: int = 0
    band_index: int = 0
    #: Khoảng trắng dọc ngay bên dưới element trước khi đụng element kế tiếp
    #: trong cùng cột. Đây là NGÂN SÁCH GIÃN NỞ của layout engine (docs/07).
    space_below: float = 0.0
    space_above: float = 0.0
    #: element này có bị cắt ngang bởi ranh giới cột/trang không
    continues_from: str | None = None
    continues_to: str | None = None


# --------------------------------------------------------------------------- #
# Element
# --------------------------------------------------------------------------- #


class ElementBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[A-Za-z0-9_.:-]+$")
    page: int = Field(ge=0)
    bbox: BBox
    reading_order: int = Field(ge=0)
    parent_id: str | None = None
    style: TextStyle | None = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    source_ref: SourceRef
    issues: list[Issue] = Field(default_factory=list)
    layout_hints: LayoutHints | None = None
    #: metadata tự do cho từng parser; KHÔNG được dùng để mang nghĩa bắt buộc
    extra: dict[str, str | float | int | bool] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _cap_confidence_by_tier(self) -> Self:
        ceiling = TIER_CONFIDENCE_CEILING.get(self.source_ref.tier, 1.0)
        if self.confidence > ceiling:
            object.__setattr__(self, "confidence", ceiling)
        return self


class TextElement(ElementBase):
    """Mọi element mang văn bản: paragraph, heading, caption, footnote, ..."""

    type: Literal[
        ElementType.TITLE,
        ElementType.AUTHOR,
        ElementType.AFFILIATION,
        ElementType.ABSTRACT,
        ElementType.KEYWORDS,
        ElementType.HEADING,
        ElementType.PARAGRAPH,
        ElementType.LIST_ITEM,
        ElementType.CAPTION,
        ElementType.FOOTNOTE,
        ElementType.HEADER,
        ElementType.FOOTER,
        ElementType.PAGE_NUMBER,
        ElementType.REFERENCE_ENTRY,
        ElementType.TOC_ENTRY,
        ElementType.CODE_BLOCK,
        ElementType.QUOTE,
        ElementType.UNKNOWN,
    ]
    content: list[Inline] = Field(default_factory=list)
    #: chỉ có nghĩa với HEADING (1..6)
    level: int | None = Field(default=None, ge=1, le=6)
    #: với CAPTION: element mà nó mô tả
    anchor_id: str | None = None
    language: str | None = None

    @property
    def text(self) -> str:
        return plain_text(self.content)

    @property
    def translatable_chars(self) -> int:
        return translatable_char_count(self.content)

    @model_validator(mode="after")
    def _heading_needs_level(self) -> Self:
        if self.type is ElementType.HEADING and self.level is None:
            object.__setattr__(self, "level", 1)
        return self


class CellBorders(BaseModel):
    model_config = ConfigDict(extra="forbid")

    top: float = 0.0
    right: float = 0.0
    bottom: float = 0.0
    left: float = 0.0
    color: Color | None = None


class TableCell(BaseModel):
    """Ô bảng. KHÔNG phải Element độc lập — nó sống bên trong TableElement."""

    model_config = ConfigDict(extra="forbid")

    id: str
    row: int = Field(ge=0)
    col: int = Field(ge=0)
    rowspan: int = Field(default=1, ge=1)
    colspan: int = Field(default=1, ge=1)
    bbox: BBox
    is_header: bool = False
    content: list[Inline] = Field(default_factory=list)
    align: Alignment = Alignment.LEFT
    valign: VAlign = VAlign.TOP
    style: TextStyle | None = None
    background: Color | None = None
    borders: CellBorders | None = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)

    @property
    def text(self) -> str:
        return plain_text(self.content)


class TableElement(ElementBase):
    type: Literal[ElementType.TABLE] = ElementType.TABLE
    n_rows: int = Field(ge=0)
    n_cols: int = Field(ge=0)
    cells: list[TableCell] = Field(default_factory=list)
    caption_id: str | None = None
    header_rows: int = 0
    #: bảng được nhận dạng có khung kẻ hay chỉ bằng whitespace/booktabs
    has_ruling: bool = False
    #: bảng bị cắt qua nhiều trang
    continues_to: str | None = None

    @model_validator(mode="after")
    def _grid_consistency(self) -> Self:
        """Bắt lỗi ô chồng nhau ngay ở IR — nếu để lọt, renderer sẽ sinh output
        vô nghĩa mà không ai biết vì sao."""
        if not self.cells or self.n_rows == 0 or self.n_cols == 0:
            return self
        occupied: set[tuple[int, int]] = set()
        for c in self.cells:
            for r in range(c.row, min(c.row + c.rowspan, self.n_rows)):
                for k in range(c.col, min(c.col + c.colspan, self.n_cols)):
                    if (r, k) in occupied:
                        raise ValueError(f"table {self.id}: ô chồng nhau tại ({r},{k}) do {c.id}")
                    occupied.add((r, k))
        expected = self.n_rows * self.n_cols
        if len(occupied) < expected:
            self.issues.append(
                Issue(
                    code=IssueCode.TABLE_HOLES,
                    severity=Severity.INFO,
                    element_id=self.id,
                    detail={"filled": len(occupied), "expected": expected},
                )
            )
        return self

    def cell_at(self, row: int, col: int) -> TableCell | None:
        for c in self.cells:
            if c.row <= row < c.row + c.rowspan and c.col <= col < c.col + c.colspan:
                return c
        return None


class FigureElement(ElementBase):
    type: Literal[ElementType.FIGURE] = ElementType.FIGURE
    asset_id: str | None = None
    caption_id: str | None = None
    alt_text: str | None = None
    #: figure là ảnh bitmap hay hình vector vẽ trực tiếp trên trang
    is_vector: bool = False
    #: text nằm BÊN TRONG hình (nhãn trục, chú thích). Dịch được nhưng cần
    #: image inpainting để thay — ngoài phạm vi MVP, xem docs/11.
    embedded_text_ids: list[str] = Field(default_factory=list)


class EquationElement(ElementBase):
    type: Literal[ElementType.EQUATION] = ElementType.EQUATION
    latex: str | None = None
    mathml: str | None = None
    source_glyphs: str | None = None
    image_asset_id: str | None = None
    display: bool = True
    numbered: bool = False
    number: str | None = None

    @model_validator(mode="after")
    def _has_representation(self) -> Self:
        if not (self.latex or self.mathml or self.image_asset_id or self.source_glyphs):
            self.issues.append(
                Issue(
                    code=IssueCode.EQUATION_NOT_RECOGNIZED,
                    severity=Severity.ERROR,
                    element_id=self.id,
                    message="không có biểu diễn nào cho công thức; vùng gốc sẽ được giữ nguyên",
                )
            )
        return self


class ListElement(ElementBase):
    type: Literal[ElementType.LIST] = ElementType.LIST
    marker_style: ListStyle = ListStyle.BULLET
    item_ids: list[str] = Field(default_factory=list)
    start: int = 1
    nesting_level: int = 0


Element: TypeAlias = Annotated[
    TextElement | TableElement | FigureElement | EquationElement | ListElement,
    Field(discriminator="type"),
]


# --------------------------------------------------------------------------- #
# Page
# --------------------------------------------------------------------------- #


class PageIR(BaseModel):
    model_config = ConfigDict(extra="forbid")

    number: int = Field(ge=0)
    size: Size
    #: rotation GỐC của trang; bbox trong IR đã khử rotation rồi. Giữ lại để
    #: renderer tái tạo trang cùng hướng.
    rotation: int = 0
    page_class: PageClass = PageClass.TEXT
    margins: Margins | None = None
    bands: list[Band] = Field(default_factory=list)
    columns: list[Column] = Field(default_factory=list)
    element_ids: list[str] = Field(default_factory=list)
    #: nền trang đã xoá text, giữ vector + ảnh — input của Strategy B (docs/07)
    background_asset_id: str | None = None
    render_asset_id: str | None = None
    reading_order_confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    issues: list[Issue] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Logical layer
# --------------------------------------------------------------------------- #


class LogicalNode(BaseModel):
    """Tầng semantic. Liên kết với tầng physical QUA ELEMENT ID, không lồng nhau.

    Lý do tách hai tầng: một section trải qua nhiều trang và nhiều cột nên không
    thể là cây theo trang; một figure thuộc section 3 về mặt logic nhưng nằm ở
    đầu trang 5 về mặt vật lý.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    type: LogicalType
    level: int = Field(default=0, ge=0, le=6)
    title: str | None = None
    element_refs: list[str] = Field(default_factory=list)
    children: list[LogicalNode] = Field(default_factory=list)
    numbering: str | None = None

    def walk(self):
        yield self
        for c in self.children:
            yield from c.walk()

    def path_to(self, element_id: str) -> list[LogicalNode] | None:
        """Đường từ gốc tới node chứa element — dùng làm CONTEXT khi dịch."""
        if element_id in self.element_refs:
            return [self]
        for c in self.children:
            if (sub := c.path_to(element_id)) is not None:
                return [self, *sub]
        return None


# --------------------------------------------------------------------------- #
# Asset & metadata
# --------------------------------------------------------------------------- #


class Asset(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    kind: AssetKind
    uri: str
    mime: str = "image/png"
    width: int | None = None
    height: int | None = None
    dpi: int | None = None
    sha256: str | None = None
    bytes: int | None = None


class DocumentMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_filename: str
    source_sha256: str | None = None
    n_pages: int = Field(ge=0)
    title: str | None = None
    authors: list[str] = Field(default_factory=list)
    lang_detected: str | None = None
    pdf_producer: str | None = None
    pdf_creator: str | None = None
    created_at: datetime | None = None


class DocumentProfile(BaseModel):
    """Kết quả của classifier — quyết định ParserPlan. Xem docs/01."""

    model_config = ConfigDict(extra="forbid")

    primary: PrimaryClass
    latex_origin: float = Field(default=0.0, ge=0.0, le=1.0)
    academic_score: float = Field(default=0.0, ge=0.0, le=1.0)
    native_text_usable: bool = True
    is_multi_column: bool = False
    n_columns: int = 1
    has_tables: bool = False
    has_equations: bool = False
    has_figures: bool = False
    has_code: bool = False
    scanned_page_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    signals: dict[str, float] = Field(default_factory=dict)


class CostRecord(BaseModel):
    """Chi phí thực tế, để kiểm chứng EscalationBudget đã hoạt động đúng."""

    model_config = ConfigDict(extra="forbid")

    cpu_ms: float = 0.0
    gpu_ms: float = 0.0
    vlm_pages: int = 0
    specialist_regions: int = 0
    ocr_pages: int = 0
    translation_input_chars: int = 0
    translation_tokens_in: int = 0
    translation_tokens_out: int = 0


# --------------------------------------------------------------------------- #
# Document
# --------------------------------------------------------------------------- #


class DocumentIR(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ir_version: str = IR_VERSION
    meta: DocumentMeta
    profile: DocumentProfile
    pages: list[PageIR] = Field(default_factory=list)
    #: element được lưu PHẲNG theo id, không lồng nhau. Cây quan hệ nằm ở
    #: parent_id (physical) và logical_root (semantic).
    elements: dict[str, Element] = Field(default_factory=dict)
    logical_root: LogicalNode | None = None
    assets: dict[str, Asset] = Field(default_factory=dict)
    issues: list[Issue] = Field(default_factory=list)
    cost: CostRecord = Field(default_factory=CostRecord)
    #: ngôn ngữ đích, chỉ có ở TranslatedIR
    target_lang: str | None = None

    # -- truy vấn ----------------------------------------------------------- #
    def in_reading_order(self) -> list[Element]:
        return sorted(self.elements.values(), key=lambda e: e.reading_order)

    def page_elements(self, page: int) -> list[Element]:
        return sorted(
            (e for e in self.elements.values() if e.page == page),
            key=lambda e: e.reading_order,
        )

    def by_type(self, t: ElementType) -> list[Element]:
        return [e for e in self.elements.values() if e.type is t]

    def logical_path(self, element_id: str) -> list[str]:
        """Ví dụ: ["3 Method", "3.1 Encoder"] — dùng làm context khi dịch."""
        if self.logical_root is None:
            return []
        path = self.logical_root.path_to(element_id)
        if path is None:
            return []
        return [n.title for n in path if n.title]

    # -- bất biến ----------------------------------------------------------- #
    @model_validator(mode="after")
    def _check_invariants(self) -> Self:
        major = self.ir_version.split(".")[0]
        if major != IR_VERSION.split(".")[0]:
            raise ValueError(f"ir_version không tương thích: {self.ir_version} != {IR_VERSION}")

        # I3: reading_order duy nhất
        orders = [e.reading_order for e in self.elements.values()]
        if len(orders) != len(set(orders)):
            dupes = {o for o in orders if orders.count(o) > 1}
            raise ValueError(f"reading_order trùng lặp: {sorted(dupes)[:10]}")

        # id trong page.element_ids phải tồn tại
        for p in self.pages:
            for eid in p.element_ids:
                if eid not in self.elements:
                    raise ValueError(f"page {p.number} tham chiếu element không tồn tại: {eid}")

        # parent_id phải tồn tại
        for e in self.elements.values():
            if e.parent_id and e.parent_id not in self.elements:
                raise ValueError(f"{e.id}.parent_id trỏ tới element không tồn tại: {e.parent_id}")
        return self

    def assert_same_skeleton(self, other: DocumentIR) -> None:
        """Bất biến I1: TranslatedIR phải có cùng tập element id.

        Gọi hàm này ngay sau translation. Nó biến 'mất nội dung khi dịch' —
        lỗi tệ nhất của hệ thống — thành một exception, không phải một trang thiếu chữ.
        """
        mine, theirs = set(self.elements), set(other.elements)
        if missing := mine - theirs:
            raise ValueError(f"TranslatedIR thiếu {len(missing)} element: {sorted(missing)[:10]}")
        if extra := theirs - mine:
            raise ValueError(f"TranslatedIR thừa {len(extra)} element: {sorted(extra)[:10]}")
        for eid in mine:
            a, b = self.elements[eid], other.elements[eid]
            if a.type is not b.type:
                raise ValueError(f"{eid}: type đổi {a.type} -> {b.type}")


LogicalNode.model_rebuild()
