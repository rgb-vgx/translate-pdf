"""Table extractor — ghép hai nguồn để lấy cái tốt nhất của mỗi bên.

    pymupdf.find_tables()   ->  VÙNG bảng (tìm được 3/3 trên bài NIPS 2017,
                                hơn cả Solid Converter vốn chỉ thấy 2)
    dựng lưới tại chỗ       ->  HÀNG / CỘT / NỘI DUNG Ô

Vì sao không dùng luôn `Table.extract()` của PyMuPDF: nó tìm vùng tốt nhưng
lưới thô và nội dung ô vỡ. Đo trên Bảng 3 của bài NIPS 2017:

    PyMuPDF .extract()   8 hàng x 3 cột,  ô = '492 258 65\\n. .'
    Solid Converter     23 hàng x 13 cột, ô = '4.92', '25.8', '65'
    module này          26 hàng,          ô = '4.92', '25.8', '65'

Kiểu vỡ '492 258 65\\n. .' chính là lỗi đã làm mất mục tham khảo [9]: các mảnh
của cùng một dòng nằm ở baseline lệch nhau vài phần mười point rồi bị sắp sai
thứ tự. app/parsers/spans.py xử lý đúng chuyện đó, nên ở đây dùng lại nó.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.domain.ir.enums import Alignment, ElementType, IssueCode, ParserTier, Severity
from app.domain.ir.geometry import BBox
from app.domain.ir.inline import InlineText
from app.domain.ir.models import Issue, SourceRef, TableCell, TableElement
from app.parsers.spans import cluster_by_baseline, merge_scripts, spans_to_inline_content

# --------------------------------------------------------------------------- #
# Ngưỡng — giá trị khởi điểm, cần calibrate trên golden corpus
# --------------------------------------------------------------------------- #

REGION_PAD = 2.0
"""Nới vùng bảng vài point khi lọc span: bbox của find_tables bám khá sát."""

MIN_COLUMN_GAP_RATIO = 0.012
"""Khoảng hở ngang tối thiểu (theo bề rộng bảng) để tách hai cột."""

MIN_COLUMN_GAP_PT = 4.0

COLUMN_ANCHOR_MIN_ROWS = 2
"""Một ranh giới cột phải xuất hiện ở ít nhất bằng này hàng mới được tin."""

CELL_GAP_RATIO = 0.60
"""Khoảng hở giữa hai span nhỏ hơn tỉ lệ này (theo cỡ chữ) = CÙNG một ô.

Đây là ngưỡng quan trọng nhất của module. Một ô như "O(n2 · d)" được LaTeX vẽ
thành 6 span rời (`O(`, `n`, `2`, `·`, `d`, `)`) cách nhau dưới 2pt, trong khi
hai cột cách nhau 10-30pt. Không gom span thành ô trước khi suy cột thì hàng
vụn nhất sẽ quyết định số cột — Bảng 1 ra 18 cột, Bảng 3 ra 45."""

CELL_GAP_MIN_PT = 3.0

COLSPAN_WIDTH_FACTOR = 2.2
"""Ô rộng hơn ngưỡng này (theo bề rộng ô trung vị) là ô gộp cột — không dùng nó
để định ranh giới cột, nếu không nó dính hết các cột nó phủ làm một."""

COLUMN_MERGE_SLACK_PT = 1.5
"""Hai khoảng cách nhau dưới ngưỡng này vẫn coi là cùng cột (dung sai làm tròn)."""

VRULE_MERGE_TOL_PT = 1.0
"""Đoạn kẻ dọc lệch nhau dưới ngưỡng này là cùng MỘT đường."""

VRULE_MIN_HEIGHT_RATIO = 0.50
"""Đường kẻ phải phủ ít nhất tỉ lệ này chiều cao bảng mới là ranh giới cột."""
"""Hai khoảng cách nhau dưới ngưỡng này vẫn coi là cùng cột (dung sai làm tròn)."""

RULE_MAX_THICKNESS = 1.6
"""Nét dày hơn ngưỡng này không còn là đường kẻ bảng."""

MIN_ROWS = 2
MIN_COLS = 2

MIN_REGION_WIDTH_PT = 60.0
MIN_REGION_HEIGHT_PT = 18.0
"""Vùng nhỏ hơn ngưỡng này không phải bảng. Cần chốt này vì GẠCH PHÂN SỐ trong
công thức toán cũng là đường kẻ ngang — trên bài NIPS 2017 chúng sinh ra ba
"bảng" cỡ 23x2 point ở trang 3."""


@dataclass
class TableRegion:
    """Vùng chữ nhật được cho là một bảng."""

    bbox: BBox
    source: str = "find_tables"
    hint_rows: int = 0
    hint_cols: int = 0
    header_names: list[str] = field(default_factory=list)
    vrules: list[float] = field(default_factory=list)
    """Toạ độ x của đường kẻ dọc bên trong vùng. Bảng LaTeX booktabs không có
    cái nào — khi đó ranh giới cột phải suy từ khoảng hở."""


# --------------------------------------------------------------------------- #
# 1. Tìm vùng bảng
# --------------------------------------------------------------------------- #


def find_table_regions(page) -> list[TableRegion]:
    """Tìm vùng bảng trên một trang PyMuPDF.

    Ưu tiên find_tables(); nếu không có thì suy từ đường kẻ ngang kiểu booktabs.
    Không raise: PDF là untrusted input (P6).
    """
    regions: list[TableRegion] = []
    try:
        finder = page.find_tables()
        for t in finder.tables:
            x0, y0, x1, y1 = t.bbox
            if x1 - x0 < 20 or y1 - y0 < 10:
                continue
            names = []
            try:
                names = [n for n in (t.header.names if t.header else []) if n]
            except Exception:  # noqa: BLE001
                names = []
            regions.append(
                TableRegion(
                    bbox=BBox(x0=x0, y0=y0, x1=x1, y1=y1),
                    source="find_tables",
                    hint_rows=getattr(t, "row_count", 0) or 0,
                    hint_cols=getattr(t, "col_count", 0) or 0,
                    header_names=names,
                )
            )
    except Exception:  # noqa: BLE001 — thiếu pymupdf.layout hoặc PDF dị dạng
        pass

    if not regions:
        regions = _regions_from_rules(page)

    # Gắn đường kẻ dọc nằm trong từng vùng
    vrules = [r for r in _iter_rules(page) if r[3] == "v"]
    for reg in regions:
        reg.vrules = _consolidate_vrules(vrules, reg.bbox)
    return regions


def _consolidate_vrules(vrules: list[tuple], region: BBox) -> list[float]:
    """Gộp các đoạn kẻ dọc thẳng hàng thành MỘT đường, rồi lọc theo chiều cao.

    PDF thường vẽ một đường kẻ dọc thành nhiều đoạn ngắn nối nhau (mỗi hàng một
    đoạn). Trên Bảng 3 của bài NIPS 2017, hai đường kẻ dọc xuất hiện dưới dạng
    44 đoạn ở đúng hai vị trí x — đếm thô cho ra 45 cột.

    Sau khi gộp còn phải lọc: một đường kẻ chỉ là ranh giới cột nếu nó chạy qua
    phần lớn chiều cao bảng. Đoạn ngắn thường là gạch trang trí hoặc dấu tick.
    """
    if region.height <= 0:
        return []

    inside = [
        (x, max(y0, region.y0), min(y1, region.y1))
        for x, y0, y1, _ in vrules
        if region.x0 - 2 <= x <= region.x1 + 2 and not (y1 < region.y0 or y0 > region.y1)
    ]
    if not inside:
        return []

    inside.sort()
    groups: list[list] = [[inside[0][0], [(inside[0][1], inside[0][2])]]]
    for x, y0, y1 in inside[1:]:
        if abs(x - groups[-1][0]) <= VRULE_MERGE_TOL_PT:
            groups[-1][1].append((y0, y1))
        else:
            groups.append([x, [(y0, y1)]])

    out: list[float] = []
    for x, segs in groups:
        segs.sort()
        covered = 0.0
        cur0, cur1 = segs[0]
        for a, b in segs[1:]:
            if a <= cur1 + 1.0:
                cur1 = max(cur1, b)
            else:
                covered += cur1 - cur0
                cur0, cur1 = a, b
        covered += cur1 - cur0
        if covered >= VRULE_MIN_HEIGHT_RATIO * region.height:
            out.append(x)
    return sorted(out)


def _regions_from_rules(page) -> list[TableRegion]:
    """Dự phòng: bảng LaTeX `booktabs` chỉ có 2-3 đường kẻ NGANG, không có kẻ dọc.

    Rất nhiều bộ dò bảng bỏ sót đúng nhóm này vì chúng đi tìm đường kẻ dọc — mà
    bảng LaTeX chuẩn không có cái nào (docs/01-classification.md §4).
    """
    hlines = [ln for ln in _iter_rules(page) if ln[3] == "h"]
    if len(hlines) < 2:
        return []

    hlines.sort(key=lambda ln: ln[1])
    out: list[TableRegion] = []
    group: list[tuple] = [hlines[0]]
    for ln in hlines[1:]:
        if ln[1] - group[-1][1] < 260 and _overlap(group[-1], ln) > 0.55:
            group.append(ln)
        else:
            if len(group) >= 2:
                out.append(_region_from_group(group))
            group = [ln]
    if len(group) >= 2:
        out.append(_region_from_group(group))
    return [r for r in out
            if r.bbox.width >= MIN_REGION_WIDTH_PT and r.bbox.height >= MIN_REGION_HEIGHT_PT]


def _region_from_group(group: list[tuple]) -> TableRegion:
    x0 = min(g[0] for g in group)
    x1 = max(g[2] for g in group)
    y0 = min(g[1] for g in group)
    y1 = max(g[1] for g in group)
    return TableRegion(bbox=BBox(x0=x0, y0=y0, x1=x1, y1=y1), source="ruling")


def _overlap(a: tuple, b: tuple) -> float:
    lo, hi = max(a[0], b[0]), min(a[2], b[2])
    if hi <= lo:
        return 0.0
    return (hi - lo) / max(1.0, min(a[2] - a[0], b[2] - b[0]))


def _iter_rules(page):
    """Sinh (x0, y, x1, 'h') cho kẻ ngang và (x, y0, y1, 'v') cho kẻ dọc."""
    try:
        drawings = page.get_drawings()
    except Exception:  # noqa: BLE001
        return
    for d in drawings:
        for item in d.get("items", []):
            kind = item[0]
            if kind == "l":
                p, q = item[1], item[2]
                if abs(p.y - q.y) < 0.6 and abs(p.x - q.x) > 8:
                    yield (min(p.x, q.x), (p.y + q.y) / 2, max(p.x, q.x), "h")
                elif abs(p.x - q.x) < 0.6 and abs(p.y - q.y) > 8:
                    yield ((p.x + q.x) / 2, min(p.y, q.y), max(p.y, q.y), "v")
            elif kind == "re":
                r = item[1]
                if r.height <= RULE_MAX_THICKNESS and r.width > 8:
                    yield (r.x0, (r.y0 + r.y1) / 2, r.x1, "h")
                elif r.width <= RULE_MAX_THICKNESS and r.height > 8:
                    yield ((r.x0 + r.x1) / 2, r.y0, r.y1, "v")


# --------------------------------------------------------------------------- #
# 2. Dựng lưới
# --------------------------------------------------------------------------- #


def _spans_in_region(raw_blocks: list[dict], region: BBox) -> list[dict]:
    out: list[dict] = []
    for b in raw_blocks:
        if b.get("type") != "text":
            continue
        for line in b.get("lines", []):
            for s in line.get("spans", []):
                if not s.get("text", "").strip():
                    continue
                x0, y0, x1, y1 = s["bbox"]
                if (
                    x0 >= region.x0 - REGION_PAD
                    and x1 <= region.x1 + REGION_PAD
                    and y0 >= region.y0 - REGION_PAD
                    and y1 <= region.y1 + REGION_PAD
                ):
                    out.append(s)
    return out


def _group_row_cells(row: list[dict]) -> list[list[dict]]:
    """Gom span liền nhau trong một hàng thành các ô.

    Ranh giới ô = khoảng hở lớn hơn CELL_GAP_RATIO lần cỡ chữ.
    """
    if not row:
        return []
    groups: list[list[dict]] = [[row[0]]]
    for s in row[1:]:
        prev = groups[-1][-1]
        size = max(float(prev.get("size", 10) or 10), float(s.get("size", 10) or 10))
        gap = s["bbox"][0] - prev["bbox"][2]
        if gap <= max(CELL_GAP_MIN_PT, CELL_GAP_RATIO * size):
            groups[-1].append(s)
        else:
            groups.append([s])
    return groups


def _group_bbox(group: list[dict]) -> tuple[float, float, float, float]:
    return (
        min(g["bbox"][0] for g in group),
        min(g["bbox"][1] for g in group),
        max(g["bbox"][2] for g in group),
        max(g["bbox"][3] for g in group),
    )


def _column_boundaries(
    cell_rows: list[list[list[dict]]], region: BBox, vrules: list[float]
) -> list[float]:
    """Ranh giới cột, suy bằng cách GỘP KHOẢNG X CHỒNG NHAU của các ô.

    Thứ tự ưu tiên: đường kẻ dọc -> gộp khoảng -> projection.

    Vì sao gộp khoảng chứ không cụm theo tâm: ô căn trái (nhãn hàng) và ô căn
    phải (số liệu) có tâm trôi theo độ dài nội dung, nên cụm theo tâm tách nhầm
    một cột thành nhiều. Khoảng x thì không trôi — ô cùng cột luôn chồng nhau:

        'N'    146-154        'd'    167-172        'dff'  207-217
        '6'    148-153        '512'  171-186        '2048' 202-222

    Ô RỘNG BẤT THƯỜNG bị loại khỏi việc định cột: đó là ô gộp nhiều cột
    (colspan), để nguyên sẽ dính hết các cột nó phủ thành một.
    """
    # Đường kẻ dọc chỉ được tin khi nó GIẢI THÍCH ĐƯỢC nội dung: không thể có
    # 13 ô trên một hàng nếu bảng chỉ có 3 cột. Trên Bảng 3 của bài NIPS 2017,
    # hai đường kẻ tìm được là VIỀN NGOÀI của khối giữa chứ không phải vách ngăn
    # cột — tin chúng thì 13 cột số liệu dồn hết vào một ô.
    inner = sorted(x for x in vrules if region.x0 + 2 < x < region.x1 - 2)
    densest = max((len(r) for r in cell_rows), default=0)
    if len(inner) >= MIN_COLS - 1 and len(inner) + 1 >= densest:
        return [region.x0, *inner, region.x1]

    intervals: list[tuple[float, float]] = []
    for row in cell_rows:
        for g in row:
            b = _group_bbox(g)
            if b[2] > b[0]:
                intervals.append((b[0], b[2]))
    if len(intervals) < MIN_COLS:
        return [region.x0, region.x1]

    widths = sorted(b - a for a, b in intervals)
    median_w = widths[len(widths) // 2] or 1.0
    narrow = [iv for iv in intervals if (iv[1] - iv[0]) <= COLSPAN_WIDTH_FACTOR * median_w]
    if len(narrow) < MIN_COLS:
        narrow = intervals

    narrow.sort()
    merged: list[list[float]] = [list(narrow[0])]
    for a, b in narrow[1:]:
        if a <= merged[-1][1] + COLUMN_MERGE_SLACK_PT:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])

    if len(merged) < MIN_COLS:
        return _projection_boundaries(cell_rows, region)

    bounds = [region.x0]
    for cur, nxt in zip(merged, merged[1:]):
        bounds.append((cur[1] + nxt[0]) / 2.0)
    bounds.append(region.x1)
    return bounds


def _projection_boundaries(cell_rows: list[list[list[dict]]], region: BBox) -> list[float]:
    span_all = [s for row in cell_rows for g in row for s in g]
    if not span_all:
        return [region.x0, region.x1]

    lo, hi = int(region.x0), int(region.x1) + 1
    width = hi - lo + 1
    covered = [False] * (width + 1)
    for s in span_all:
        a = max(0, int(s["bbox"][0]) - lo)
        b = min(width, int(s["bbox"][2]) - lo)
        for x in range(a, b + 1):
            covered[x] = True

    min_gap = max(MIN_COLUMN_GAP_PT, MIN_COLUMN_GAP_RATIO * region.width)
    bounds: list[float] = [region.x0]
    run_start: int | None = None
    for x in range(width + 1):
        if not covered[x]:
            if run_start is None:
                run_start = x
        else:
            if run_start is not None and x - run_start >= min_gap:
                bounds.append(lo + (run_start + x) / 2.0)
            run_start = None
    bounds.append(region.x1)
    return bounds


def _assign_column(span: dict, bounds: list[float]) -> tuple[int, int]:
    """Trả (cột bắt đầu, colspan) cho một span.

    Cột bắt đầu lấy theo TÂM span: mép trái hay bị lệch với ô căn phải (số liệu
    trong bảng khoa học gần như luôn căn phải hoặc căn theo dấu thập phân).
    """
    x0, x1 = span["bbox"][0], span["bbox"][2]
    cx = (x0 + x1) / 2.0
    n = len(bounds) - 1

    start = 0
    for i in range(n):
        if bounds[i] <= cx < bounds[i + 1]:
            start = i
            break
        if cx >= bounds[-1]:
            start = n - 1

    end = start
    for i in range(start, n):
        if x1 > bounds[i + 1] + 0.5:
            end = i + 1
        else:
            break
    end = min(end, n - 1)
    return start, max(1, end - start + 1)


def build_table_element(
    region: TableRegion,
    raw_blocks: list[dict],
    *,
    page: int,
    element_id: str,
    reading_order: int,
) -> TableElement | None:
    """Dựng TableElement từ một vùng bảng. Trả None nếu vùng không đủ giống bảng."""
    spans = _spans_in_region(raw_blocks, region.bbox)
    if len(spans) < 4:
        return None

    spans = merge_scripts(spans)
    rows = cluster_by_baseline(spans)
    if len(rows) < MIN_ROWS:
        return None

    # Gom span thành ô TRƯỚC khi suy cột — xem CELL_GAP_RATIO.
    cell_rows = [_group_row_cells(r) for r in rows]
    bounds = _column_boundaries(cell_rows, region.bbox, region.vrules)
    n_cols = len(bounds) - 1
    if n_cols < MIN_COLS:
        return None

    issues: list[Issue] = []
    cells: list[TableCell] = []
    occupied: set[tuple[int, int]] = set()

    for r_idx, row_groups in enumerate(cell_rows):
        for group in row_groups:
            gb = _group_bbox(group)
            c_idx, colspan = _assign_column({"bbox": list(gb)}, bounds)
            colspan = max(1, min(colspan, n_cols - c_idx))

            if (r_idx, c_idx) in occupied:
                # Ô đã bị colspan của ô trước phủ lên: gộp nội dung vào ô đó chứ
                # không tạo ô chồng nhau (TableElement sẽ raise), và cũng không
                # bỏ đi (mất nội dung là vi phạm P6).
                host = next(
                    (c for c in reversed(cells)
                     if c.row == r_idx and c.col <= c_idx < c.col + c.colspan),
                    None,
                )
                if host is not None:
                    host.content = [*host.content, *spans_to_inline_content(group)]
                    continue

            while colspan > 1 and any((r_idx, c_idx + k) in occupied for k in range(colspan)):
                colspan -= 1
            for k in range(colspan):
                occupied.add((r_idx, c_idx + k))

            cells.append(
                TableCell(
                    id=f"{element_id}_r{r_idx}c{c_idx}",
                    row=r_idx,
                    col=c_idx,
                    colspan=colspan,
                    bbox=BBox(x0=gb[0], y0=gb[1], x1=gb[2], y1=gb[3]),
                    content=spans_to_inline_content(group),
                    align=Alignment.LEFT,
                    confidence=0.9 if region.source == "find_tables" else 0.75,
                )
            )

    if not cells:
        return None

    header_rows = _detect_header_rows(cell_rows)
    for c in cells:
        if c.row < header_rows:
            c.is_header = True
    if header_rows > 1:
        cells = _merge_header_cells(cells, header_rows)
        n_rows_total = len(rows) - (header_rows - 1)
        header_rows = 1
    else:
        n_rows_total = len(rows)

    if region.hint_rows and abs(len(rows) - region.hint_rows) > max(3, region.hint_rows * 0.5):
        # Lệch nhiều so với ước lượng của find_tables -> đáng ngờ, gắn cờ chứ
        # không im lặng chấp nhận (P6).
        issues.append(
            Issue(
                code=IssueCode.TABLE_STRUCTURE_UNCERTAIN,
                severity=Severity.INFO,
                element_id=element_id,
                page=page,
                detail={"rows_built": len(rows), "rows_hint": region.hint_rows},
            )
        )

    return TableElement(
        id=element_id,
        page=page,
        bbox=region.bbox,
        reading_order=reading_order,
        n_rows=n_rows_total,
        n_cols=n_cols,
        cells=cells,
        header_rows=header_rows,
        has_ruling=region.source == "ruling",
        confidence=0.9 if region.source == "find_tables" else 0.75,
        source_ref=SourceRef(
            tier=ParserTier.LAYOUT,
            parser="pymupdf.find_tables+grid",
            version="1.28",
        ),
        issues=issues,
    )


def _detect_header_rows(cell_rows: list[list[list[dict]]]) -> int:
    """Số dòng baseline thuộc phần tiêu đề.

    Tiêu đề bảng khoa học thường trải nhiều baseline vì chỉ số dưới nằm riêng:

        train      PPL    BLEU   params
        N  d  dff  h  d  dv  P   ϵls
           model     k     drop  steps  (dev) (dev) x10^6

    Dấu hiệu: dòng tiêu đề KHÔNG chứa ô nào là số thuần. Dòng dữ liệu đầu tiên
    thì có.
    """
    for i, row in enumerate(cell_rows[:4]):
        for g in row:
            txt = "".join(x.get("text", "") for x in g).strip()
            if txt and _is_numeric(txt):
                return i
    return min(1, len(cell_rows))


def _is_numeric(text: str) -> bool:
    t = text.replace(",", "").replace("%", "").strip()
    if not t:
        return False
    try:
        float(t)
        return True
    except ValueError:
        return False


def _merge_header_cells(cells: list[TableCell], header_rows: int) -> list[TableCell]:
    """Gộp các dòng tiêu đề thành MỘT dòng, ghép theo cột.

    Giữ nguyên nhiều dòng tiêu đề làm bảng có dòng rỗng lỗ chỗ và làm hỏng
    việc dịch: "d" và "model" thành hai ô ở hai dòng thay vì một ô "d model".
    """
    if header_rows <= 1:
        return cells

    by_col: dict[int, list[TableCell]] = {}
    rest: list[TableCell] = []
    for c in cells:
        if c.row < header_rows:
            by_col.setdefault(c.col, []).append(c)
        else:
            rest.append(c)

    merged: list[TableCell] = []
    for col, group in sorted(by_col.items()):
        group.sort(key=lambda c: c.row)
        head = group[0]
        content = list(head.content)
        for c in group[1:]:
            if content and c.content:
                content.append(InlineText(text=" "))
            content.extend(c.content)
        head.content = content
        head.row = 0
        head.is_header = True
        head.bbox = BBox.hull([c.bbox for c in group])
        head.colspan = max(c.colspan for c in group)
        merged.append(head)

    shift = header_rows - 1
    for c in rest:
        c.row -= shift
    return merged + rest
