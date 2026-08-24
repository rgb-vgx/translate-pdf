"""Kiểu hình học cho IR.

QUY ƯỚC TOẠ ĐỘ (bất biến toàn hệ thống):
    - Gốc toạ độ ở GÓC TRÊN-TRÁI của trang.
    - Trục y hướng XUỐNG.
    - Đơn vị: point (1/72 inch).
    - Đã áp dụng page rotation và đã trừ offset của CropBox.

PyMuPDF dùng gốc trên-trái nên khớp; các thư viện khác (pdfminer, ReportLab dùng
gốc dưới-trái) phải quy đổi Ở ADAPTER, không bao giờ để lọt vào domain.
"""

from __future__ import annotations

from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

Pt = Annotated[float, Field(description="point (1/72 inch)")]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Point(_Frozen):
    x: Pt
    y: Pt


class Size(_Frozen):
    width: Pt = Field(gt=0)
    height: Pt = Field(gt=0)


class BBox(_Frozen):
    """Hộp bao, toạ độ tuyệt đối trên trang, gốc trên-trái."""

    x0: Pt
    y0: Pt
    x1: Pt
    y1: Pt

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.x1 < self.x0 or self.y1 < self.y0:
            raise ValueError(f"BBox không hợp lệ: {self.x0},{self.y0},{self.x1},{self.y1}")
        return self

    # -- thuộc tính dẫn xuất ------------------------------------------------ #
    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    @property
    def area(self) -> float:
        return self.width * self.height

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2.0

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2.0

    # -- phép toán ---------------------------------------------------------- #
    def intersection(self, other: BBox) -> BBox | None:
        x0, y0 = max(self.x0, other.x0), max(self.y0, other.y0)
        x1, y1 = min(self.x1, other.x1), min(self.y1, other.y1)
        if x1 <= x0 or y1 <= y0:
            return None
        return BBox(x0=x0, y0=y0, x1=x1, y1=y1)

    def union(self, other: BBox) -> BBox:
        return BBox(
            x0=min(self.x0, other.x0),
            y0=min(self.y0, other.y0),
            x1=max(self.x1, other.x1),
            y1=max(self.y1, other.y1),
        )

    def iou(self, other: BBox) -> float:
        inter = self.intersection(other)
        if inter is None:
            return 0.0
        denom = self.area + other.area - inter.area
        return inter.area / denom if denom > 0 else 0.0

    def contains_ratio(self, other: BBox) -> float:
        """Tỉ lệ diện tích của `other` nằm trong self. Hữu ích hơn IoU khi so
        một dòng nhỏ với một region lớn."""
        inter = self.intersection(other)
        if inter is None or other.area == 0:
            return 0.0
        return inter.area / other.area

    def horizontal_overlap(self, other: BBox) -> float:
        """Tỉ lệ chồng lấn trên trục x so với bề rộng nhỏ hơn. Dùng để gán
        caption cho figure, và để gom dòng thành cột."""
        lo, hi = max(self.x0, other.x0), min(self.x1, other.x1)
        if hi <= lo:
            return 0.0
        return (hi - lo) / min(self.width, other.width or 1.0)

    def vertical_gap(self, other: BBox) -> float:
        """Khoảng trống dọc giữa hai box (âm nếu chồng lên nhau)."""
        if other.y0 >= self.y1:
            return other.y0 - self.y1
        if self.y0 >= other.y1:
            return self.y0 - other.y1
        return -min(self.y1, other.y1) + max(self.y0, other.y0)

    def expanded(self, *, dx: float = 0.0, dy: float = 0.0) -> BBox:
        return BBox(x0=self.x0 - dx, y0=self.y0 - dy, x1=self.x1 + dx, y1=self.y1 + dy)

    def with_height(self, h: float) -> BBox:
        return BBox(x0=self.x0, y0=self.y0, x1=self.x1, y1=self.y0 + h)

    def as_tuple(self) -> tuple[float, float, float, float]:
        return (self.x0, self.y0, self.x1, self.y1)

    @classmethod
    def from_tuple(cls, t: tuple[float, float, float, float]) -> BBox:
        return cls(x0=t[0], y0=t[1], x1=t[2], y1=t[3])

    @classmethod
    def hull(cls, boxes: list[BBox]) -> BBox:
        if not boxes:
            raise ValueError("hull() của danh sách rỗng")
        out = boxes[0]
        for b in boxes[1:]:
            out = out.union(b)
        return out


class Margins(_Frozen):
    left: Pt
    right: Pt
    top: Pt
    bottom: Pt


class Column(_Frozen):
    """Một cột văn bản trên trang, kết quả của column detection."""

    index: int = Field(ge=0)
    bbox: BBox
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class Band(_Frozen):
    """Dải ngang của trang có cùng cấu trúc cột.

    Đây là khái niệm then chốt của span-aware XY-cut: một trang academic điển hình
    gồm band 1-cột (title/abstract), band 2-cột (body), band 1-cột (figure rộng),
    rồi lại band 2-cột. Xem docs/04-reading-order.md.
    """

    index: int = Field(ge=0)
    bbox: BBox
    columns: list[Column]

    @property
    def n_columns(self) -> int:
        return len(self.columns)


class Color(_Frozen):
    r: float = Field(ge=0.0, le=1.0)
    g: float = Field(ge=0.0, le=1.0)
    b: float = Field(ge=0.0, le=1.0)
    a: float = Field(default=1.0, ge=0.0, le=1.0)

    @classmethod
    def from_int(cls, srgb: int) -> Color:
        return cls(
            r=((srgb >> 16) & 0xFF) / 255.0,
            g=((srgb >> 8) & 0xFF) / 255.0,
            b=(srgb & 0xFF) / 255.0,
        )

    def is_near(self, other: Color, tol: float = 0.06) -> bool:
        return (
            abs(self.r - other.r) < tol
            and abs(self.g - other.g) < tol
            and abs(self.b - other.b) < tol
        )


BLACK = Color(r=0.0, g=0.0, b=0.0)
WHITE = Color(r=1.0, g=1.0, b=1.0)
