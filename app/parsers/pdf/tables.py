"""Table extractor — ghép ba nguồn tìm VÙNG, chung một bộ dựng lưới.

    pymupdf.find_tables()   ->  bảng có lưới
    đường kẻ ngang          ->  bảng booktabs (LaTeX không kẻ dọc bao giờ)
    caption "Table N"       ->  bảng KHÔNG KẺ, thứ hai nguồn trên đều mù
    dựng lưới tại chỗ       ->  HÀNG / CỘT / NỘI DUNG Ô

Thêm nguồn KHÔNG nới lỏng chốt nào: cả ba đi qua cùng _looks_like_grid().

KHÔNG dùng `import pymupdf.layout`. Nó bật model ONNX cho find_tables() ở phạm
vi TOÀN TIẾN TRÌNH — một import ở bất kỳ đâu cũng đổi hành vi của mọi lần gọi
sau đó, kể cả trong test. Đo trên corpus sau khi ba nguồn trên đã đủ:

    không layout   NIPS 3/3, ReWorld 7/7   Prime Agent  5.5s, ReWorld 15s
    có layout      NIPS 3/3, ReWorld 9/7   Prime Agent 19.8s, ReWorld 30s

Tức là chậm 2-4 lần để đổi lấy hai bảng THỪA. Nếu sau này cần bật lại, phải bật
tường minh ở một chỗ, không phải để nó lọt vào theo import của module khác.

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

STRADDLE_BOUNDARY_RATIO = 0.35
"""Ranh giới cột là nơi số ô cắt ngang tụt xuống dưới tỉ lệ này so với mức nền.

Dùng ngưỡng TƯƠNG ĐỐI chứ không phải số tuyệt đối. Số tuyệt đối không tồn tại
giá trị nào đúng cho mọi bảng — đo trên ba bảng của bài NIPS 2017:

    dung sai tuyệt đối 1 ô  ->  T1 ✓  T2 ✗(4/5)  T3 ✓
    dung sai tuyệt đối 2 ô  ->  T1 ✓  T2 ✓       T3 ✗(12/13)

Còn tín hiệu thật thì rõ ràng: tại ranh giới thật, số ô cắt ngang tụt từ 7-9
xuống 2. Đó là mức SỤT chứ không phải một con số. Ngưỡng tương đối 0.30-0.40
cho đúng cả ba bảng."""

STRADDLE_BASELINE_QUANTILE = 0.75
"""Mức nền lấy ở phân vị 75 của số ô cắt ngang, không lấy max — max bị một cột
dày bất thường kéo lệch."""

COLLISION_MAX_PASSES = 4
"""Số lượt tối đa của bước tách cột theo va chạm. Mỗi lượt chỉ tách được một
ranh giới cho mỗi cột, nên cột bị gộp ba lần cần ba lượt."""

MIN_DATA_ROWS_FOR_COLUMNS = 3
"""Ít hơn ngần này hàng dữ liệu thì không đủ tin cậy, quay lại dùng mọi hàng."""

COLUMN_MERGE_SLACK_PT = 1.5
"""Hai khoảng cách nhau dưới ngưỡng này vẫn coi là cùng cột (dung sai làm tròn)."""

RULED_MERGE_MIN_OVERLAP = 0.60
"""Vùng theo đường kẻ phải trùng ngang ít nhất bấy nhiêu với vùng find_tables
thì mới coi là cùng một bảng."""

RULED_MERGE_MAX_GAP_PT = 40.0
"""Thân bảng phải bắt đầu trong khoảng này dưới header. Xa hơn là một bảng khác
trên cùng trang."""

VRULE_MERGE_TOL_PT = 1.0
"""Đoạn kẻ dọc lệch nhau dưới ngưỡng này là cùng MỘT đường."""

VRULE_MIN_HEIGHT_RATIO = 0.50
"""Đường kẻ phải phủ ít nhất tỉ lệ này chiều cao bảng mới là ranh giới cột."""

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

    ruled = _regions_from_rules(page)
    if not regions:
        regions = ruled
    else:
        _extend_to_ruled_body(regions, ruled)

    # Gắn đường kẻ dọc nằm trong từng vùng
    vrules = [r for r in _iter_rules(page) if r[3] == "v"]
    for reg in regions:
        reg.vrules = _consolidate_vrules(vrules, reg.bbox)
    return regions


def _extend_to_ruled_body(regions: list[TableRegion], ruled: list[TableRegion]) -> None:
    """Nới vùng của find_tables xuống hết thân bảng theo đường kẻ ngang.

    find_tables() đôi khi chỉ trả về DẢI HEADER: trên ReWorld, bốn bảng ra vùng
    cao 12pt với hint 1 hàng, trong khi thân bảng nằm ngay bên dưới. Vùng một
    hàng thì bị loại ngay ở bước "ít nhất 2 hàng", nên bảng biến mất hoàn toàn
    và cả caption của nó thành mồ côi.

    Không bỏ hẳn find_tables mà thay bằng đường kẻ, vì hai nguồn giỏi hai việc
    khác nhau: find_tables ĐỊNH VỊ bảng chính xác (ít dương tính giả), đường kẻ
    ngang cho biết bảng KÉO DÀI tới đâu. Lấy hợp của hai cái giữ được cả hai.
    """
    for reg in regions:
        for other in ruled:
            if reg.bbox.horizontal_overlap(other.bbox) < RULED_MERGE_MIN_OVERLAP:
                continue
            if other.bbox.y1 <= reg.bbox.y1 + 1.0:
                continue
            # Thân bảng phải BẮT ĐẦU ngay quanh header, nếu không đó là một
            # bảng khác nằm phía dưới trên cùng trang.
            if other.bbox.y0 > reg.bbox.y1 + RULED_MERGE_MAX_GAP_PT:
                continue
            reg.bbox = BBox(
                x0=min(reg.bbox.x0, other.bbox.x0),
                y0=min(reg.bbox.y0, other.bbox.y0),
                x1=max(reg.bbox.x1, other.bbox.x1),
                y1=max(reg.bbox.y1, other.bbox.y1),
            )
            reg.hint_rows = 0  # gợi ý số hàng của header không còn đúng cho cả bảng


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
    """Ranh giới cột, suy bằng ĐẾM SỐ Ô CẮT NGANG từng vị trí x.

    Thứ tự ưu tiên: đường kẻ dọc -> đếm ô cắt ngang -> projection.

    Vì sao không gộp khoảng x chồng nhau: một ô tiêu đề GỘP CỘT nhưng NGẮN sẽ
    bắc cầu hai cột. Trên Bảng 2 của bài NIPS 2017, ô 'BLEU' (311-337, rộng 26pt)
    nằm vắt giữa hai cột số liệu (292-315 và 331-359) và dính chúng làm một —
    5 cột thành 3. Lọc theo bề rộng không cứu được: 26pt là hẹp hơn trung vị.

    Đếm ô cắt ngang thì đúng bản chất: ranh giới cột là nơi HẦU NHƯ KHÔNG ô nào
    đi qua. Ô gộp cột chỉ là một vài ngoại lệ giữa hàng chục hàng.
    """
    inner = sorted(x for x in vrules if region.x0 + 2 < x < region.x1 - 2)
    densest = max((len(r) for r in cell_rows), default=0)
    if len(inner) >= MIN_COLS - 1 and len(inner) + 1 >= densest:
        return [region.x0, *inner, region.x1]

    intervals = [
        _group_bbox(g)[0:3:2] for row in cell_rows for g in row
    ]
    intervals = [(a, b) for a, b in intervals if b > a]
    if len(intervals) < MIN_COLS:
        return [region.x0, region.x1]

    # Quét trong PHẠM VI NỘI DUNG, không phải phạm vi vùng bảng.
    #
    # bbox của vùng thường rộng hơn nội dung (viền, lề trong). Khoảng trống ở
    # rìa đó không có ô nào đi qua, nên bị tính là ranh giới cột và sinh ra một
    # cột rỗng ở đầu/cuối bảng.
    content_x0 = min(a for a, _ in intervals)
    content_x1 = max(b for _, b in intervals)
    lo, hi = int(content_x0), int(content_x1) + 1
    width = hi - lo
    if width < 4:
        return [region.x0, region.x1]

    # straddle[x] = số ô đi xuyên qua vị trí x
    straddle = [0] * (width + 1)
    for a, b in intervals:
        i0 = max(0, int(a) - lo + 1)
        i1 = min(width, int(b) - lo)
        for x in range(i0, i1):
            straddle[x] += 1

    # Mức nền = phân vị 75 của số ô cắt ngang tại các vị trí có ô đi qua.
    # Ranh giới thật là nơi con số này TỤT MẠNH so với nền.
    nonzero = sorted(v for v in straddle if v > 0)
    if not nonzero:
        return [region.x0, region.x1]
    baseline = nonzero[min(len(nonzero) - 1, int(STRADDLE_BASELINE_QUANTILE * len(nonzero)))]
    tolerance = max(0, int(STRADDLE_BOUNDARY_RATIO * baseline))
    min_gap = max(MIN_COLUMN_GAP_PT, MIN_COLUMN_GAP_RATIO * region.width)

    bounds: list[float] = [region.x0]
    run_start: int | None = None
    for x in range(1, width):          # bỏ hai đầu: đó là rìa, không phải ranh giới
        if straddle[x] <= tolerance:
            if run_start is None:
                run_start = x
        else:
            if run_start is not None and x - run_start >= min_gap:
                bounds.append(lo + _boundary_in_run(straddle, run_start, x))
            run_start = None
    bounds.append(region.x1)

    if len(bounds) - 1 < MIN_COLS:
        return _projection_boundaries(cell_rows, region)

    # Lặp: thêm một ranh giới có thể làm lộ ra va chạm mới ở cột kế bên.
    for _ in range(COLLISION_MAX_PASSES):
        split = _split_columns_with_collisions(bounds, cell_rows)
        if len(split) == len(bounds):
            break
        bounds = split
    return bounds


def _boundary_in_run(straddle: list[int], start: int, end: int) -> float:
    """Vị trí đặt ranh giới bên trong một dải có ít ô cắt ngang.

    KHÔNG lấy điểm giữa dải: dải "ít ô cắt ngang" có thể vẫn chứa một vài ô, và
    điểm giữa rơi đúng vào giữa một ô thì ô đó bị cắt làm đôi (colspan giả).

    Trên Bảng 3 của bài NIPS 2017, cột train-steps rất thưa nên cả dải 357..405
    có ít ô đi qua; điểm giữa 381 nằm GIỮA ô "100K" (369-391), khiến ô này lấn
    sang cột PPL và nuốt luôn giá trị 4.92.

    Nên chọn chỗ THẬT SỰ trống (không ô nào đi qua) gần điểm giữa nhất. Ranh giới
    còn thiếu sẽ được _split_columns_with_collisions() bù lại.
    """
    mid = (start + end) / 2.0
    zeros: list[tuple[int, int]] = []
    z0: int | None = None
    for x in range(start, end):
        if straddle[x] == 0:
            if z0 is None:
                z0 = x
        elif z0 is not None:
            zeros.append((z0, x))
            z0 = None
    if z0 is not None:
        zeros.append((z0, end))

    if not zeros:
        return mid
    best = min(zeros, key=lambda z: abs((z[0] + z[1]) / 2.0 - mid))
    return (best[0] + best[1]) / 2.0


def _split_columns_with_collisions(
    bounds: list[float], cell_rows: list[list[list[dict]]]
) -> list[float]:
    """Chèn thêm ranh giới ở nơi hai ô CÙNG HÀNG rơi vào CÙNG một cột.

    Đó là bằng chứng trực tiếp của một ranh giới bị bỏ sót: trong một hàng,
    hai ô tách biệt không thể thuộc cùng một cột.

    Cần bước này vì bảng THƯA đánh lừa phép đếm ô cắt ngang: khi chỉ một hai
    hàng có dữ liệu ở vùng đó, số ô cắt ngang gần như bằng 0 trên cả một dải
    rộng, và cả dải bị gộp thành MỘT ranh giới thay vì hai. Trên Bảng 3 của bài
    NIPS 2017, cột ϵls và cột train-steps vì thế dính vào nhau ("0.1" + "100K"
    thành một ô "0.1100K").
    """
    extra: list[float] = []
    for row in cell_rows:
        seen: dict[int, tuple[float, float]] = {}
        for g in row:
            b = _group_bbox(g)
            col, _ = _assign_column({"bbox": list(b)}, bounds)
            prev = seen.get(col)
            if prev is not None:
                lo_end, hi_start = (prev[1], b[0]) if prev[0] <= b[0] else (b[1], prev[0])
                if hi_start - lo_end >= MIN_COLUMN_GAP_PT:
                    extra.append((lo_end + hi_start) / 2.0)
            seen[col] = (b[0], b[2])

    if not extra:
        return bounds

    merged = sorted(set(bounds) | set(extra))
    out = [merged[0]]
    for x in merged[1:]:
        if x - out[-1] >= MIN_COLUMN_GAP_PT:
            out.append(x)
    return out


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
                # covered[] là nhị phân nên cả dải đã chắc chắn trống: lấy điểm giữa.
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

    # Định cột từ HÀNG DỮ LIỆU, không tính header.
    #
    # Header là chỗ duy nhất có ô gộp cột, và một ô gộp NGẮN không lọc được bằng
    # bề rộng: trên Bảng 2 của bài NIPS 2017, ô 'BLEU' rộng 26pt (hẹp hơn trung
    # vị) nhưng nằm vắt giữa hai cột số liệu và dính chúng làm một.
    header_rows = _detect_header_rows(cell_rows)
    data_rows = cell_rows[header_rows:]
    ref_rows = data_rows if len(data_rows) >= MIN_DATA_ROWS_FOR_COLUMNS else cell_rows
    bounds = _column_boundaries(ref_rows, region.bbox, region.vrules)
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
                    # Dấu cách là bắt buộc: hai nhãn tiêu đề khác nhau gộp vào
                    # cùng một ô mà không có dấu phân cách ra "Attn. passesExtra
                    # cost" — một từ không tồn tại, và bản dịch sẽ dịch nó như
                    # một từ. bbox cũng phải nới, nếu không ô vẫn mang bbox cũ
                    # và mọi phép đo hình học sau đó (căn cột, thứ tự đọc) đọc
                    # sai vị trí của nó.
                    extra = spans_to_inline_content(group)
                    if host.content and extra:
                        host.content = [*host.content, InlineText(text=" "), *extra]
                    else:
                        host.content = [*host.content, *extra]
                    host.bbox = BBox.hull([host.bbox, BBox(x0=gb[0], y0=gb[1], x1=gb[2], y1=gb[3])])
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

    # Cổng chất lượng: một vùng chỉ là BẢNG nếu nội dung xếp thành lưới thật.
    ok, why = _looks_like_grid(cells, strict=region.source != "find_tables")
    if not ok:
        return None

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


MIN_MULTI_CELL_ROW_RATIO = 0.50
"""Tỉ lệ hàng phải có từ 2 ô trở lên. Văn xuôi thì gần như mọi hàng chỉ 1 ô."""

MIN_COLUMN_ALIGN_RATIO = 0.50
"""Tỉ lệ cột có mép trái thẳng hàng. Nhãn rải rác trong hình thì không thẳng."""

COLUMN_ALIGN_TOLERANCE_PT = 4.0


def _looks_like_grid(cells: list[TableCell], *, strict: bool) -> tuple[bool, str]:
    """Nội dung này có thật sự là lưới bảng không?

    Nhánh dự phòng theo đường kẻ ngang bắt nhầm rất nhiều: khung quanh phần tóm
    tắt, đường phân cách chân trang, viền hình. Trên tài liệu ReWorld, nó biến cả
    Abstract thành "bảng 16x2" và biến chú thích hình con thành "bảng 2x3".

    Hai dấu hiệu, đều rẻ:
      - hàng nhiều ô: bảng thật có nhiều hàng từ 2 ô trở lên; văn xuôi thì không
      - cột thẳng hàng: ô cùng cột có mép trái gần trùng nhau; nhãn trong hình
        thì mỗi cái một chỗ

    `strict` cho vùng đến từ nhánh đường kẻ; vùng do find_tables đưa ra đã qua
    một model nên chỉ cần điều kiện tối thiểu.
    """
    rows: dict[int, int] = {}
    cols: dict[int, list[tuple[float, float, float]]] = {}
    for c in cells:
        rows[c.row] = rows.get(c.row, 0) + 1
        cols.setdefault(c.col, []).append((c.bbox.x0, c.bbox.cx, c.bbox.x1))

    multi = sum(1 for n in rows.values() if n >= 2) / max(1, len(rows))
    if multi <= 0.0:
        return False, "khong co hang nao co 2 o"
    if not strict:
        return True, ""

    if multi < MIN_MULTI_CELL_ROW_RATIO:
        return False, f"multi_cell_row_ratio={multi:.2f}"

    aligned = sum(1 for xs in cols.values() if _column_is_aligned(xs)) / max(1, len(cols))
    if aligned < MIN_COLUMN_ALIGN_RATIO:
        return False, f"column_align_ratio={aligned:.2f}"
    return True, ""


def _column_is_aligned(edges: list[tuple[float, float, float]]) -> bool:
    """Cột này có thẳng hàng không — theo mép TRÁI, TÂM hoặc mép PHẢI.

    Chỉ đo mép trái là ngầm giả định mọi cột đều căn trái. Bảng 1 của bài NIPS
    2017 căn GIỮA: nội dung ô lệch trái phải rất nhiều nhưng tâm thì thẳng đều.
    Với giả định cũ, bảng đó ra tỉ lệ thẳng hàng 0.25 và bị loại — dù lưới dựng
    ra đã đúng hoàn toàn 6x4. Cột số căn phải cũng gặp đúng vấn đề đó.

    Bảng thật căn theo MỘT trong ba mốc; nhãn rải rác trong hình thì không theo
    mốc nào, nên chốt vẫn giữ nguyên tác dụng lọc dương tính giả.
    """
    if len(edges) < 2:
        return True
    return any(
        _pstdev([e[i] for e in edges]) < COLUMN_ALIGN_TOLERANCE_PT for i in (0, 1, 2)
    )


def _pstdev(xs: list[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    mean = sum(xs) / n
    return (sum((x - mean) ** 2 for x in xs) / n) ** 0.5


def _detect_header_rows(cell_rows: list[list[list[dict]]]) -> int:
    """Số dòng baseline thuộc phần tiêu đề.

    Hai dấu hiệu, dùng nối tiếp nhau:

    1. Dòng dữ liệu ĐẦU TIÊN là dòng đầu tiên có ô là số thuần. Tiêu đề bảng
       khoa học thường trải nhiều baseline vì chỉ số dưới nằm riêng:

           train      PPL    BLEU   params
           N  d  dff  h  d  dv  P   ϵls
              model     k     drop  steps  (dev) (dev) x10^6

    2. Bảng không có ô số nào (bảng độ phức tạp: O(1), O(n log n)) thì dấu hiệu
       trên vô dụng. Khi đó dùng dạng DÒNG NỐI TIẾP của tiêu đề: dòng có ít ô
       hơn hẳn và mọi ô của nó nằm lọt bên dưới một ô của dòng trên
       ("Sequential" / "Operations").
    """
    if not cell_rows:
        return 0

    for i, row in enumerate(cell_rows[:4]):
        for g in row:
            txt = "".join(x.get("text", "") for x in g).strip()
            if txt and _is_numeric(txt):
                return max(1, i)

    header = 1
    widest = max((len(r) for r in cell_rows), default=1)
    while header < min(3, len(cell_rows)):
        nxt = cell_rows[header]
        if not nxt or len(nxt) >= max(2, widest // 2):
            break
        if not all(_covered_by_row(g, cell_rows[header - 1]) for g in nxt):
            break
        header += 1
    return header


def _covered_by_row(group: list[dict], row_above: list[list[dict]]) -> bool:
    """Ô này có nằm lọt bên dưới một ô của dòng trên không?"""
    a0, _, a1, _ = _group_bbox(group)
    for other in row_above:
        b0, _, b1, _ = _group_bbox(other)
        if a0 >= b0 - 2.0 and a1 <= b1 + 2.0:
            return True
    return False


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

    # Sau khi gộp, colspan lấy từ nhiều dòng header khác nhau có thể chồng nhau:
    # ô cột 3 mang colspan 2 (phủ 3-4) trong khi cột 4 cũng có ô riêng.
    # TableElement sẽ raise nếu để lọt, nên kẹp lại theo cột kế tiếp.
    merged.sort(key=lambda c: c.col)
    for cur, nxt in zip(merged, merged[1:]):
        cur.colspan = max(1, min(cur.colspan, nxt.col - cur.col))

    shift = header_rows - 1
    for c in rest:
        c.row -= shift
    return merged + rest
