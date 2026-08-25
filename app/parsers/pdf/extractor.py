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
from io import BytesIO
from pathlib import Path
from typing import Sequence

import pymupdf

from app.domain.ir.enums import IssueCode, ParserTier, Severity
from app.domain.ir.geometry import BBox, Size
from app.domain.ir.models import Asset, Issue
from app.domain.document.text_quality import garbled_ratio, lexical_sanity
from app.parsers.pdf.figures import find_vector_figures
from app.domain.ports import ImageRef, NativeExtractor, PageSource, RawExtraction


#: Bit cờ của span trong PyMuPDF. Phải dùng đúng MẶT NẠ, không dùng True/1.
#:
#: Bản trước viết `flags & self._flag_bold` với _flag_bold là bool True == 1,
#: nên cả ba thuộc tính bold/italic/mono đều đọc BIT 0 — vốn là cờ chỉ số trên.
#: Kết quả: bold luôn sai, và mọi heading nhận diện bằng "ngắn + đậm + chữ to"
#: đều trượt. Trên hai tài liệu thử, các mục không đánh số như "Acknowledgments"
#: và "CCS Concepts" vì thế thành đoạn văn thường.
SPAN_FLAG_SUPERSCRIPT = 1 << 0
SPAN_FLAG_ITALIC = 1 << 1
SPAN_FLAG_SERIF = 1 << 2
SPAN_FLAG_MONO = 1 << 3
SPAN_FLAG_BOLD = 1 << 4

IMAGE_JPEG_QUALITY = 92
"""Chất lượng khi ghi lại ảnh JPEG. Đủ cao để không thấy khác biệt khi in."""

VECTOR_FIGURE_SCALE = 2.0
"""Hệ số phóng khi rasterize hình vector. 2x cho ảnh nét ở cỡ in thông thường."""


@dataclass
class PyMuPDFPageSource:
    """Wrapper quanh pymupdf.Document implement PageSource protocol.

    Cho phép NativeExtractor làm việc qua interface abstract, không biết
    trực tiếp về fitz (P1).
    """

    doc: pymupdf.Document

    def __post_init__(self) -> None:
        # Truyền nhầm đường dẫn thay vì Document làm page_count() trả về len(str)
        # rồi vỡ ở tận .rect — báo lỗi ngay tại đây rẻ hơn nhiều.
        if isinstance(self.doc, (str, bytes)):
            raise TypeError(
                "PyMuPDFPageSource nhận pymupdf.Document, không phải đường dẫn. "
                "Dùng: PyMuPDFPageSource(pymupdf.open(path))"
            )

    def page_count(self) -> int:
        return len(self.doc)

    def page_size(self, index: int) -> Size:
        p = self.doc[index]
        r = p.rect
        return Size(width=r.width, height=r.height)

    def render(self, index: int, dpi: int = 150) -> ImageRef:
        p = self.doc[index]
        mat = pymupdf.Matrix(dpi / 72, dpi / 72)
        pix = p.get_pixmap(matrix=mat)
        w, h = pix.width, pix.height
        return ImageRef(uri=f"page_{index}.png", width=w, height=h, dpi=dpi)

    def crop(self, index: int, bbox: BBox, dpi: int = 150) -> ImageRef:
        p = self.doc[index]
        rect = pymupdf.Rect(bbox.x0, bbox.y0, bbox.x1, bbox.y1)
        mat = pymupdf.Matrix(dpi / 72, dpi / 72)
        pix = p.get_pixmap(matrix=mat, clip=rect)
        w, h = pix.width, pix.height
        return ImageRef(uri=f"page_{index}_crop.png", width=w, height=h, dpi=dpi)


class PyMuPDFExtractor:
    """NativeExtractor implementation dùng PyMuPDF."""

    tier = ParserTier.NATIVE

    def __init__(
        self,
        detect_style: bool = True,
        asset_dir: str | Path | None = None,
    ):
        """asset_dir: nơi ghi bytes ảnh. None = không ghi, Asset chỉ mang metadata.

        Có ghi thật thì DOCX/PDF mới nhúng lại được hình; không có thì hình chỉ
        còn là chỗ trống có tên.
        """
        self._detect_style = detect_style
        self._asset_dir = Path(asset_dir) if asset_dir else None
        self.asset_issues: list[Issue] = []
        if self._asset_dir:
            self._asset_dir.mkdir(parents=True, exist_ok=True)

    def extract(self, src: PageSource, page: int) -> RawExtraction:
        # Lấy size từ PageSource protocol
        size = src.page_size(page)

        # Truy cập trực tiếp fitz để đọc blocks
        if hasattr(src, "doc"):
            doc = src.doc  # type: ignore[union-attr]
        else:
            raise TypeError("PyMuPDFExtractor cần PyMuPDFPageSource")

        p = doc[page]

        # TEXTFLAGS_DICT là bộ cờ MẶC ĐỊNH của get_text("dict").
        #
        # Truyền flags tường minh sẽ GHI ĐÈ toàn bộ mặc định — bản trước dùng
        # flags=TEXT_PRESERVE_WHITESPACE nên vô tình tắt TEXT_PRESERVE_IMAGES,
        # và mọi block ảnh biến mất. Hệ quả: IR không có FigureElement nào, và
        # bản DOCX/PDF xuất ra mất sạch hình — im lặng, không lỗi nào.
        text_dict = p.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT)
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
                            "bold": bool(flags & SPAN_FLAG_BOLD) if self._detect_style else False,
                            "italic": bool(flags & SPAN_FLAG_ITALIC) if self._detect_style else False,
                            "mono": bool(flags & SPAN_FLAG_MONO) if self._detect_style else False,
                            "superscript": bool(flags & SPAN_FLAG_SUPERSCRIPT),
                            "ascender": span.get("ascender", 0.85),
                            "descender": span.get("descender", -0.15),
                        }
                        line_out["spans"].append(span_out)
                    block_out["lines"].append(line_out)
                blocks.append(block_out)

            elif btype == 1:  # image block
                img = block
                asset_id = f"p{page}_img_{len(images)}"
                uri = self._write_image(doc, p, img, asset_id)
                asset = Asset(
                    id=asset_id,
                    kind="image",
                    uri=uri or f"{asset_id}.png",
                    width=int(img.get("width", 0)),
                    height=int(img.get("height", 0)),
                    bytes=len(img.get("image", b"")) or None,
                )
                images.append(asset)
                blocks.append({
                    "type": "image",
                    "bbox": list(img["bbox"]),
                    "number": img.get("number", 0),
                    "asset_id": asset.id,
                })

        # Hình VECTOR: biểu đồ vẽ bằng đường/đa giác không xuất hiện trong
        # get_text("dict") — nó chỉ trả block ảnh bitmap. Không có bước này thì
        # hơn nửa số hình của tài liệu khoa học biến mất im lặng.
        blocks, images = self._add_vector_figures(p, page, blocks, images)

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

    def _add_vector_figures(self, page, page_no: int, blocks: list[dict],
                            images: list[Asset]) -> tuple[list[dict], list[Asset]]:
        """Rasterize hình vector, thêm vào blocks dưới dạng block ảnh.

        Chữ NẰM TRONG vùng hình (nhãn trục, chú giải) được ĐÁNH DẤU chứ không bị
        vứt: nó đã có sẵn trong ảnh nên không nên trôi nổi thành đoạn văn rời rạc
        giữa bài, nhưng vứt khỏi IR là mất nội dung im lặng (P6). Builder gắn
        chúng vào FigureElement.embedded_text_ids; bộ xuất DOCX bỏ qua chúng.
        """
        text_boxes = [tuple(b["bbox"]) for b in blocks if b.get("type") == "text"]
        img_boxes = [
            BBox(x0=b["bbox"][0], y0=b["bbox"][1], x1=b["bbox"][2], y1=b["bbox"][3])
            for b in blocks
            if b.get("type") == "image"
        ]
        figures = find_vector_figures(page, text_bboxes=text_boxes, exclude=img_boxes)
        if not figures:
            return blocks, images

        kept: list[dict] = []
        fig_ids: list[str | None] = [None] * len(figures)
        for b in blocks:
            bb = BBox(x0=b["bbox"][0], y0=b["bbox"][1], x1=b["bbox"][2], y1=b["bbox"][3])
            if b.get("type") == "text":
                for fi, f in enumerate(figures):
                    if f.bbox.contains_ratio(bb) > 0.80:
                        b = {**b, "in_figure": fi}
                        break
            kept.append(b)

        for fi, fig in enumerate(figures):
            asset_id = f"p{page_no}_vec_{len(images)}"
            fig_ids[fi] = asset_id
            uri = self._render_region(page, fig.bbox, asset_id)
            if uri is None:
                continue
            images.append(
                Asset(
                    id=asset_id,
                    kind="image",
                    uri=uri,
                    width=int(fig.bbox.width),
                    height=int(fig.bbox.height),
                )
            )
            kept.append({
                "type": "image",
                "bbox": [fig.bbox.x0, fig.bbox.y0, fig.bbox.x1, fig.bbox.y1],
                "number": len(kept),
                "asset_id": asset_id,
                "vector": True,
            })

        # Đổi chỉ số hình sang asset_id để builder tra được
        for b in kept:
            if "in_figure" in b:
                b["in_figure"] = fig_ids[b["in_figure"]]
        return kept, images

    def _render_region(self, page, bbox: BBox, asset_id: str) -> str | None:
        if self._asset_dir is None:
            return None
        try:
            pix = page.get_pixmap(
                matrix=pymupdf.Matrix(VECTOR_FIGURE_SCALE, VECTOR_FIGURE_SCALE),
                clip=pymupdf.Rect(bbox.x0, bbox.y0, bbox.x1, bbox.y1),
            )
            out = self._asset_dir / f"{asset_id}.png"
            pix.save(str(out))
            return str(out)
        except Exception as e:  # noqa: BLE001
            self._note_asset_failure(asset_id, e)
            return None

    #: Định dạng Word chấp nhận. Ảnh ngoài danh sách này phải chuyển đổi.
    _WORD_SAFE_EXT = {"png", "jpeg", "jpg", "gif", "bmp", "tiff"}

    def _save_normalized(self, data: bytes, ext: str, asset_id: str) -> str | None:
        """Ghi bytes ảnh, chuẩn hoá header nếu cần.

        PDF nhúng ảnh ở dạng thô của nó. Bytes đó hợp lệ nhưng có thể mang cấu
        trúc mà trình đọc khác từ chối: trên tài liệu ReWorld, 43/45 ảnh JPEG bắt
        đầu bằng SOI + COM (ff d8 ff fe) thay vì APP0/APP1, và bộ đọc header của
        python-docx bỏ qua hết — bản Word ra mất 43 hình.

        Nên nạp lại bằng Pillow rồi ghi ra dạng chuẩn. Giữ JPEG cho ảnh chụp
        (không phình dung lượng), PNG cho phần còn lại (không mất mát).
        """
        assert self._asset_dir is not None
        try:
            from PIL import Image
        except ImportError:
            out = self._asset_dir / f"{asset_id}.{ext if ext in self._WORD_SAFE_EXT else 'png'}"
            out.write_bytes(data)
            return str(out)

        try:
            img = Image.open(BytesIO(data))
            img.load()
        except Exception as e:  # noqa: BLE001 — ảnh hỏng: giữ nguyên bytes gốc
            self._note_asset_failure(asset_id, e)
            out = self._asset_dir / f"{asset_id}.{ext}"
            out.write_bytes(data)
            return str(out)

        keep_jpeg = ext in ("jpeg", "jpg") and img.mode in ("RGB", "L")
        if keep_jpeg:
            out = self._asset_dir / f"{asset_id}.jpeg"
            img.save(out, format="JPEG", quality=IMAGE_JPEG_QUALITY)
        else:
            if img.mode not in ("RGB", "RGBA", "L", "P"):
                img = img.convert("RGB")
            out = self._asset_dir / f"{asset_id}.png"
            img.save(out, format="PNG")
        return str(out)

    def _note_asset_failure(self, asset_id: str, exc: Exception) -> None:
        self.asset_issues.append(
            Issue(
                code=IssueCode.ASSET_WRITE_FAILED,
                severity=Severity.WARNING,
                message=f"không ghi được {asset_id}: {type(exc).__name__}: {exc}",
                detail={"asset_id": asset_id},
            )
        )

    def _write_image(self, doc, page, block: dict, asset_id: str) -> str | None:
        """Ghi bytes ảnh ra đĩa, trả về đường dẫn.

        Ưu tiên bytes gốc trong block (giữ nguyên chất lượng, không re-encode).
        Nếu không có thì render lại vùng ảnh — chậm hơn nhưng vẫn ra hình.
        """
        if self._asset_dir is None:
            return None
        try:
            data = block.get("image")
            ext = (block.get("ext") or "png").lower()
            if data:
                return self._save_normalized(data, ext, asset_id)

            bbox = block.get("bbox")
            if not bbox:
                return None
            clip = pymupdf.Rect(*bbox)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), clip=clip)
            out = self._asset_dir / f"{asset_id}.png"
            pix.save(str(out))
            return str(out)
        except Exception as e:  # noqa: BLE001 — ảnh hỏng không được làm chết cả trang
            # Nhưng KHÔNG được im lặng: hình ghi hụt nghĩa là bản Word thiếu hình.
            self._note_asset_failure(asset_id, e)
            return None

    # -- chất lượng font -------------------------------------------------- #

    @staticmethod
    def _font_quality(doc: "pymupdf.Document", page: "pymupdf.Page") -> dict[str, tuple[bool, bool]]:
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
