"""Span-aware XY-cut: thuật toán xác định thứ tự đọc.

Thiết kế đầy đủ: docs/04-reading-order.md

Ý tưởng cốt lõi: một trang KHÔNG có "số cột" duy nhất. Nó có nhiều DẢI (band),
mỗi dải có số cột riêng. Trang academic điển hình:

    BAND 0 (1 cột)  TITLE / AUTHORS / ABSTRACT
    BAND 1 (2 cột)  A B | C D
    BAND 2 (1 cột)  FIGURE trải ngang + caption
    BAND 3 (2 cột)  E F | G H

Thứ tự đọc = band từ trên xuống -> cột từ trái sang phải -> block từ trên xuống.

Module này thuần Python (không numpy, không GPU) và không import gì từ parsers,
để có thể chạy trong unit test nhanh và trong sandbox hạn chế.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Iterable, Literal, Sequence

from app.domain.ir.geometry import BBox

# --------------------------------------------------------------------------- #
# Tham số — giá trị khởi điểm, cần calibrate trên golden corpus (docs/01 §8)
# --------------------------------------------------------------------------- #

SPAN_RATIO = 0.80
"""Block rộng >= tỉ lệ này của vùng text được coi là ứng viên ranh giới band."""

MIN_GUTTER_RATIO = 0.018
"""Bề rộng tối thiểu của gutter, tính theo bề rộng trang (~11pt trên A4)."""

MIN_GUTTER_ABS = 8.0

MIN_SIDE_MASS = 0.12
"""Mỗi bên gutter phải chứa >= tỉ lệ này tổng 'khối lượng' text, nếu không thì
đó chỉ là khoảng trắng ngẫu nhiên chứ không phải ranh giới cột."""

COLUMN_ASSIGN_MIN_OVERLAP = 0.30

MARGINALIA_TOP = 0.08
MARGINALIA_BOTTOM = 0.92
MARGINALIA_PAGE_RATIO = 0.40

PARAGRAPH_GAP_RATIO = 0.65
PARAGRAPH_INDENT_MIN = 4.0
HANGING_INDENT_MAX_RATIO = 2.0
"""Trần cho phần thụt của dòng nối trong mục danh sách, theo bội chiều cao dòng.
Rộng hơn thế thì đó là thụt lề của một cấu trúc khác, không phải dấu đầu dòng."""
PARAGRAPH_SIZE_DELTA = 0.6
SHORT_LAST_LINE_RATIO = 0.85
FULL_LINE_RATIO = 0.90

ORDER_CONFIDENCE_ESCALATE = 0.60

BULLET_CHARS = "•‣◦⁃∙●○▪▫■□◆◇➢➤▶►*-–—"
"""Ký tự mở đầu mục danh sách.

Gồm cả nhóm hình học (● ○ ▪ ■ ◆ ...) chứ không chỉ •. Trên một tài liệu tiếng
Việt thật, ● xuất hiện 106 lần trong khi • chỉ 23 — thiếu nó thì mọi mục danh
sách của tài liệu đó vừa mất nhãn LIST_ITEM, vừa mất luôn luật thụt lề treo,
nên MỖI DÒNG thành một đoạn riêng.

KHÔNG gồm √ ∈ ∪ − ×: chúng là ký hiệu toán, cũng hay đứng đầu dòng. Cũng không
gồm ∗ † ‡ — đó là dấu chú thích chân trang, đã có FOOTNOTE_MARKER_RE lo."""

_LIST_MARKER = re.compile(
    r"^\s*(?:[" + re.escape(BULLET_CHARS) + r"]|\(?\d{1,2}[.)]|\(?[a-z][.)])\s+"
)

_REF_LABEL = re.compile(r"^\s*\[\d{1,3}\]\s+[A-Z]")
"""Nhãn mục tham khảo: "[7] Susan E. Embretson...".

Tách riêng khỏi _LIST_MARKER vì hai thứ dùng ở hai chỗ khác nhau: cái này chỉ
để CẮT ĐOẠN, còn _LIST_MARKER còn quyết định ElementType.LIST_ITEM — mà mục
tham khảo phải mang type riêng của nó.

Bắt buộc có chữ HOA sau dấu ngoặc. Không có chốt đó thì một dòng thân bài bắt
đầu bằng trích dẫn ("...as shown in
[12], the model...") cũng bị cắt."""
_SENTENCE_END = (".", "!", "?", ":", ";", "。", "！", "？")


# --------------------------------------------------------------------------- #
# Kiểu dữ liệu (pre-IR: làm việc trên block thô, chưa phải Element)
# --------------------------------------------------------------------------- #

BlockKind = Literal["text", "figure", "table", "equation", "caption", "unknown"]


@dataclass
class LayoutBlock:
    """Block hình học trước khi trở thành Element trong IR."""

    id: str
    bbox: BBox
    text: str = ""
    font_size: float = 10.0
    font_family: str = ""
    kind: BlockKind = "text"
    line_height: float = 12.0
    # được điền bởi thuật toán
    band_index: int = -1
    column_index: int = -1
    is_marginal: bool = False
    issues: list[str] = field(default_factory=list)


@dataclass
class ColumnSpan:
    index: int
    x0: float
    x1: float

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    def overlap_ratio(self, box: BBox) -> float:
        lo, hi = max(self.x0, box.x0), min(self.x1, box.x1)
        if hi <= lo or box.width <= 0:
            return 0.0
        return (hi - lo) / box.width


@dataclass
class BandResult:
    index: int
    bbox: BBox
    columns: list[ColumnSpan]
    blocks: list[LayoutBlock]
    spanning: bool = False


@dataclass
class OrderResult:
    blocks: list[LayoutBlock]
    """Đã sắp xếp theo thứ tự đọc."""
    bands: list[BandResult]
    confidence: float
    reasons: list[str] = field(default_factory=list)

    @property
    def needs_escalation(self) -> bool:
        return self.confidence < ORDER_CONFIDENCE_ESCALATE


# --------------------------------------------------------------------------- #
# Bước 1 — Marginalia (cần ngữ cảnh NHIỀU TRANG)
# --------------------------------------------------------------------------- #


def detect_marginalia(
    pages: Sequence[tuple[Sequence[LayoutBlock], float]],
    *,
    page_ratio: float = MARGINALIA_PAGE_RATIO,
) -> set[str]:
    """Tìm header/footer/số trang.

    `pages` là chuỗi (blocks, page_height). Header/footer chỉ nhận ra được khi so
    sánh GIỮA các trang — một dòng ở đầu trang không tự nó là header.

    Chuẩn hoá chữ số là bắt buộc: footer "Proceedings of ACL 2024, page 7" khác
    nhau từng trang nhưng cùng một signature.
    """
    buckets: dict[tuple[str, int], set[str]] = defaultdict(set)
    pages_seen: dict[tuple[str, int], set[int]] = defaultdict(set)

    for pno, (blocks, height) in enumerate(pages):
        if height <= 0:
            continue
        for b in blocks:
            rel = b.bbox.cy / height
            if MARGINALIA_TOP <= rel <= MARGINALIA_BOTTOM:
                continue
            sig = re.sub(r"\d+", "#", b.text.strip().lower())[:60]
            if not sig:
                continue
            key = (sig, 0 if rel < MARGINALIA_TOP else 1)
            buckets[key].add(b.id)
            pages_seen[key].add(pno)

    threshold = max(2, int(page_ratio * len(pages)))
    out: set[str] = set()
    for key, ids in buckets.items():
        if len(pages_seen[key]) >= threshold:
            out |= ids
    return out


# --------------------------------------------------------------------------- #
# Bước 2 — Cắt band
# --------------------------------------------------------------------------- #


def text_area(blocks: Iterable[LayoutBlock]) -> BBox | None:
    boxes = [b.bbox for b in blocks]
    return BBox.hull(boxes) if boxes else None


def _vertically_conflicts(cand: LayoutBlock, blocks: Sequence[LayoutBlock], area: BBox) -> bool:
    """Ứng viên ranh giới band không hợp lệ nếu có block HẸP nằm chồng theo trục y.

    Bảo vệ quan trọng: một tiêu đề bảng rộng NẰM TRONG một cột không được coi là
    ranh giới band. Thiếu kiểm tra này, mọi bảng rộng sẽ chặt vụn trang.
    """
    for other in blocks:
        if other.id == cand.id:
            continue
        if other.bbox.width >= 0.60 * area.width:
            continue
        overlap = min(cand.bbox.y1, other.bbox.y1) - max(cand.bbox.y0, other.bbox.y0)
        if overlap > 0.5 * min(cand.bbox.height, other.bbox.height):
            return True
    return False


def cut_bands(blocks: Sequence[LayoutBlock], area: BBox) -> list[list[LayoutBlock]]:
    """Chia block thành các dải ngang. Mọi block thuộc đúng một dải (bất biến P6)."""
    if not blocks:
        return []

    separators = [
        b
        for b in blocks
        if b.bbox.width >= SPAN_RATIO * area.width and not _vertically_conflicts(b, blocks, area)
    ]
    sep_ids = {b.id for b in separators}
    rest = [b for b in blocks if b.id not in sep_ids]

    if not separators:
        return [list(rest)] if rest else []

    separators.sort(key=lambda b: b.bbox.y0)
    bands: list[list[LayoutBlock]] = []
    assigned: set[str] = set()
    cursor = area.y0 - 1.0

    for sep in separators:
        inner = [b for b in rest if b.id not in assigned and cursor <= b.bbox.cy < sep.bbox.y0]
        if inner:
            bands.append(inner)
            assigned |= {b.id for b in inner}
        bands.append([sep])
        assigned.add(sep.id)
        cursor = sep.bbox.y1

    tail = [b for b in rest if b.id not in assigned]
    if tail:
        bands.append(tail)
        assigned |= {b.id for b in tail}

    assert assigned == {b.id for b in blocks}, "cut_bands làm mất block"
    return bands


# --------------------------------------------------------------------------- #
# Bước 3 — Column detection
# --------------------------------------------------------------------------- #


def _zero_runs(bins: Sequence[float], lo: int, hi: int, min_width: float) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for x in range(lo, hi + 1):
        empty = x >= len(bins) or bins[x] <= 1e-9
        if empty and start is None:
            start = x
        elif not empty and start is not None:
            if x - start >= min_width:
                runs.append((start, x))
            start = None
    if start is not None and hi + 1 - start >= min_width:
        runs.append((start, hi + 1))
    return runs


def detect_columns(blocks: Sequence[LayoutBlock], page_width: float) -> list[ColumnSpan]:
    """Vertical whitespace projection.

    Block figure/table bị LOẠI khỏi projection: một hình đặt giữa trang trong sách
    có text bọc quanh sẽ tạo ra hai 'cột' giả nếu không loại (docs/04 §4).
    """
    body = [b for b in blocks if b.kind in ("text", "caption", "equation")]
    if len(body) < 2:
        return [ColumnSpan(0, *_extent(blocks))] if blocks else []

    width = int(page_width) + 2
    bins = [0.0] * width
    for b in body:
        x0, x1 = max(0, int(b.bbox.x0)), min(width - 1, int(b.bbox.x1))
        for x in range(x0, x1 + 1):
            bins[x] += b.bbox.height

    total = sum(bins)
    if total <= 0:
        return [ColumnSpan(0, *_extent(blocks))]

    xmin = min(int(b.bbox.x0) for b in body)
    xmax = max(int(b.bbox.x1) for b in body)
    min_gutter = max(MIN_GUTTER_ABS, MIN_GUTTER_RATIO * page_width)

    gutters: list[tuple[int, int]] = []
    for run in _zero_runs(bins, xmin, xmax, min_gutter):
        left_mass = sum(bins[xmin : run[0]])
        right_mass = sum(bins[run[1] : xmax + 1])
        if left_mass > MIN_SIDE_MASS * total and right_mass > MIN_SIDE_MASS * total:
            gutters.append(run)

    if not gutters:
        return [ColumnSpan(0, float(xmin), float(xmax))]

    cols: list[ColumnSpan] = []
    cursor = float(xmin)
    for g0, g1 in gutters:
        cols.append(ColumnSpan(len(cols), cursor, float(g0)))
        cursor = float(g1)
    cols.append(ColumnSpan(len(cols), cursor, float(xmax)))
    return cols


def _extent(blocks: Sequence[LayoutBlock]) -> tuple[float, float]:
    return (min(b.bbox.x0 for b in blocks), max(b.bbox.x1 for b in blocks))


def assign_columns(blocks: Sequence[LayoutBlock], columns: Sequence[ColumnSpan]) -> int:
    """Gán mỗi block vào cột phủ nó nhiều nhất. Trả về số block không gán được."""
    unassigned = 0
    for b in blocks:
        best, best_ratio = -1, 0.0
        for col in columns:
            r = col.overlap_ratio(b.bbox)
            if r > best_ratio:
                best, best_ratio = col.index, r
        if best_ratio >= COLUMN_ASSIGN_MIN_OVERLAP:
            b.column_index = best
        else:
            # block trải ngang trong band nhiều cột: xếp theo vị trí tâm và ghi cờ
            b.column_index = min(
                range(len(columns)), key=lambda i: abs(columns[i].x0 - b.bbox.x0), default=0
            )
            b.issues.append("column_assign_weak")
            unassigned += 1
    return unassigned


# --------------------------------------------------------------------------- #
# Bước 4–5 — Sắp xếp
# --------------------------------------------------------------------------- #


def order_page(blocks: Sequence[LayoutBlock], page_width: float, page_height: float) -> OrderResult:
    """Sắp xếp block của MỘT trang theo thứ tự đọc.

    Marginalia nên được loại trước bằng detect_marginalia() ở mức tài liệu; các
    block `is_marginal=True` được đẩy xuống cuối chứ KHÔNG bị xoá (nguyên tắc P6).
    """
    main = [b for b in blocks if not b.is_marginal]
    marginal = [b for b in blocks if b.is_marginal]

    area = text_area(main)
    if area is None:
        return OrderResult(blocks=list(marginal), bands=[], confidence=1.0)

    raw_bands = cut_bands(main, area)
    bands: list[BandResult] = []
    ordered: list[LayoutBlock] = []
    unassigned_total = 0
    multi_col_bands = 0

    for bi, group in enumerate(raw_bands):
        bbox = BBox.hull([b.bbox for b in group])
        spanning = len(group) == 1 and group[0].bbox.width >= SPAN_RATIO * area.width

        if spanning:
            cols = [ColumnSpan(0, bbox.x0, bbox.x1)]
            group[0].band_index, group[0].column_index = bi, 0
            ordered.extend(group)
        else:
            cols = detect_columns(group, page_width)
            unassigned_total += assign_columns(group, cols)
            if len(cols) > 1:
                multi_col_bands += 1
            for b in group:
                b.band_index = bi
            group_sorted = sorted(group, key=lambda b: (b.column_index, round(b.bbox.y0, 1), b.bbox.x0))
            ordered.extend(group_sorted)

        bands.append(BandResult(index=bi, bbox=bbox, columns=cols, blocks=group, spanning=spanning))

    ordered = _apply_logical_constraints(ordered)
    ordered.extend(marginal)

    conf, reasons = _order_confidence(
        main, bands, unassigned=unassigned_total, multi_col_bands=multi_col_bands
    )
    return OrderResult(blocks=ordered, bands=bands, confidence=conf, reasons=reasons)


def _apply_logical_constraints(ordered: list[LayoutBlock]) -> list[LayoutBlock]:
    """Ràng buộc ngữ nghĩa chạy SAU hình học.

    Hiện tại: caption bám ngay sau figure/table gần nhất trong cùng cột. Quy ước
    LaTeX (caption của figure ở dưới, của table ở trên) đã được xử lý ở bước
    caption anchoring của IR builder; ở đây chỉ đảm bảo chúng không bị tách rời.
    """
    out: list[LayoutBlock] = []
    pending_caption: list[LayoutBlock] = []
    for b in ordered:
        if b.kind == "caption":
            anchored = out and out[-1].kind in ("figure", "table")
            if anchored:
                out.append(b)
            else:
                pending_caption.append(b)
            continue
        out.append(b)
        if pending_caption and b.kind in ("figure", "table"):
            out.extend(pending_caption)
            pending_caption.clear()
    out.extend(pending_caption)
    return out


def _order_confidence(
    blocks: Sequence[LayoutBlock],
    bands: Sequence[BandResult],
    *,
    unassigned: int,
    multi_col_bands: int,
) -> tuple[float, list[str]]:
    reasons: list[str] = []
    n = max(1, len(blocks))

    overlaps = 0
    for i, a in enumerate(blocks):
        for b in blocks[i + 1 :]:
            if a.bbox.iou(b.bbox) > 0.15:
                overlaps += 1
    overlap_ratio = min(1.0, overlaps / n)

    unassigned_ratio = unassigned / n
    n_bands = max(1, len(bands))
    fragmentation = min(1.0, n_bands / 12.0)

    col_counts = [len(b.columns) for b in bands if not b.spanning]
    instability = 0.0
    if len(col_counts) > 1:
        changes = sum(1 for a, b in zip(col_counts, col_counts[1:]) if a != b)
        instability = changes / (len(col_counts) - 1)

    penalty = (
        0.30 * overlap_ratio
        + 0.25 * unassigned_ratio
        + 0.15 * instability
        + 0.10 * fragmentation
    )
    if overlap_ratio > 0.05:
        reasons.append(f"blocks_overlap={overlap_ratio:.2f}")
    if unassigned_ratio > 0.05:
        reasons.append(f"unassigned={unassigned_ratio:.2f}")
    if instability > 0.5:
        reasons.append(f"band_instability={instability:.2f}")
    if fragmentation > 0.6:
        reasons.append(f"fragmented_bands={n_bands}")
    return max(0.0, 1.0 - penalty), reasons


# --------------------------------------------------------------------------- #
# Bước 6 — Gộp dòng thành đoạn
# --------------------------------------------------------------------------- #


@dataclass
class LineBlock:
    id: str
    bbox: BBox
    text: str
    font_size: float = 10.0
    font_family: str = ""


def should_start_paragraph(
    prev: LineBlock,
    cur: LineBlock,
    *,
    column_width: float,
    line_height: float,
    head: LineBlock | None = None,
) -> tuple[bool, str]:
    """Quyết định `cur` mở đoạn mới. Trả (quyết định, lý do) để debug được.

    `head` là dòng ĐẦU của đoạn đang mở. Cần nó vì thụt lề chỉ đọc được khi so
    với dòng đầu đoạn, không phải với dòng ngay trước.
    """
    gap = cur.bbox.y0 - prev.bbox.y1
    if gap > PARAGRAPH_GAP_RATIO * line_height:
        return True, "gap"
    if abs(cur.font_size - prev.font_size) > PARAGRAPH_SIZE_DELTA:
        return True, "font_size"
    if cur.font_family and prev.font_family and cur.font_family != prev.font_family:
        return True, "font_family"
    if _LIST_MARKER.match(cur.text) or _REF_LABEL.match(cur.text):
        return True, "list_marker"
    if _is_hanging_indent(head or prev, cur, line_height=line_height):
        return False, ""
    if cur.bbox.x0 - prev.bbox.x0 > PARAGRAPH_INDENT_MIN:
        return True, "indent"
    # Tín hiệu mạnh nhất trong text justified: mọi dòng đều dài hết cột TRỪ dòng cuối.
    prev_text = prev.text.rstrip()
    if prev_text.endswith(_SENTENCE_END) and prev.bbox.width < SHORT_LAST_LINE_RATIO * column_width:
        return True, "short_terminal_line"
    return False, ""


def is_list_item(text: str) -> bool:
    """Dòng này mở một mục danh sách?

    Công khai vì bộ dựng IR cần đúng định nghĩa này để gán ElementType.LIST_ITEM
    — hai định nghĩa lệch nhau sẽ cho ra đoạn được gộp như danh sách nhưng lại
    mang style của đoạn văn.
    """
    return bool(_LIST_MARKER.match(text))


def _is_hanging_indent(
    head: LineBlock, cur: LineBlock, *, line_height: float
) -> bool:
    """`cur` có phải dòng nối của một mục danh sách không?

    Mục danh sách thụt NGƯỢC với đoạn văn: dòng đầu ra sát lề để chứa dấu đầu
    dòng, các dòng sau thụt vào ngang với chỗ chữ bắt đầu.

        • High-cost AI: Each AI request incurred a 0.18-point deduc-
          tion.

    Quy tắc "thụt lề = đoạn mới" đọc dòng thứ hai thành một đoạn riêng. Trên
    corpus thử, mọi mục danh sách dài hơn một dòng đều bị cắt đôi — và từ bị
    ngắt bằng gạch nối ở cuối dòng không còn cách nào nối lại, nên "deduction"
    ra thành "deduc-" và "tion." nằm ở hai đoạn khác nhau.

    Chốt bằng độ rộng của phần thụt: dấu đầu dòng hẹp, nên phần thụt của danh
    sách nhỏ. Thụt sâu hơn là cấu trúc khác (trích dẫn thụt lề, khối mã), không
    được gộp vào.
    """
    if not _LIST_MARKER.match(head.text):
        return False
    indent = cur.bbox.x0 - head.bbox.x0
    return PARAGRAPH_INDENT_MIN < indent <= HANGING_INDENT_MAX_RATIO * line_height


def merge_lines_into_paragraphs(
    lines: Sequence[LineBlock], *, column_width: float, line_height: float | None = None
) -> list[list[LineBlock]]:
    if not lines:
        return []
    ordered = sorted(lines, key=lambda l: (round(l.bbox.y0, 1), l.bbox.x0))
    lh = line_height or _median([l.bbox.height for l in ordered]) or 12.0

    paras: list[list[LineBlock]] = [[ordered[0]]]
    for prev, cur in zip(ordered, ordered[1:]):
        new_para, _ = should_start_paragraph(
            prev, cur, column_width=column_width, line_height=lh, head=paras[-1][0]
        )
        if new_para:
            paras.append([cur])
        else:
            paras[-1].append(cur)
    return paras


def is_continuation(prev_last: LineBlock, next_first: LineBlock, *, column_width: float) -> bool:
    """Đoạn có bị cắt qua ranh giới cột/trang không?

    Quan trọng cho chất lượng dịch: một câu bị cắt giữa hai cột, nếu dịch riêng
    từng nửa, sẽ ra hai mảnh vô nghĩa.
    """
    t = prev_last.text.rstrip()
    n = next_first.text.lstrip()
    if not t or not n:
        return False
    return (
        prev_last.bbox.width >= FULL_LINE_RATIO * column_width
        and not t.endswith(_SENTENCE_END)
        and not n[:1].isupper()
        and not _LIST_MARKER.match(n)
        and abs(prev_last.font_size - next_first.font_size) <= PARAGRAPH_SIZE_DELTA
    )


def _median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2.0


# --------------------------------------------------------------------------- #
# Đánh giá
# --------------------------------------------------------------------------- #


def evaluate_order(pred: Sequence[str], gold: Sequence[str]) -> dict[str, float]:
    """Kendall's tau + adjacency.

    `adjacency` (tỉ lệ cặp liền kề đúng) quan trọng hơn tau với bài toán dịch:
    đảo hai đoạn ở xa nhau ít hại hơn chèn nhầm một đoạn vào giữa một câu.
    """
    pos = {eid: i for i, eid in enumerate(gold)}
    seq = [pos[e] for e in pred if e in pos]
    if len(seq) < 2:
        return {"kendall_tau": 1.0, "adjacency": 1.0, "coverage": len(seq) / max(1, len(gold))}

    concordant = discordant = 0
    for i in range(len(seq)):
        for j in range(i + 1, len(seq)):
            if seq[i] < seq[j]:
                concordant += 1
            elif seq[i] > seq[j]:
                discordant += 1
    total = concordant + discordant
    tau = (concordant - discordant) / total if total else 1.0
    adjacency = sum(1 for a, b in zip(seq, seq[1:]) if b == a + 1) / (len(seq) - 1)
    return {"kendall_tau": tau, "adjacency": adjacency, "coverage": len(seq) / max(1, len(gold))}
