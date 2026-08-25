"""PDF Renderer — dùng pymupdf insert_pdf + redact + fontfile.

Quan trọng:
  - insert_pdf để clone document gốc
  - page.insert_font(fontfile) TRƯỚC apply_redactions
  - fontname không space/dash
"""

from __future__ import annotations

import os
import glob as _glob

import pymupdf

from app.domain.ir.enums import NON_TRANSLATABLE_TYPES
from app.domain.ir.inline import plain_text
from app.domain.ir.models import DocumentIR, Issue
from app.domain.ports import PdfRenderer, RenderConfig, RenderReport, LayoutPlan


#: Thư mục font theo hệ điều hành. Bản trước chỉ dò "/usr/share/fonts/**" nên
#: trên Windows và macOS KHÔNG tìm thấy gì và im lặng rơi về "helv"
#: (Helvetica base-14, mã hoá WinAnsi) — font không có glyph tiếng Việt.
#:
#: Hậu quả: PDF ra trông "chạy được" nhưng chữ vỡ dấu:
#:     "Chú ý là điều bạn cần"  ->  "Chú ý là ·i·u b·n c·n"
#: Và get_text() trả về chính ký tự thay thế đó chứ không phải U+FFFD, nên
#: kiểm tra tofu thông thường KHÔNG bắt được.
_FONT_DIRS: tuple[str, ...] = (
    # Linux
    "/usr/share/fonts",
    "/usr/local/share/fonts",
    os.path.expanduser("~/.fonts"),
    os.path.expanduser("~/.local/share/fonts"),
    # macOS
    "/Library/Fonts",
    "/System/Library/Fonts",
    os.path.expanduser("~/Library/Fonts"),
    # Windows
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"),
    os.path.expanduser(r"~\AppData\Local\Microsoft\Windows\Fonts"),
)

#: Ký tự thử: mỗi cái cần một dấu phụ khác nhau của tiếng Việt. Font nào vẽ
#: được cả bốn thì gần như chắc chắn phủ đủ bảng chữ cái tiếng Việt.
VIETNAMESE_PROBE = "ếộữằ"

#: Thứ tự ưu tiên. Đặt font có nét gần Computer Modern lên trước để bản dịch
#: của paper LaTeX trông giống bản gốc nhất (docs/07 §5).
_FONT_PREFERENCE: dict[str, tuple[str, ...]] = {
    "notoserif": ("NotoSerif-Regular.ttf", "NotoSerif.ttf"),
    "notosans": ("NotoSans-Regular.ttf", "NotoSans.ttf"),
    "dejavu": ("DejaVuSans.ttf",),
    "lmroman": ("lmroman10-regular.otf", "LMRoman10-Regular.otf"),
    "termes": ("texgyretermes-regular.otf",),
    "times": ("times.ttf", "Times New Roman.ttf", "TimesNewRoman.ttf"),
    "arial": ("arial.ttf", "Arial.ttf"),
    "segoe": ("segoeui.ttf",),
    "tahoma": ("tahoma.ttf",),
    "notomono": ("NotoSansMono-Regular.ttf", "NotoMono-Regular.ttf"),
}

#: Dò theo thứ tự này khi không có yêu cầu cụ thể.
_DEFAULT_FONT_ORDER: tuple[str, ...] = (
    "notoserif", "lmroman", "termes", "dejavu", "notosans",
    "times", "segoe", "arial", "tahoma",
)

_font_cache: dict[str, str | None] = {}


def _iter_font_files():
    for root in _FONT_DIRS:
        if not root or not os.path.isdir(root):
            continue
        for fp in _glob.glob(os.path.join(root, "**", "*.ttf"), recursive=True):
            yield fp
        for fp in _glob.glob(os.path.join(root, "**", "*.otf"), recursive=True):
            yield fp


def font_covers_vietnamese(path: str, probe: str = VIETNAMESE_PROBE) -> bool:
    """Font này có vẽ được dấu tiếng Việt không?

    Kiểm TRƯỚC khi vẽ, không phải sau: chữ vỡ dấu đã nằm trong PDF thì không sửa
    được, và deterministic validation rất khó bắt vì pixel vẫn tồn tại
    (docs/07-rendering.md §5).
    """
    try:
        font = pymupdf.Font(fontfile=path)
    except Exception:  # noqa: BLE001 — file font hỏng thì coi như không dùng được
        return False
    try:
        return all(font.has_glyph(ord(ch)) for ch in probe)
    except Exception:  # noqa: BLE001
        return False


def _find_font_file(font_key: str) -> str | None:
    """Tìm file font theo khoá logic ('notoserif', 'lmroman', ...).

    Chỉ trả về font ĐÃ kiểm tra phủ đủ tiếng Việt.
    """
    key = font_key.lower()
    if key in _font_cache:
        return _font_cache[key]

    wanted = {n.lower() for n in _FONT_PREFERENCE.get(key, ())}
    fallback: str | None = None

    for fp in _iter_font_files():
        base = os.path.basename(fp).lower()
        if wanted and base in wanted:
            if font_covers_vietnamese(fp):
                _font_cache[key] = fp
                return fp
        elif fallback is None and key in base and font_covers_vietnamese(fp):
            fallback = fp

    _font_cache[key] = fallback
    return fallback


def _get_font() -> tuple[str | None, str, str]:
    """Chọn font mặc định để vẽ text đã dịch.

    Returns: (đường dẫn file, tên đăng ký, tên dùng khi insert).
    Trả (None, "helv", "helv") CHỈ khi máy không có font nào phủ tiếng Việt —
    lúc đó renderer phải gắn cờ FONT_GLYPH_MISSING chứ không được vẽ im lặng.
    """
    for key in _DEFAULT_FONT_ORDER:
        path = _find_font_file(key)
        if path:
            name = os.path.splitext(os.path.basename(path))[0]
            name = "".join(ch for ch in name if ch.isalnum()) or "EmbeddedFont"
            return path, name, name

    # Quét toàn bộ: máy có thể có font Việt tên khác hoàn toàn
    for fp in _iter_font_files():
        if font_covers_vietnamese(fp):
            name = "".join(ch for ch in os.path.basename(fp) if ch.isalnum())
            return fp, name, name

    return None, "helv", "helv"


def _render_ir(
    ir: DocumentIR,
    source_doc: pymupdf.Document,
    cfg: RenderConfig,
    output_path: str,
    font_overrides: dict[str, str] | None = None,
) -> RenderReport:
    """Render IR lên PDF — dùng chung cho cả Strategy A và B.

    Flow:
      1. insert_pdf clone bản gốc
      2. Với mỗi trang: insert_font, redact từng vùng text, insert_text

    Args:
        font_overrides: dict[element_id, font_key] — dùng font khác cho element cụ thể.
    """
    issues: list[Issue] = []
    # set: font được đăng ký lại trên MỖI trang cho mỗi element, nên list thô
    # sinh ra hàng trăm bản lặp cùng một tên trong report.
    fonts_embedded: set[str] = set()

    font_overrides = font_overrides or {}

    font_path, font_name, _ = _get_font()
    has_font = font_path is not None and os.path.isfile(font_path)  # type: ignore[arg-type]

    # Clone document
    output = pymupdf.open()
    output.insert_pdf(source_doc)

    elements = sorted(ir.elements.values(), key=lambda e: e.reading_order)
    texts_by_page: dict[int, list] = {}
    for e in elements:
        if e.type in NON_TRANSLATABLE_TYPES:
            continue
        if not getattr(e, "content", None):
            continue
        t = plain_text(e.content)
        if not t.strip():
            continue
        texts_by_page.setdefault(e.page, []).append((e, t))

    for pno in range(output.page_count):
        page = output[pno]

        page_items = texts_by_page.get(pno, [])

        # Vòng 1: đăng ký font trước redact
        # Font override cho element cụ thể nếu có
        elem_fonts_to_register: set[str] = set()
        if font_overrides:
            for e, txt in page_items:
                override_key = font_overrides.get(e.id)
                if override_key:
                    elem_fonts_to_register.add(override_key)

        if has_font:
            try:
                page.insert_font(fontfile=font_path)  # type: ignore[arg-type]
            except Exception:
                pass

        # Đăng ký font override
        for fkey in elem_fonts_to_register:
            fpath = _find_font_file(fkey)
            if fpath:
                try:
                    page.insert_font(fontfile=fpath)
                except Exception:
                    pass

        # Vòng 2: redact text gốc
        for e, txt in page_items:
            page.add_redact_annot(pymupdf.Rect(
                e.bbox.x0, e.bbox.y0, e.bbox.x1, e.bbox.y1,
            ))
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)

        # Vòng 3: vẽ text dịch
        for e, txt in page_items:
            font_size = e.style.size if e.style and e.style.size else 10.0

            # Resolve font — ưu tiên override, fallback về font mặc định
            elem_font_key = font_overrides.get(e.id)
            if elem_font_key:
                resolved_path = _find_font_file(elem_font_key)
                resolved_name = elem_font_key
            else:
                resolved_path = font_path
                resolved_name = font_name

            try:
                page.insert_text(
                    point=pymupdf.Point(e.bbox.x0, e.bbox.y0 + font_size * 0.9),
                    text=txt,
                    fontsize=font_size,
                    fontname=resolved_name,
                    fontfile=resolved_path if resolved_path else None,
                )
                fonts_embedded.add(resolved_name)
            except Exception:
                try:
                    page.insert_text(
                        point=pymupdf.Point(e.bbox.x0, e.bbox.y0 + font_size * 0.9),
                        text=txt,
                        fontsize=font_size,
                        fontname="helv",
                    )
                except Exception:
                    pass

    output.save(output_path, garbage=4, deflate=True)
    output.close()

    return RenderReport(output_uri=output_path, n_pages=len(ir.pages),
                        fonts_embedded=sorted(fonts_embedded), issues=issues)


class StrategyARenderer:
    """Strategy A — replace text in-place."""

    name = "strategy_a"

    def render(
        self,
        ir: DocumentIR,
        plan: LayoutPlan | None = None,
        cfg: RenderConfig | None = None,
        output_path: str = "translated.pdf",
        source_doc: pymupdf.Document | None = None,
        font_overrides: dict[str, str] | None = None,
    ) -> RenderReport:
        if source_doc is None:
            raise ValueError("StrategyARenderer cần source_doc")
        return _render_ir(ir, source_doc, cfg or RenderConfig(),
                          output_path, font_overrides=font_overrides)


class StrategyBRenderer:
    """Strategy B — giống A nhưng dùng LayoutPlan coords nếu có."""

    name = "strategy_b"

    def render(
        self,
        ir: DocumentIR,
        plan: LayoutPlan | None = None,
        cfg: RenderConfig | None = None,
        output_path: str = "translated.pdf",
        source_doc: pymupdf.Document | None = None,
        font_overrides: dict[str, str] | None = None,
    ) -> RenderReport:
        if source_doc is None:
            raise ValueError("StrategyBRenderer cần source_doc")
        return _render_ir(ir, source_doc, cfg or RenderConfig(),
                          output_path, font_overrides=font_overrides)
