"""Đọc lại PDF đã render — đường đi ĐỘC LẬP với renderer.

Vì sao có module này thay vì gọi thẳng `app.parsers.PyMuPDFExtractor`:

1. Contract kiến trúc. `app.parsers | app.translation | app.rendering |
   app.validation` nằm CÙNG một tầng trong import-linter, nên chúng độc lập với
   nhau — `app.validation` không được import `app.parsers`. Ràng buộc này không
   phải thủ tục hành chính: nó ép round-trip check phải đi bằng đường riêng.

2. Giá trị của round-trip nằm ở chỗ ĐỘC LẬP. Nếu ta dựng IR bằng extractor X rồi
   kiểm chứng lại cũng bằng chính X qua cùng lớp bao, một lỗi trong lớp bao đó
   sẽ tự che chính nó. Ở đây ta đọc thô từ pymupdf, không qua builder, không qua
   layout analysis — thứ duy nhất dùng chung là thư viện C bên dưới.

3. Test được. Mọi validator nhận `Reparse` qua hàm tạo, nên test dựng dữ liệu
   bằng tay và không cần PDF thật.

Cấu trúc trả về được chuẩn hoá (`ReparsedDoc`) chứ không phải dict thô của
PyMuPDF: đổi sang pypdfium2 sau này chỉ cần viết một `Reparse` khác.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from app.domain.ir.geometry import BBox

_WS_RE = re.compile(r"\s+")


def visible_chars(text: str) -> int:
    """Số ký tự không phải khoảng trắng — đơn vị đo chung cho hai phía."""
    return len(_WS_RE.sub("", text))


@dataclass(frozen=True)
class ExtractedText:
    """Một mẩu text đọc được từ PDF đầu ra, kèm chỗ nó nằm."""

    page: int
    bbox: BBox
    text: str


@dataclass
class ReparsedPage:
    number: int
    width: float
    height: float
    texts: list[ExtractedText] = field(default_factory=list)
    n_images: int = 0

    @property
    def plain(self) -> str:
        return " ".join(t.text for t in self.texts)

    @property
    def char_count(self) -> int:
        """Ký tự KHÔNG TÍNH khoảng trắng.

        Bắt buộc phải bỏ khoảng trắng, vì đầu vào là danh sách TỪ: khoảng trắng
        giữa các từ đã biến mất lúc tách. Nếu phía IR đếm cả khoảng trắng còn
        phía này thì không, ta đang so hai đại lượng khác nhau — tỉ lệ tụt
        xuống ~0.77 trên văn bản thường và check "ký tự giữ lại" báo động giả
        trên MỌI tài liệu. Phía IR dùng `_visible_chars()` để đếm cùng một thứ.
        """
        return sum(len(_WS_RE.sub("", t.text)) for t in self.texts)


@dataclass
class ReparsedDoc:
    pages: list[ReparsedPage] = field(default_factory=list)
    #: kích thước file đầu ra, byte. 0 nghĩa là không đo được.
    file_size: int = 0

    @property
    def n_pages(self) -> int:
        return len(self.pages)

    @property
    def n_images(self) -> int:
        return sum(p.n_images for p in self.pages)

    @property
    def char_count(self) -> int:
        return sum(p.char_count for p in self.pages)

    def page(self, number: int) -> ReparsedPage | None:
        for p in self.pages:
            if p.number == number:
                return p
        return None


@runtime_checkable
class Reparse(Protocol):
    """Mở một PDF trên đĩa và trả về nội dung đọc được."""

    def __call__(self, pdf_path: str) -> ReparsedDoc: ...


def pymupdf_reparse(pdf_path: str) -> ReparsedDoc:
    """`Reparse` mặc định. Import pymupdf ở trong hàm, có chủ đích.

    Nhờ vậy `app.validation` vẫn import được trên môi trường chỉ cài pydantic —
    tức là toàn bộ test của tầng validation chạy mà không cần extra `parsers`.
    """
    import os

    import pymupdf

    doc = pymupdf.open(pdf_path)
    try:
        pages: list[ReparsedPage] = []
        for i, page in enumerate(doc):
            rect = page.rect
            texts: list[ExtractedText] = []
            # "words" chứ không phải "blocks": round-trip cần định vị được từng
            # mẩu nhỏ để so với bbox của element. Block của PyMuPDF trên PDF ta
            # tự vẽ thường gộp cả cột thành một khối, mất hết độ phân giải.
            for x0, y0, x1, y1, word, *_ in page.get_text("words"):
                if not word.strip():
                    continue
                texts.append(
                    ExtractedText(
                        page=i,
                        bbox=BBox(x0=x0, y0=y0, x1=x1, y1=y1),
                        text=word,
                    )
                )
            pages.append(
                ReparsedPage(
                    number=i,
                    width=rect.width,
                    height=rect.height,
                    texts=texts,
                    n_images=len(page.get_images(full=True)),
                )
            )
    finally:
        doc.close()

    try:
        size = os.path.getsize(pdf_path)
    except OSError:
        size = 0
    return ReparsedDoc(pages=pages, file_size=size)
