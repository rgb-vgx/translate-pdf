"""Phát hiện hình VECTOR và rasterize thành ảnh.

Vì sao cần: `get_text("dict")` chỉ trả về block ảnh BITMAP. Biểu đồ vẽ bằng
đường/đa giác — cách matplotlib, TikZ và mọi công cụ vẽ đồ thị xuất ra — hoàn
toàn vô hình với nó.

Đo trên corpus thử:

    Prime Agent    1 ảnh bitmap   nhưng 5303 lệnh vẽ  -> 15 hình vector
    How AI ...     5 ảnh bitmap   nhưng  528 lệnh vẽ  ->  6 hình vector

Tài liệu thứ hai có đúng 11 hình theo bản DOCX tham chiếu = 5 bitmap + 6 vector.
Không có bước này thì hơn nửa số hình biến mất khỏi bản Word — mất nội dung im
lặng, đúng thứ nguyên tắc P6 cấm.

Cách làm: gom các nét vẽ thành cụm, lọc theo kích thước và mật độ, rồi render
vùng đó thành PNG. Chữ NẰM TRONG vùng (nhãn trục, chú giải) đã có sẵn trong ảnh
nên bị loại khỏi luồng text — nếu không sẽ vừa nằm trong hình vừa trôi nổi thành
đoạn văn rời rạc.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.ir.geometry import BBox

# --------------------------------------------------------------------------- #
# Ngưỡng — giá trị khởi điểm, cần calibrate trên golden corpus
# --------------------------------------------------------------------------- #

MIN_PRIMITIVE_SIZE_PT = 2.0
"""Nét nhỏ hơn ngưỡng này là chấm/dấu, không tính vào việc gom cụm."""

CLUSTER_GAP_PT = 12.0
"""Hai nét cách nhau dưới ngưỡng này thuộc cùng một hình."""

MIN_FIGURE_WIDTH_PT = 70.0
MIN_FIGURE_HEIGHT_PT = 50.0
"""Vùng nhỏ hơn không phải hình: gạch chân, khung ô, đường phân cách."""

MIN_PRIMITIVES = 3
"""Hình thật gồm nhiều nét. Một hình chữ nhật đơn lẻ là khung, không phải hình."""

MAX_PAGE_AREA_RATIO = 0.92
"""Vùng phủ gần hết trang thường là nền/khung trang, không phải hình."""

MAX_TEXT_DENSITY = 0.45
"""Tỉ lệ diện tích bị text chiếm. Cao hơn nghĩa là vùng văn bản có kẻ khung,
không phải biểu đồ."""


@dataclass
class VectorFigure:
    bbox: BBox
    n_primitives: int


def find_vector_figures(
    page,
    *,
    text_bboxes: list[tuple[float, float, float, float]] | None = None,
    exclude: list[BBox] | None = None,
) -> list[VectorFigure]:
    """Tìm vùng hình vector trên một trang.

    Args:
        page: trang PyMuPDF.
        text_bboxes: bbox của các block text, để đo mật độ chữ.
        exclude: vùng đã biết là bảng — không được nhận nhầm thành hình.
    """
    try:
        drawings = page.get_drawings()
    except Exception:  # noqa: BLE001 — PDF dị dạng không được làm chết cả trang
        return []

    rects = [
        (d["rect"].x0, d["rect"].y0, d["rect"].x1, d["rect"].y1)
        for d in drawings
        if d.get("rect") is not None
        and d["rect"].width > MIN_PRIMITIVE_SIZE_PT
        and d["rect"].height > MIN_PRIMITIVE_SIZE_PT
    ]
    if len(rects) < MIN_PRIMITIVES:
        return []

    clusters = _cluster(rects, CLUSTER_GAP_PT)
    page_area = max(1.0, page.rect.width * page.rect.height)
    exclude = exclude or []
    text_bboxes = text_bboxes or []

    out: list[VectorFigure] = []
    for box, count in clusters:
        w, h = box[2] - box[0], box[3] - box[1]
        if w < MIN_FIGURE_WIDTH_PT or h < MIN_FIGURE_HEIGHT_PT:
            continue
        if count < MIN_PRIMITIVES:
            continue
        if (w * h) / page_area > MAX_PAGE_AREA_RATIO:
            continue

        bbox = BBox(x0=box[0], y0=box[1], x1=box[2], y1=box[3])
        if any(bbox.iou(ex) > 0.30 for ex in exclude):
            continue
        if _text_density(bbox, text_bboxes) > MAX_TEXT_DENSITY:
            continue
        out.append(VectorFigure(bbox=bbox, n_primitives=count))

    out.sort(key=lambda f: (f.bbox.y0, f.bbox.x0))
    return out


def _cluster(
    rects: list[tuple[float, float, float, float]], gap: float
) -> list[tuple[list[float], int]]:
    """Gom hình chữ nhật chồng hoặc gần nhau thành cụm, lặp đến khi ổn định."""
    boxes: list[list[float]] = [list(r) for r in rects]
    counts = [1] * len(boxes)

    changed = True
    while changed:
        changed = False
        merged: list[list[float]] = []
        merged_counts: list[int] = []
        for b, c in zip(boxes, counts):
            hit = -1
            for i, o in enumerate(merged):
                if not (b[0] > o[2] + gap or b[2] < o[0] - gap
                        or b[1] > o[3] + gap or b[3] < o[1] - gap):
                    hit = i
                    break
            if hit >= 0:
                o = merged[hit]
                o[0], o[1] = min(o[0], b[0]), min(o[1], b[1])
                o[2], o[3] = max(o[2], b[2]), max(o[3], b[3])
                merged_counts[hit] += c
                changed = True
            else:
                merged.append(list(b))
                merged_counts.append(c)
        boxes, counts = merged, merged_counts

    return list(zip(boxes, counts))


def _text_density(
    bbox: BBox, text_bboxes: list[tuple[float, float, float, float]]
) -> float:
    if bbox.area <= 0:
        return 0.0
    covered = 0.0
    for t in text_bboxes:
        tb = BBox(x0=t[0], y0=t[1], x1=t[2], y1=t[3])
        inter = bbox.intersection(tb)
        if inter is not None:
            covered += inter.area
    return covered / bbox.area
