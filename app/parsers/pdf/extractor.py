"""Native PDF extractor — đọc text + bbox + font bằng PyMuPDF.

Implement `NativeExtractor` protocol (app/domain/ports.py).
Tier: NATIVE — confidence ceiling = 1.0 (đọc trực tiếp từ PDF).

Strategy:
  - Dùng PyMuPDF page.get_text("dict") để lấy blocks → lines → spans
  - Mỗi span có: text, bbox, font name, font size, flags (bold/italic/mono)
  - RawExtraction.blocks chứa dict theo format PyMuPDF, để IR builder xử lý tiếp
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Sequence

import fitz

from app.domain.ir.enums import ParserTier
from app.domain.ir.geometry import BBox, Size
from app.domain.ir.models import Asset, Issue
from app.domain.document.text_quality import garbled_ratio, lexical_sanity
from app.domain.ports import ImageRef, NativeExtractor, PageSource, RawExtraction


@dataclass
class PyMuPDFPageSource:
    """Wrapper quanh fitz.Document implement PageSource protocol.

    Cho phép NativeExtractor làm việc qua interface abstract, không biết
    trực tiếp về fitz (P1).
    """

    doc: fitz.Document

    def __post_init__(self) -> None:
        # Truyền nhầm đường dẫn thay vì Document làm page_count() trả về len(str)
        # rồi vỡ ở tận .rect — báo lỗi ngay tại đây rẻ hơn nhiều.
        if isinstance(self.doc, (str, bytes)):
            raise TypeError(
                "PyMuPDFPageSource nhận fitz.Document, không phải đường dẫn. "
                "Dùng: PyMuPDFPageSource(fitz.open(path))"
            )

    def page_count(self) -> int:
        return len(self.doc)

    def page_size(self, index: int) -> Size:
        p = self.doc[index]
        r = p.rect
        return Size(width=r.width, height=r.height)

    def render(self, index: int, dpi: int = 150) -> ImageRef:
        p = self.doc[index]
        mat = fitz.Matrix(dpi / 72, dpi / 72)
        pix = p.get_pixmap(matrix=mat)
        w, h = pix.width, pix.height
        return ImageRef(uri=f"page_{index}.png", width=w, height=h, dpi=dpi)

    def crop(self, index: int, bbox: BBox, dpi: int = 150) -> ImageRef:
        p = self.doc[index]
        rect = fitz.Rect(bbox.x0, bbox.y0, bbox.x1, bbox.y1)
        mat = fitz.Matrix(dpi / 72, dpi / 72)
        pix = p.get_pixmap(matrix=mat, clip=rect)
        w, h = pix.width, pix.height
        return ImageRef(uri=f"page_{index}_crop.png", width=w, height=h, dpi=dpi)


class PyMuPDFExtractor:
    """NativeExtractor implementation dùng PyMuPDF."""

    tier = ParserTier.NATIVE

    def __init__(self, flag_bold: bool = True, flag_italic: bool = True, flag_mono: bool = True):
        self._flag_bold = flag_bold
        self._flag_italic = flag_italic
        self._flag_mono = flag_mono

    def extract(self, src: PageSource, page: int) -> RawExtraction:
        # Lấy size từ PageSource protocol
        size = src.page_size(page)

        # Truy cập trực tiếp fitz để đọc blocks
        if hasattr(src, "doc"):
            doc = src.doc  # type: ignore[union-attr]
        else:
            raise TypeError("PyMuPDFExtractor cần PyMuPDFPageSource")

        p = doc[page]

        # Lấy text blocks ở dạng dict
        text_dict = p.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE)
        blocks: list[dict] = []
        images: list[Asset] = []
        drawings: list[dict] = []
        links: list[dict] = []
        fonts_seen: set[str] = set()
        total_chars = 0
        type3_count = 0

        for block in text_dict.get("blocks", []):
            btype = block.get("type", -1)

            if btype == 0:  # text block
                block_out = {
                    "type": "text",
                    "bbox": list(block["bbox"]),
                    "number": block.get("number", 0),
                    "lines": [],
                }
                for line in block.get("lines", []):
                    line_out = {
                        "bbox": list(line["bbox"]),
                        "wmode": line.get("wmode", 0),
                        "spans": [],
                    }
                    for span in line.get("spans", []):
                        font = span.get("font", "")
                        span_size = span.get("size", 10.0)
                        flags = span.get("flags", 0)
                        color = span.get("color", 0)

                        fonts_seen.add(font)
                        text = span.get("text", "")
                        total_chars += len(text)

                        span_out = {
                            "text": text,
                            "bbox": list(span["bbox"]),
                            "font": font,
                            "size": round(span_size, 2),
                            "flags": flags,
                            "color": color,
                            "bold": bool(flags & self._flag_bold) if self._flag_bold else False,
                            "italic": bool(flags & self._flag_italic) if self._flag_italic else False,
                            "mono": bool(flags & self._flag_mono) if self._flag_mono else False,
                            "ascender": span.get("ascender", 0.85),
                            "descender": span.get("descender", -0.15),
                        }
                        line_out["spans"].append(span_out)
                    block_out["lines"].append(line_out)
                blocks.append(block_out)

            elif btype == 1:  # image block
                img = block
                asset = Asset(
                    id=f"p{page}_img_{img.get('number', len(images))}",
                    kind="image",
                    uri=f"p{page}_img_{len(images)}.png",
                    width=int(img.get("width", 0)),
                    height=int(img.get("height", 0)),
                )
                images.append(asset)
                blocks.append({
                    "type": "image",
                    "bbox": list(img["bbox"]),
                    "number": img.get("number", 0),
                    "asset_id": asset.id,
                })

        # Rotation
        rotation = p.rotation or 0

        # Chỉ số chất lượng text — đây là thứ quyết định có escalate OCR không,
        # nên phải đo thật chứ không để mặc định 1.0 (docs/02 §4.3).
        font_info = self._font_quality(doc, p)
        chars_by_font = self._chars_by_font(blocks)
        tounicode_cov, type3_ratio = self._weighted_font_quality(font_info, chars_by_font)
        page_text = self._plain_text(blocks)

        return RawExtraction(
            page=page,
            size=size,
            rotation=rotation,
            blocks=blocks,
            images=images,
            drawings=drawings,
            links=links,
            fonts=sorted(fonts_seen),
            char_count=total_chars,
            tounicode_coverage=tounicode_cov,
            lexical_sanity=lexical_sanity(page_text),
            type3_ratio=type3_ratio,
            garbled_ratio=garbled_ratio(page_text),
        )

    # -- chất lượng font -------------------------------------------------- #

    @staticmethod
    def _font_quality(doc: "fitz.Document", page: "fitz.Page") -> dict[str, tuple[bool, bool]]:
        """basefont (đã bỏ prefix subset) -> (map được sang Unicode, là Type3).

        QUAN TRỌNG — thiếu `ToUnicode` KHÔNG đồng nghĩa với text hỏng:

          Type1 / TrueType đơn giản  thiếu ToUnicode vẫn decode đúng qua encoding
                                     dựng sẵn của font. Gần như MỌI paper LaTeX
                                     rơi vào nhóm này (NimbusRomNo9L, CMSY...).
          Type0 (composite/CID)      thiếu ToUnicode thì get_text() trả về CID
                                     thô — đây mới là lỗi im lặng thật sự.
          Type3                      glyph là content stream, không có mã ký tự.

        Coi "thiếu ToUnicode" là hỏng sẽ đẩy toàn bộ tài liệu LaTeX sang OCR
        một cách vô ích. Với nhóm an toàn, `lexical_sanity` mới là chốt chặn
        (docs/01-classification.md §2).
        """
        out: dict[str, tuple[bool, bool]] = {}
        try:
            fonts = page.get_fonts(full=True)
        except Exception:  # noqa: BLE001 — PDF dị dạng: không chặn pipeline
            return {}

        for entry in fonts:
            try:
                xref, _ext, ftype, basefont = entry[0], entry[1], entry[2], entry[3]
                name = re.sub(r"^[A-Z]{6}\+", "", str(basefont))
                ftype_s = str(ftype)
                is_type3 = ftype_s == "Type3"

                has_tounicode = True
                try:
                    kind, _val = doc.xref_get_key(xref, "ToUnicode")
                    has_tounicode = kind != "null"
                except Exception:  # noqa: BLE001
                    has_tounicode = False

                # Chỉ font composite/Type3 mới thực sự cần ToUnicode.
                needs_tounicode = is_type3 or ftype_s.startswith("Type0")
                mappable = has_tounicode or not needs_tounicode
                out[name] = (mappable, is_type3)
            except Exception:  # noqa: BLE001 — bỏ qua entry hỏng, giữ phần còn lại
                continue
        return out

    @staticmethod
    def _chars_by_font(blocks: list[dict]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for b in blocks:
            if b.get("type") != "text":
                continue
            for line in b.get("lines", []):
                for span in line.get("spans", []):
                    name = re.sub(r"^[A-Z]{6}\+", "", span.get("font", ""))
                    counts[name] = counts.get(name, 0) + len(span.get("text", ""))
        return counts

    @staticmethod
    def _weighted_font_quality(
        font_info: dict[str, tuple[bool, bool]], chars_by_font: dict[str, int]
    ) -> tuple[float, float]:
        """Trọng số theo SỐ KÝ TỰ, không theo số font.

        Một font trang trí thiếu ToUnicode dùng cho 3 ký tự không nên kéo cả
        trang xuống; font body thiếu ToUnicode thì phải kéo.
        """
        total = sum(chars_by_font.values())
        if not total:
            return 1.0, 0.0
        ok = t3 = 0
        for name, n in chars_by_font.items():
            has_tu, is_t3 = font_info.get(name, (True, False))
            if has_tu:
                ok += n
            if is_t3:
                t3 += n
        return ok / total, t3 / total

    @staticmethod
    def _plain_text(blocks: list[dict]) -> str:
        parts: list[str] = []
        for b in blocks:
            if b.get("type") != "text":
                continue
            for line in b.get("lines", []):
                for span in line.get("spans", []):
                    parts.append(span.get("text", ""))
                parts.append(" ")
        return "".join(parts)
