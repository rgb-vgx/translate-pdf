# 04 — Reading Order

Code: [`app/layout/reading_order.py`](../app/layout/reading_order.py)

Đây là bài toán quyết định chất lượng bản dịch nhiều hơn cả model dịch: sai thứ tự đọc
thì mọi câu đều đúng ngữ pháp nhưng cả tài liệu vô nghĩa.

---

## 1. Vì sao sort theo `(y, x)` luôn sai

```
┌──────────────┬──────────────┐
│ paragraph A  │ paragraph C  │   sort theo (y, x)  ->  A C B D   ✗
│ paragraph B  │ paragraph D  │   mong muốn         ->  A B C D   ✓
└──────────────┴──────────────┘
```

Và sort theo `(x, y)` cũng sai ngay khi trang có tiêu đề chạy hết chiều ngang:

```
┌─────────────────────────────┐
│ TITLE (full width)          │   sort theo (x, y) -> TITLE, A, B, C, D  (may mắn đúng)
├──────────────┬──────────────┤
│ paragraph A  │ paragraph C  │   nhưng thêm một figure full-width ở giữa:
│ paragraph B  │ paragraph D  │
├─────────────────────────────┤
│ FIGURE (full width)         │   sort theo (x,y) -> TITLE, A, B, E, F, C, D, FIGURE  ✗
├──────────────┬──────────────┤
│ paragraph E  │ paragraph F  │
└──────────────┴──────────────┘
```

Cả hai cách sort đơn giản đều gãy. Cần một thuật toán hiểu **cấu trúc**.

---

## 2. Thuật toán: Span-aware XY-cut

Ý tưởng cốt lõi: **trang không có một số cột duy nhất — nó có nhiều DẢI (band),
mỗi dải có số cột riêng.**

```
BAND 0  (1 cột)   TITLE, AUTHORS, ABSTRACT
BAND 1  (2 cột)   A B | C D
BAND 2  (1 cột)   FIGURE + CAPTION (spanning)
BAND 3  (2 cột)   E F | G H
```

Thứ tự đọc = duyệt band từ trên xuống, trong mỗi band duyệt cột từ trái sang phải,
trong mỗi cột duyệt block từ trên xuống.

### Pipeline 7 bước

```mermaid
flowchart TD
    S0["0. Chuẩn hoá toạ độ<br/>khử rotation, trừ CropBox"] --> S1
    S1["1. Tách marginalia<br/>header/footer/page number<br/>(cần ngữ cảnh NHIỀU TRANG)"] --> S2
    S2["2. Cắt band<br/>block spanning = ranh giới"] --> S3
    S3["3. Detect cột trong từng band<br/>projection profile"] --> S4
    S4["4. Gán block vào cột<br/>theo horizontal overlap"] --> S5
    S5["5. Sắp xếp trong cột<br/>y0 rồi x0"] --> S6
    S6["6. Gộp dòng thành đoạn<br/>leading + indent + font"] --> S7
    S7["7. Ràng buộc logic<br/>caption theo figure,<br/>footnote xuống cuối,<br/>nối đoạn qua cột/trang"] --> C
    C{"confidence >= 0.6?"} -->|có| OUT["reading_order"]
    C -->|không| VLM["escalate: layout model / VLM<br/>chỉ lấy THỨ TỰ, không lấy nội dung"]
    VLM --> OUT
```

### Bước 1 — Marginalia (phải làm ở mức tài liệu, không phải mức trang)

Header/footer chỉ nhận ra được khi so sánh **giữa các trang**:

```python
def detect_marginalia(pages) -> set[str]:
    """Block lặp lại ở cùng một dải y trên >= 40% số trang là marginalia."""
    top_band, bottom_band = 0.08, 0.92        # tỉ lệ chiều cao trang
    buckets: dict[tuple[str, int], list[str]] = defaultdict(list)
    for p in pages:
        for b in p.blocks:
            rel_y = b.bbox.cy / p.height
            if not (rel_y < top_band or rel_y > bottom_band):
                continue
            # chuẩn hoá: số trang thay đổi nên phải xoá chữ số
            sig = re.sub(r"\d+", "#", b.text.strip().lower())[:60]
            band = 0 if rel_y < top_band else 1
            buckets[(sig, band)].append(b.id)
    threshold = max(2, int(0.40 * len(pages)))
    return {bid for ids in buckets.values() if len(ids) >= threshold for bid in ids}
```

Chuẩn hoá chữ số (`re.sub(r"\d+", "#", ...)`) là chi tiết bắt buộc: footer
`"Proceedings of ACL 2024 — page 7"` khác nhau từng trang nhưng cùng một signature.

Marginalia **không bị xoá khỏi IR** (vi phạm P6) — chúng được gắn type
`HEADER`/`FOOTER`/`PAGE_NUMBER`, bị loại khỏi luồng reading order chính,
và mặc định không dịch.

### Bước 2 — Cắt band

```python
def cut_bands(blocks, text_area) -> list[Band]:
    SPAN_RATIO = 0.80
    spanning = [b for b in blocks
                if b.bbox.width >= SPAN_RATIO * text_area.width
                and not overlaps_vertically_with_narrow_blocks(b, blocks)]
    ...
```

Điều kiện thứ hai (`not overlaps_vertically_with_narrow_blocks`) là bảo vệ quan trọng:
một tiêu đề bảng rộng nằm **bên trong** một cột không được coi là ranh giới band.
Nếu bỏ điều kiện này, mọi bảng rộng sẽ chặt vụn trang thành hàng chục band.

### Bước 3 — Column detection trong band

Projection profile trên trục x, nhưng chỉ tính trên các block **của band đó**:

```python
def detect_columns(blocks, band_bbox, page_width) -> list[Column]:
    bins = [0.0] * int(page_width) + [0.0]
    for b in blocks:
        for x in range(int(b.bbox.x0), min(int(b.bbox.x1) + 1, len(bins))):
            bins[x] += b.bbox.height

    total = sum(bins)
    min_gutter = max(8.0, 0.018 * page_width)     # ~11pt trên A4
    runs = zero_runs(bins, min_width=min_gutter)
    # gutter thật phải có khối lượng text đáng kể ở CẢ HAI phía
    gutters = [r for r in runs
               if sum(bins[:r.start]) > 0.12 * total
               and sum(bins[r.end:]) > 0.12 * total]
    return split_by_gutters(band_bbox, gutters)
```

### Bước 6 — Gộp dòng thành đoạn

Đây là nơi quyết định "đoạn văn" là gì, và nó ảnh hưởng trực tiếp tới chất lượng dịch:
chia sai thì LLM nhận nửa câu.

Bắt đầu đoạn mới khi **bất kỳ** điều kiện nào đúng:

| Điều kiện | Ngưỡng | Ghi chú |
|---|---|---|
| Khoảng cách dọc lớn | `gap > 0.65 * line_height` | `\parskip` |
| Thụt đầu dòng | `x0 > col.x0 + 0.4 * indent_unit` | `\parindent`, thường 1em ≈ 10–15pt |
| Đổi cỡ chữ | `abs(size - prev_size) > 0.6pt` | heading, footnote |
| Đổi họ font | family khác | |
| Dòng trước là dòng cuối đoạn | dòng trước kết thúc bằng `.!?:` **và** ngắn hơn `0.85 * col.width` | quan trọng với text justified |
| Bắt đầu bằng marker danh sách | `^[•\-–*]\s` hoặc `^\(?\d+[.)]\s` | list item |

Điều kiện "dòng ngắn + kết thúc bằng dấu chấm" là tín hiệu mạnh nhất trong text
justified: mọi dòng trong đoạn đều dài hết cột, **trừ dòng cuối**.

### Bước 7 — Nối đoạn qua ranh giới cột/trang

```python
def is_continuation(prev_last_line, next_first_line) -> bool:
    t = prev_last_line.text.rstrip()
    n = next_first_line.text.lstrip()
    return (
        len(prev_last_line) > 0.90 * prev_last_line.column_width  # dòng trước bị đầy
        and not t.endswith((".", "!", "?", ":", ";"))             # chưa kết câu
        and not n[:1].isupper()                                    # không phải câu mới
        and next_first_line.indent < 2.0                           # không thụt đầu dòng
        and same_style(prev_last_line, next_first_line)
    )
```

Nếu đúng → hai block được **merge thành một element** với
`layout_hints.continues_from` / `continues_to` ghi lại ranh giới gốc.
Renderer dùng thông tin này để biết đoạn có thể lại bị cắt qua cột lần nữa.

Điều này cực kỳ quan trọng cho chất lượng dịch: một câu bị cắt giữa hai cột,
nếu dịch riêng từng nửa, sẽ ra hai mảnh vô nghĩa.

---

## 3. Confidence & escalation

```python
def order_confidence(page) -> float:
    penalties = 0.0
    penalties += 0.30 * overlap_ratio(page.blocks)          # block chồng nhau
    penalties += 0.25 * unassigned_ratio(page.blocks)       # không thuộc cột nào
    penalties += 0.20 * (1 - gutter_clarity(page))          # gutter mờ
    penalties += 0.15 * band_instability(page)              # số cột đổi liên tục
    penalties += 0.10 * min(1.0, page.n_bands / 12)         # trang quá vụn
    return max(0.0, 1.0 - penalties)
```

`confidence < 0.6` → escalate. Nhưng escalate như thế nào mới là điểm quan trọng:

### VLM chỉ được cho THỨ TỰ, không được cho NỘI DUNG

```python
def reconcile_order_from_model(native_blocks, model_regions):
    """Model layout/VLM trả về region đã sắp thứ tự. Ta CHỈ lấy thứ tự đó và
    áp lên các block native — nội dung text vẫn 100%% từ native extraction."""
    for blk in native_blocks:
        best, score = best_match_by_iou(blk, model_regions)
        blk.order_key = (best.order, blk.bbox.y0) if score >= 0.5 else (10_000, blk.bbox.y0)
        if score < 0.5:
            blk.issues.append(Issue(code=IssueCode.NO_LAYOUT_MATCH, element_id=blk.id))
    return sorted(native_blocks, key=lambda b: b.order_key)
```

Lý do: model đọc **thứ tự** rất giỏi (đó là bài toán thị giác), nhưng sinh **text**
thì có thể hallucinate, bỏ chữ, sửa số. Text native luôn chính xác 100% khi có sẵn.
Đây là nguyên tắc chung của cả hệ thống (ADR-3).

---

## 4. Trường hợp XY-cut vẫn thất bại

| Layout | Vì sao gãy | Xử lý |
|---|---|---|
| Magazine kiểu bậc thang (non-Manhattan) | không tồn tại đường cắt thẳng | VLM full-page order |
| Text bọc quanh hình (text wrap) | hình cắt cột làm đôi | cho phép "cột ảo": bỏ qua block figure khi projection |
| Form / hoá đơn | quan hệ nhãn-giá trị theo hàng | model chuyên dụng, ngoài phạm vi MVP |
| Slide 2 khối cạnh nhau | thứ tự phụ thuộc ngữ nghĩa | heuristic: khối có heading nhỏ trước |
| Bảng nằm ngang (rotated 90°) | span có `dir != (1,0)` | phát hiện qua `span.dir`, xoay cục bộ rồi xử lý |

Trường hợp text-wrap đáng nói vì rất phổ biến trong sách giáo trình: giải pháp là
**loại figure/table ra khỏi projection profile** khi detect cột, rồi chèn chúng trở lại
vào chuỗi theo `y0` sau khi đã có thứ tự text. Nếu không, một hình đặt giữa trang
sẽ tạo ra hai "cột" giả.

---

## 5. Đánh giá reading order

Metric chuẩn: **Kendall's tau** giữa thứ tự dự đoán và thứ tự người gắn nhãn.

```python
def evaluate(pred_order: list[str], gold_order: list[str]) -> dict[str, float]:
    pos = {eid: i for i, eid in enumerate(gold_order)}
    seq = [pos[e] for e in pred_order if e in pos]
    tau = kendall_tau(seq, sorted(seq))
    # metric bổ sung quan trọng hơn tau với dịch thuật:
    adjacent = sum(1 for a, b in zip(seq, seq[1:]) if b == a + 1) / max(1, len(seq) - 1)
    return {"kendall_tau": tau, "adjacency": adjacent}
```

`adjacency` (tỉ lệ cặp liền kề đúng) quan trọng hơn `kendall_tau` cho bài toán dịch:
đảo hai đoạn ở xa nhau ít hại hơn là chèn nhầm một đoạn vào giữa một câu.

Mục tiêu MVP: `adjacency >= 0.97` trên corpus arXiv 2 cột, `kendall_tau >= 0.95`.
