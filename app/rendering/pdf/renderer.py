"""PDF Renderer — dùng pymupdf insert_pdf + redact + fontfile.

Quan trọng:
  - insert_pdf để clone document gốc
  - page.insert_font(fontfile) TRƯỚC apply_redactions
  - fontname không space/dash
"""

from __future__ import annotations

import os
import glob as _glob

import pymupdf as fitz

from app.domain.ir.enums import NON_TRANSLATABLE_TYPES
from app.domain.ir.inline import plain_text
from app.domain.ir.models import DocumentIR, Issue
from app.domain.ports import PdfRenderer, RenderConfig, RenderReport, LayoutPlan


def _get_font() -> tuple[str | None, str, str]:
    """Tìm font DejaVuSans hoặc NotoSans trên hệ thống.
    Returns: (font_path, font_name_without_space, font_name_for_insert)
    """
    candidates = [
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "DejaVuSans"),
    ]
    # Thêm các font fallback
    for fp in _glob.glob("/usr/share/fonts/**/NotoSans-Regular.ttf", recursive=True):
        candidates.append((fp, "NotoSansRegular"))
        break
    for fp in _glob.glob("/usr/share/fonts/**/*.ttf", recursive=True):
        fn = fp.lower()
        if "dejavusans.ttf" in fn:
            candidates.insert(0, (fp, "DejaVuSans"))
            break

    for path, name in candidates:
        if os.path.isfile(path):
            return path, name, name
    return None, "helv", "helv"


def _find_font_file(font_key: str) -> str | None:
    """Tìm file font trên hệ thống từ font_key (ví dụ 'notosans', 'dejavu')."""
    key_lower = font_key.lower()

    # Danh sách các file font cần tìm ưu tiên
    priority_files = {
        "notosans": ["NotoSans-Regular.ttf", "NotoSansCJK-Regular.ttc"],
        "notoserif": ["NotoSerif-Regular.ttf"],
        "notomono": ["NotoMono-Regular.ttf"],
        "dejavu": ["DejaVuSans.ttf"],
    }

    # Ưu tiên match đúng tên file
    for pattern in priority_files.get(key_lower, []):
        for fp in _glob.glob(f"/usr/share/fonts/**/{pattern}", recursive=True):
            if os.path.isfile(fp):
                return fp

    # Fallback: partial match với Regular
    for fp in _glob.glob("/usr/share/fonts/**/*.ttf", recursive=True):
        fn = fp.lower()
        if key_lower in fn and "regular" in fn and "old" not in fn and "arabian" not in fn:
            return fp
    for fp in _glob.glob("/usr/share/fonts/**/*.otf", recursive=True):
        fn = fp.lower()
        if key_lower in fn and "regular" in fn:
            return fp

    # Fallback cuối: partial match bất kỳ
    for fp in _glob.glob("/usr/share/fonts/**/*.ttf", recursive=True):
        if key_lower in fp.lower() and "old" not in fp.lower():
            return fp
    return None


def _render_ir(
    ir: DocumentIR,
    source_doc: fitz.Document,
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
    fonts_embedded: list[str] = []

    font_overrides = font_overrides or {}

    font_path, font_name, _ = _get_font()
    has_font = font_path is not None and os.path.isfile(font_path)  # type: ignore[arg-type]

    # Clone document
    output = fitz.open()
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
            page.add_redact_annot(fitz.Rect(
                e.bbox.x0, e.bbox.y0, e.bbox.x1, e.bbox.y1,
            ))
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)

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
                    point=fitz.Point(e.bbox.x0, e.bbox.y0 + font_size * 0.9),
                    text=txt,
                    fontsize=font_size,
                    fontname=resolved_name,
                    fontfile=resolved_path if resolved_path else None,
                )
                fonts_embedded.append(resolved_name)
            except Exception:
                try:
                    page.insert_text(
                        point=fitz.Point(e.bbox.x0, e.bbox.y0 + font_size * 0.9),
                        text=txt,
                        fontsize=font_size,
                        fontname="helv",
                    )
                except Exception:
                    pass

    output.save(output_path, garbage=4, deflate=True)
    output.close()

    return RenderReport(output_uri=output_path, n_pages=len(ir.pages),
                        fonts_embedded=fonts_embedded, issues=issues)


class StrategyARenderer:
    """Strategy A — replace text in-place."""

    name = "strategy_a"

    def render(
        self,
        ir: DocumentIR,
        plan: LayoutPlan | None = None,
        cfg: RenderConfig | None = None,
        output_path: str = "translated.pdf",
        source_doc: fitz.Document | None = None,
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
        source_doc: fitz.Document | None = None,
        font_overrides: dict[str, str] | None = None,
    ) -> RenderReport:
        if source_doc is None:
            raise ValueError("StrategyBRenderer cần source_doc")
        return _render_ir(ir, source_doc, cfg or RenderConfig(),
                          output_path, font_overrides=font_overrides)
