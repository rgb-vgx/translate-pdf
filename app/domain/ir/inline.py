"""Inline content stream.

Nội dung text trong IR KHÔNG phải `str` mà là `list[Inline]`. Lý do — xem
docs/03-document-ir.md §1.2:

  1. Protected content (công thức, code, citation) nằm ở mức inline; nếu content là
     chuỗi phẳng thì việc bảo vệ chúng biến thành regex và không bao giờ đủ tin cậy.
  2. Style (bold/italic/superscript) nằm giữa câu và phải sống sót qua dịch.
  3. Renderer cần biết run nào phải đổi font (text -> font tiếng Việt, math -> giữ font toán).
"""

from __future__ import annotations

from typing import Annotated, Literal, Self, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .enums import InlineType, Script
from .geometry import BBox, Color


class TextStyle(BaseModel):
    """Style của một run hoặc mặc định của một element."""

    model_config = ConfigDict(extra="forbid")

    font_family: str | None = None
    #: Tên font gốc trong PDF, giữ nguyên cả prefix subset (`ABCDEF+CMR10`).
    #: Renderer cần chuỗi gốc để tra bảng thay font.
    raw_font_name: str | None = None
    size: float | None = Field(default=None, gt=0)
    bold: bool = False
    italic: bool = False
    monospace: bool = False
    small_caps: bool = False
    underline: bool = False
    strike: bool = False
    script: Script = Script.NORMAL
    color: Color | None = None
    letter_spacing: float = 0.0
    line_height: float | None = Field(default=None, gt=0)
    #: Hạng của cỡ chữ trong tài liệu (0 = lớn nhất). Do IR builder tính,
    #: dùng để suy heading level khi numbering không có.
    size_rank: int = 0

    def merged_with(self, base: TextStyle | None) -> TextStyle:
        """Trộn style của run lên style mặc định của element."""
        if base is None:
            return self
        data = base.model_dump()
        data.update({k: v for k, v in self.model_dump(exclude_unset=True).items() if v is not None})
        return TextStyle(**data)


class _InlineBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: bbox của run trên trang gốc. None khi run được sinh ra sau khi dịch.
    bbox: BBox | None = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class InlineText(_InlineBase):
    """Đoạn text thường — đây là thứ DUY NHẤT được dịch."""

    kind: Literal[InlineType.TEXT] = InlineType.TEXT
    text: str
    style: TextStyle | None = None


class InlineMath(_InlineBase):
    """Công thức trong dòng. `latex` là bất biến qua toàn bộ pipeline."""

    kind: Literal[InlineType.MATH] = InlineType.MATH
    latex: str | None = None
    mathml: str | None = None
    #: chuỗi glyph gốc lấy từ PDF — dùng để debug và làm fallback hiển thị
    source_glyphs: str | None = None
    #: crop ảnh của công thức; fallback an toàn khi không có latex
    image_asset_id: str | None = None
    display: bool = False

    @model_validator(mode="after")
    def _has_some_representation(self) -> Self:
        if not (self.latex or self.mathml or self.image_asset_id or self.source_glyphs):
            raise ValueError("InlineMath phải có ít nhất một biểu diễn")
        return self


class InlineCode(_InlineBase):
    kind: Literal[InlineType.CODE] = InlineType.CODE
    text: str
    language: str | None = None


class InlineLink(_InlineBase):
    """Text hiển thị được dịch; `uri` thì không."""

    kind: Literal[InlineType.LINK] = InlineType.LINK
    text: str
    uri: str
    style: TextStyle | None = None


class InlineCitation(_InlineBase):
    """Trích dẫn: `[12]`, `(Vaswani et al., 2017)`.

    `raw` được giữ nguyên khi render. `keys` trỏ tới id của reference_entry
    để kiểm tra tính toàn vẹn trích dẫn ở bước validation.
    """

    kind: Literal[InlineType.CITATION] = InlineType.CITATION
    raw: str
    keys: list[str] = Field(default_factory=list)


class InlineCrossRef(_InlineBase):
    """Tham chiếu chéo: "Figure 3", "Table 2", "Section 4.1", "Eq. (7)".

    KHÁC với citation: phần nhãn ĐƯỢC bản địa hoá ("Figure" -> "Hình") còn phần
    số thì không. Vì vậy ta tách `label` và `number` thay vì giữ nguyên `raw`.
    """

    kind: Literal[InlineType.CROSS_REF] = InlineType.CROSS_REF
    raw: str
    ref_kind: Literal["figure", "table", "section", "equation", "algorithm", "listing", "appendix"]
    number: str
    target_id: str | None = None


class InlineFootnoteMark(_InlineBase):
    kind: Literal[InlineType.FOOTNOTE_MARK] = InlineType.FOOTNOTE_MARK
    marker: str
    footnote_id: str | None = None


class InlineLineBreak(_InlineBase):
    """Ngắt dòng CỨNG (ví dụ trong địa chỉ tác giả). Ngắt dòng do wrap KHÔNG
    được biểu diễn ở đây — đó là việc của layout engine."""

    kind: Literal[InlineType.LINE_BREAK] = InlineType.LINE_BREAK


Inline: TypeAlias = Annotated[
    InlineText
    | InlineMath
    | InlineCode
    | InlineLink
    | InlineCitation
    | InlineCrossRef
    | InlineFootnoteMark
    | InlineLineBreak,
    Field(discriminator="kind"),
]


# --------------------------------------------------------------------------- #
# Tiện ích
# --------------------------------------------------------------------------- #


def plain_text(content: list[Inline]) -> str:
    """Nối thành chuỗi đọc được (cho regex, log, language detection).

    KHÔNG dùng kết quả này làm input cho translation — dùng
    app.translation.placeholders.protect() thay thế.
    """
    out: list[str] = []
    for run in content:
        match run:
            case InlineText() | InlineCode() | InlineLink():
                out.append(run.text)
            case InlineMath():
                out.append(run.latex or run.source_glyphs or "≪1")
            case InlineCitation() | InlineCrossRef():
                out.append(run.raw)
            case InlineFootnoteMark():
                out.append(run.marker)
            case InlineLineBreak():
                out.append("\n")
    return "".join(out)


def translatable_char_count(content: list[Inline]) -> int:
    """Số ký tự thực sự sẽ đi qua translation engine."""
    return sum(len(r.text) for r in content if isinstance(r, (InlineText, InlineLink)))
