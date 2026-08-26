"""Ports (hexagonal architecture) — hợp đồng giữa domain và thế giới bên ngoài.

Đây là nơi ba nguyên tắc kiến trúc được cưỡng chế BẰNG KIỂU DỮ LIỆU, không phải
bằng quy ước:

    P1  Understanding không phụ thuộc translation
        -> NativeExtractor/LayoutAnalyzer/RegionRecognizer không nhận TranslationConfig

    P2  Translation không biết PDF tồn tại
        -> TranslationProvider.translate() không có page, bbox, font trong signature

    P3  Renderer chỉ nhận Translated IR
        -> PdfRenderer.render() nhận DocumentIR + LayoutPlan, không nhận đường dẫn PDF gốc
           (nền trang, nếu cần, đi vào dưới dạng Asset do Understanding sinh ra)

Module này KHÔNG import pymupdf, torch, httpx, boto3. Nếu một ngày nào đó nó import,
CI sẽ fail (xem docs/00-overview.md §5).
"""

from __future__ import annotations

from typing import Literal, Protocol, Sequence, runtime_checkable

from pydantic import BaseModel, Field

from app.domain.ir.enums import ElementType, ParserTier, PrimaryClass
from app.domain.ir.geometry import BBox, Size
from app.domain.ir.inline import Inline
from app.domain.ir.models import Asset, DocumentIR, DocumentProfile, Issue

# --------------------------------------------------------------------------- #
# Kiểu dùng chung
# --------------------------------------------------------------------------- #


class ImageRef(BaseModel):
    """Tham chiếu tới ảnh đã render. KHÔNG mang bytes — bytes nằm trong storage."""

    uri: str
    width: int
    height: int
    dpi: int


class RegionCrop(BaseModel):
    element_id: str
    page: int
    bbox: BBox
    image: ImageRef
    context: dict[str, str] = Field(default_factory=dict)


class RegionResult(BaseModel):
    element_id: str
    kind: ElementType
    content: list[Inline] | None = None
    latex: str | None = None
    table_html: str | None = None
    bbox_refined: BBox | None = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    model: str = ""
    model_version: str = ""
    #: output gốc của model, giữ nguyên để debug và replay khi nâng cấp adapter
    raw: dict = Field(default_factory=dict)


class LayoutRegion(BaseModel):
    index: int
    label: str
    bbox: BBox
    order: int
    score: float = 1.0


class GateVerdict(BaseModel):
    decision: Literal["PASS", "ESCALATE", "FAIL"]
    score: float = Field(ge=0.0, le=1.0)
    reasons: list[str] = Field(default_factory=list)


class EscalationBudget(BaseModel):
    """Trần cứng. Không có nó, một PDF độc hại đẩy mọi trang lên tier đắt nhất."""

    max_vlm_pages: int = 10
    max_vlm_page_ratio: float = 0.30
    max_specialist_regions: int = 200
    max_gpu_seconds: float = 300.0
    on_exhausted: Literal["degrade", "fail_job"] = "degrade"


# --------------------------------------------------------------------------- #
# Understanding
# --------------------------------------------------------------------------- #


@runtime_checkable
class PageSource(Protocol):
    """Trừu tượng hoá file PDF. Đây là chỗ DUY NHẤT domain biết 'có một tài liệu
    nhiều trang'; nó không biết đó là PDF."""

    def page_count(self) -> int: ...
    def page_size(self, index: int) -> Size: ...
    def render(self, index: int, dpi: int) -> ImageRef: ...
    def crop(self, index: int, bbox: BBox, dpi: int) -> ImageRef: ...


@runtime_checkable
class Inspector(Protocol):
    def inspect(self, src: PageSource) -> tuple[DocumentProfile, list[Issue]]: ...


@runtime_checkable
class Classifier(Protocol):
    def classify(self, profile: DocumentProfile) -> PrimaryClass: ...


@runtime_checkable
class NativeExtractor(Protocol):
    """Tier 1. Trả về block thô cùng bbox, font, size ở mức ký tự."""

    tier: ParserTier

    def extract(self, src: PageSource, page: int) -> "RawExtraction": ...


class RawExtraction(BaseModel):
    page: int
    size: Size
    rotation: int = 0
    blocks: list[dict] = Field(default_factory=list)
    images: list[Asset] = Field(default_factory=list)
    drawings: list[dict] = Field(default_factory=list)
    links: list[dict] = Field(default_factory=list)
    fonts: list[str] = Field(default_factory=list)
    # Chỉ số chất lượng text — do adapter tier 1 đo, Inspector tiêu thụ.
    # Xem app/domain/document/text_quality.py.
    char_count: int = 0
    tounicode_coverage: float = 1.0
    lexical_sanity: float = 1.0
    type3_ratio: float = 0.0
    garbled_ratio: float = 0.0


@runtime_checkable
class LayoutAnalyzer(Protocol):
    """Tier 2. Có thể là thuật toán hình học thuần hoặc model GPU — cùng interface."""

    tier: ParserTier

    def analyze(self, image: ImageRef, hints: dict) -> list[LayoutRegion]: ...


@runtime_checkable
class RegionRecognizer(Protocol):
    """Tier 3/5. Table, formula, chart — VÀ CẢ VLM.

    VLM không có interface riêng: nó chỉ là một RegionRecognizer khác. Nhờ vậy
    bật/tắt VLM là thay implementation trong DI container, không phải sửa
    orchestrator (nguyên tắc P4).
    """

    kinds: frozenset[ElementType]
    tier: ParserTier

    def recognize(self, batch: Sequence[RegionCrop]) -> list[RegionResult]: ...


@runtime_checkable
class OcrEngine(Protocol):
    tier: ParserTier

    def ocr(self, batch: Sequence[ImageRef]) -> list[RegionResult]: ...


@runtime_checkable
class QualityGate(Protocol):
    def evaluate_page(self, extraction: RawExtraction, profile: DocumentProfile) -> GateVerdict: ...


# --------------------------------------------------------------------------- #
# Translation — chú ý: KHÔNG có page/bbox/font ở đâu cả (P2)
# --------------------------------------------------------------------------- #


class TranslationConfig(BaseModel):
    source_lang: str = "en"
    target_lang: str = "vi"
    domain: str | None = None
    glossary_version: str | None = None
    translate_references: bool = False
    translate_authors: bool = False
    translate_code_comments: bool = False
    protect_numbers: bool = False
    concurrency: int = 6
    temperature: float = 0.0
    max_retries: int = 2


class TranslationUnit(BaseModel):
    id: str
    text: str
    """Đã protect — chứa placeholder ⟦XN⟧."""
    element_type: ElementType
    logical_path: list[str] = Field(default_factory=list)
    doc_title: str | None = None
    doc_domain: str | None = None
    prev_tail: str | None = None
    next_head: str | None = None
    glossary: dict[str, str] = Field(default_factory=dict)
    placeholders: dict[str, str] = Field(default_factory=dict)
    do_not_translate: bool = False


class TranslatedUnit(BaseModel):
    id: str
    text: str
    from_cache: bool = False
    tokens_in: int = 0
    tokens_out: int = 0
    issues: list[Issue] = Field(default_factory=list)


@runtime_checkable
class TranslationProvider(Protocol):
    """Đổi từ API sang model local chỉ động vào adapter implement interface này."""

    name: str

    async def translate(
        self, batch: Sequence[TranslationUnit], cfg: TranslationConfig
    ) -> list[TranslatedUnit]: ...


@runtime_checkable
class TranslationMemory(Protocol):
    def lookup(self, units: Sequence[TranslationUnit], cfg: TranslationConfig) -> dict[str, str]: ...
    def store(self, pairs: Sequence[tuple[str, str]], cfg: TranslationConfig) -> None: ...


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


class RenderConfig(BaseModel):
    strategy: Literal["auto", "B_INPLACE", "B_PLUS", "B_PLUS_SPILL", "C_REFLOW"] = "auto"
    allow_extra_pages: bool = True
    min_font_size: float = 7.5
    max_font_shrink: float = 0.12
    embed_fonts: bool = True
    target_lang: str = "vi"


class LayoutPlan(BaseModel):
    """Kết quả của LayoutEngine — toạ độ, cỡ chữ, ngắt dòng, đã tính xong.

    Đây là artifact được validate TRƯỚC khi render (docs/08 §2) và được lưu lại
    để debug: bug layout được đọc bằng JSON, không phải bằng cách nheo mắt nhìn PDF.
    """

    pages: list[dict] = Field(default_factory=list)
    item_ids: list[str] = Field(default_factory=list)
    #: Element mà layout engine CỐ Ý không cho tham gia flow: header/footer/số
    #: trang (renderer vẽ lại tại vị trí gốc) và element không có text.
    #:
    #: Ghi ra đây thay vì để validator tự suy luận. Nếu validator phải đoán quy
    #: tắc loại trừ của engine thì hai bên sẽ trôi khỏi nhau, và completeness
    #: check — thứ đắt giá nhất của tầng validation — sẽ báo động giả cho đến
    #: khi không ai còn tin nó nữa.
    skipped_ids: list[str] = Field(default_factory=list)
    strategy_per_page: dict[int, str] = Field(default_factory=dict)
    extra_pages: list[int] = Field(default_factory=list)
    issues: list[Issue] = Field(default_factory=list)


@runtime_checkable
class LayoutEngine(Protocol):
    """Hàm THUẦN: IR vào, LayoutPlan ra. Không chạm PDF, không cần font thật để test."""

    def plan(self, ir: DocumentIR, cfg: RenderConfig) -> LayoutPlan: ...


class RenderReport(BaseModel):
    output_uri: str
    n_pages: int
    extra_pages: list[int] = Field(default_factory=list)
    fonts_embedded: list[str] = Field(default_factory=list)
    issues: list[Issue] = Field(default_factory=list)


@runtime_checkable
class PdfRenderer(Protocol):
    """Thợ vẽ: nhận toạ độ đã tính sẵn và đặt mực lên giấy. Đổi từ PyMuPDF sang
    pypdfium2 chỉ động vào tầng này."""

    name: str

    def render(self, ir: DocumentIR, plan: LayoutPlan, cfg: RenderConfig) -> RenderReport: ...


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


class QualityScore(BaseModel):
    structural: float = Field(ge=0.0, le=1.0)
    translation: float = Field(ge=0.0, le=1.0)
    layout: float = Field(ge=0.0, le=1.0)
    completeness: float = Field(ge=0.0, le=1.0)
    rendering: float = Field(ge=0.0, le=1.0)
    overall: float = Field(ge=0.0, le=1.0)
    per_page: dict[int, float] = Field(default_factory=dict)
    worst_pages: list[int] = Field(default_factory=list)
    blocking_issues: list[Issue] = Field(default_factory=list)
    #: Tên các tín hiệu KHÔNG đo được ở lần chạy này (LaBSE, SSIM, ...). Trọng
    #: số của chúng được chia lại cho các tín hiệu còn đo được, thay vì gán 1.0.
    #: Gán 1.0 cho thứ chưa đo là làm điểm đẹp giả, và điểm giả còn tệ hơn không
    #: có điểm: nó khiến người ta thôi kiểm tra.
    not_measured: list[str] = Field(default_factory=list)

    @property
    def verdict(self) -> str:
        if self.blocking_issues:
            return "needs_review"
        if self.overall >= 0.90:
            return "good"
        if self.overall >= 0.75:
            return "acceptable_with_warnings"
        if self.overall >= 0.60:
            return "retry_recommended"
        return "needs_review"


@runtime_checkable
class Validator(Protocol):
    """Kiểm tra và chấm điểm. KHÔNG được sửa nội dung."""

    name: str
    stage: Literal["pre_render", "post_render", "visual"]

    def validate(self, src: DocumentIR, tgt: DocumentIR, plan: LayoutPlan) -> list[Issue]: ...


@runtime_checkable
class Scorer(Protocol):
    def score(self, src: DocumentIR, tgt: DocumentIR, issues: Sequence[Issue]) -> QualityScore: ...
