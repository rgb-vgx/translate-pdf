"""Chính sách thay font khi render bản dịch.

Thiết kế: docs/07-rendering.md §5

Vấn đề cụ thể: một paper LaTeX dùng subset `CMR10` chứa đúng những glyph bài báo
cần — KHÔNG có `ế`, `ộ`, `ữ`, `ằ`. Không thể tái sử dụng font gốc cho tiếng Việt.

Đây là lý do `latex_origin` từ docs/01 hữu ích: biết trước ở bước classification
để chuẩn bị font thay thế, thay vì phát hiện lúc render và không kịp xử lý.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from app.domain.ir.enums import IssueCode, Severity
from app.domain.ir.inline import TextStyle
from app.domain.ir.models import Issue

#: Prefix subset của PDF: "ABCDEF+CMR10" -> "CMR10"
_SUBSET_PREFIX = re.compile(r"^[A-Z]{6}\+")


#: Hậu tố kiểu dáng, gồm cả dạng rút gọn 4 ký tự của font URW/PostScript
#: ("NimbusRomNo9L-Regu", "-Medi", "-Ital"). Thiếu các dạng rút gọn này thì
#: SUBSTITUTION_TABLE tra trượt và entry tương ứng thành code chết.
_STYLE_SUFFIX = re.compile(
    r"[-_,](Regular|Regu|Roman|Book|Medium|Medi|Italic|Ital|Oblique|Obli|"
    r"Bold|Bd|Light|Ligh|Semibold|Demi)$",
    re.I,
)


def normalize_font_name(raw: str | None) -> str:
    """Bỏ prefix subset và hậu tố kiểu dáng: 'CTAILX+NimbusRomNo9L-Regu' -> 'NimbusRomNo9L'."""
    if not raw:
        return ""
    name = _SUBSET_PREFIX.sub("", raw)
    # Lặp: font có thể mang hai hậu tố ("-BoldItalic" đã tách sẵn bằng dấu)
    for _ in range(2):
        stripped = _STYLE_SUFFIX.sub("", name)
        if stripped == name:
            break
        name = stripped
    return name.strip()


@dataclass(frozen=True)
class FontFace:
    key: str
    family: str
    file: str
    bold: bool = False
    italic: bool = False
    monospace: bool = False
    #: khoảng Unicode được hỗ trợ, dùng để kiểm tra glyph coverage rẻ tiền
    supports_vietnamese: bool = True

    def missing_glyphs(self, text: str) -> set[str]:
        """Trả về các ký tự font không vẽ được.

        Production: tra `cmap` thật bằng fontTools. Ở đây xấp xỉ theo cờ
        `supports_vietnamese` — đủ để thuật toán chọn font được test bằng số.
        """
        if self.supports_vietnamese:
            return set()
        missing: set[str] = set()
        for ch in text:
            if ord(ch) < 0x0100:
                continue
            decomposed = unicodedata.normalize("NFD", ch)
            if any(unicodedata.combining(c) for c in decomposed) or ord(ch) > 0x024F:
                missing.add(ch)
        return missing


# --------------------------------------------------------------------------- #
# Bảng thay font
# --------------------------------------------------------------------------- #

#: Computer Modern -> Latin Modern là món quà lớn cho academic PDF: Latin Modern
#: là bản mở rộng Unicode CHÍNH THỨC của Computer Modern, cùng thiết kế chữ, có
#: đủ tiếng Việt. Bản dịch trông gần như y hệt bản gốc.
SUBSTITUTION_TABLE: dict[str, str] = {
    # Computer Modern -> Latin Modern
    "CMR10": "lmroman", "CMR12": "lmroman", "CMR9": "lmroman", "CMR8": "lmroman",
    "CMR7": "lmroman", "CMR17": "lmroman",
    "CMBX10": "lmroman-bold", "CMBX12": "lmroman-bold", "CMBX9": "lmroman-bold",
    "CMTI10": "lmroman-italic", "CMTI12": "lmroman-italic",
    "CMSS10": "lmsans", "CMSS12": "lmsans", "CMSSBX10": "lmsans-bold",
    "CMTT10": "lmmono", "CMTT9": "lmmono", "CMTT8": "lmmono",
    # Latin Modern đã sẵn sàng
    "LMRoman10": "lmroman", "LMRoman12": "lmroman", "LMSans10": "lmsans",
    "LMMono10": "lmmono",
    # Times family
    "NimbusRomNo9L": "termes", "TeXGyreTermes": "termes", "TimesNewRoman": "termes",
    "Times": "termes", "Times-Roman": "termes", "XCharter": "termes",
    "ptmr8t": "termes", "ptmb8t": "termes-bold",
    # Helvetica family
    "Helvetica": "heros", "Arial": "heros", "ArialMT": "heros",
    "NimbusSanL": "heros", "TeXGyreHeros": "heros", "phvr8t": "heros",
    # Palatino
    "URWPalladioL": "pagella", "Palatino": "pagella", "TeXGyrePagella": "pagella",
    # Mono
    "Courier": "notomono", "CourierNew": "notomono", "pcrr8t": "notomono",
}

#: Font toán học: KHÔNG thay. Công thức không chứa tiếng Việt, và đổi font toán
#: làm hỏng vị trí tương đối của ký hiệu.
MATH_FONT_RE = re.compile(
    r"CMMI|CMSY|CMEX|MSAM|MSBM|EUSM|EUFM|LatinModernMath|LMMath|"
    r"(STIX|XITS|TeXGyre).*Math|CambriaMath|Symbol|Euclid",
    re.I,
)

FONT_REGISTRY: dict[str, FontFace] = {
    "lmroman": FontFace("lmroman", "Latin Modern Roman", "lmroman10-regular.otf"),
    "lmroman-bold": FontFace("lmroman-bold", "Latin Modern Roman", "lmroman10-bold.otf", bold=True),
    "lmroman-italic": FontFace("lmroman-italic", "Latin Modern Roman", "lmroman10-italic.otf", italic=True),
    "lmsans": FontFace("lmsans", "Latin Modern Sans", "lmsans10-regular.otf"),
    "lmsans-bold": FontFace("lmsans-bold", "Latin Modern Sans", "lmsans10-bold.otf", bold=True),
    "lmmono": FontFace("lmmono", "Latin Modern Mono", "lmmono10-regular.otf", monospace=True),
    "termes": FontFace("termes", "TeX Gyre Termes", "texgyretermes-regular.otf"),
    "termes-bold": FontFace("termes-bold", "TeX Gyre Termes", "texgyretermes-bold.otf", bold=True),
    "heros": FontFace("heros", "TeX Gyre Heros", "texgyreheros-regular.otf"),
    "pagella": FontFace("pagella", "TeX Gyre Pagella", "texgyrepagella-regular.otf"),
    "notoserif": FontFace("notoserif", "Noto Serif", "NotoSerif-Regular.ttf"),
    "notosans": FontFace("notosans", "Noto Sans", "NotoSans-Regular.ttf"),
    "notomono": FontFace("notomono", "Noto Sans Mono", "NotoSansMono-Regular.ttf"),
}

#: Chuỗi dự phòng theo ngôn ngữ đích.
FALLBACK_CHAIN: dict[str, list[str]] = {
    "vi": ["notoserif", "notosans", "lmroman"],
    "en": ["notoserif", "notosans"],
}

_SERIF_HINTS = ("roman", "serif", "times", "georgia", "garamond", "minion", "charter", "cm")
_SANS_HINTS = ("sans", "helvetica", "arial", "calibri", "verdana", "futura")
_MONO_HINTS = ("mono", "courier", "consolas", "menlo", "tt")


@dataclass
class ResolvedFont:
    face: FontFace
    issues: list[Issue] = field(default_factory=list)
    is_math: bool = False
    substituted_from: str | None = None


def resolve_font(style: TextStyle | None, text: str, *, lang: str = "vi") -> ResolvedFont:
    """Chọn font để vẽ `text`, kiểm tra glyph coverage TRƯỚC khi vẽ.

    Ô vuông tofu trong PDF là lỗi không sửa được sau khi render, và deterministic
    validation khó bắt (pixel có tồn tại, chỉ là sai ký tự). Chi phí kiểm tra
    trước chỉ là một phép tra cmap.
    """
    raw = (style.raw_font_name if style else None) or (style.font_family if style else None)
    name = normalize_font_name(raw)

    if name and MATH_FONT_RE.search(name):
        face = FONT_REGISTRY["lmroman"]
        return ResolvedFont(face=face, is_math=True)

    key = SUBSTITUTION_TABLE.get(name) or _guess_by_shape(name, style)
    face = FONT_REGISTRY.get(key, FONT_REGISTRY["notoserif"])

    issues: list[Issue] = []
    substituted_from = name or None

    missing = face.missing_glyphs(text)
    if missing:
        for fb_key in FALLBACK_CHAIN.get(lang, FALLBACK_CHAIN["en"]):
            fb = FONT_REGISTRY[fb_key]
            if not fb.missing_glyphs(text):
                issues.append(
                    Issue(code=IssueCode.FONT_SUBSTITUTED, severity=Severity.INFO,
                          message=f"{face.family} -> {fb.family}",
                          detail={"from": face.key, "to": fb.key})
                )
                return ResolvedFont(face=fb, issues=issues, substituted_from=substituted_from)
        issues.append(
            Issue(code=IssueCode.FONT_GLYPH_MISSING, severity=Severity.ERROR,
                  message=f"{face.family} thiếu glyph: {''.join(sorted(missing))[:20]}",
                  detail={"font": face.key, "n_missing": len(missing)})
        )
    return ResolvedFont(face=face, issues=issues, substituted_from=substituted_from)


def _guess_by_shape(name: str, style: TextStyle | None) -> str:
    low = name.lower()
    if style and style.monospace or any(h in low for h in _MONO_HINTS):
        return "notomono"
    if any(h in low for h in _SANS_HINTS):
        return "notosans"
    if any(h in low for h in _SERIF_HINTS):
        return "notoserif"
    return "notoserif"
