# 02 — Parser Strategy, Abstraction & Fallback Ladder

## 1. Parser hierarchy — 5 tầng, chi phí tăng theo cấp số nhân

```
Tier 0  Inspector            ~3 ms/page    CPU   luôn chạy
Tier 1  Native extraction    ~8 ms/page    CPU   luôn chạy nếu text usable
Tier 2  Layout analysis      ~35 ms/page   GPU   khi layout phức tạp / gate fail
Tier 3  Specialist rec.      ~150 ms/region GPU  chỉ region rủi ro cao
Tier 4  OCR                  ~250 ms/page  GPU   khi không có native text
Tier 5  Document VLM         ~4-10 s/page  GPU   fallback cuối cùng
```

Khoảng cách **Tier 3 → Tier 5 là ~50×**. Toàn bộ thiết kế fallback chỉ nhằm một việc:
**không bao giờ trả tiền Tier 5 cho nội dung mà Tier 1 đã làm đúng.**

### Tier 1 — Native extraction (PyMuPDF)

Lấy ra ở mức **char**, không phải mức block:

```python
page.get_text("rawdict")   # blocks -> lines -> spans -> chars
```

Vì sao cần char-level:
- Tính chính xác bbox của cụm inline math (một chuỗi char dùng font CMMI ở giữa câu).
- Phát hiện superscript/subscript qua `origin.y` lệch so với baseline dòng.
- Xác định vị trí chèn placeholder chính xác theo offset ký tự.
- Đo `right_margin_variance` cho LaTeX fingerprint.

Cùng lúc lấy:
- `page.get_images(full=True)` + `page.get_image_rects()` → figure candidates
- `page.get_drawings()` → ruling lines, khung, background rect
- `page.get_links()` → URL (protected content)
- `page.rotation`, `page.cropbox`, `page.mediabox` → chuẩn hoá toạ độ

**Chuẩn hoá toạ độ ngay tại đây, một lần duy nhất.** Mọi bbox trong IR dùng hệ:
origin **top-left**, đơn vị **point**, đã áp dụng rotation và trừ offset của CropBox.
Đây là nguồn bug kinh điển — nếu để mỗi tầng tự xử lý sẽ sai ở đúng những PDF khó nhất.

### Tier 2 — Layout analysis

Hai lựa chọn, dùng **cả hai**:

**(a) Deterministic geometric** (mặc định, CPU, ~5ms):
column detection + block clustering + heading detection theo font size. Xem [04](04-reading-order.md).

**(b) Layout model** (GPU, ~20–40ms/page): `DocLayout-YOLO` hoặc `PP-DocLayoutV2`.
Trả về region: `title | text | list | table | figure | caption | formula | header | footer | footnote | reference`.

**Cách kết hợp — reconcile, không thay thế:**

```python
def reconcile(native_blocks, model_regions) -> list[Region]:
    """Model cho NHÃN và THỨ TỰ. Native cho NỘI DUNG và BBOX chính xác."""
    for blk in native_blocks:
        best = argmax(model_regions, key=lambda r: iou(blk.bbox, r.bbox))
        if iou(blk.bbox, best.bbox) >= 0.5:
            blk.label = best.label
            blk.order_hint = best.order
            blk.confidence = min(blk.confidence, best.score)
        else:
            blk.label = geometric_label(blk)      # fallback deterministic
            blk.confidence *= 0.8
            blk.issues.append("no_layout_match")
    # Region model thấy mà native không có -> vùng chỉ có ảnh, hoặc text bị miss
    for r in unmatched(model_regions):
        if r.label in {"table", "formula", "figure"}:
            emit_region_for_specialist(r)
        else:
            emit_issue("layout_region_without_text", r)   # -> escalate OCR vùng này
    return native_blocks
```

Nhánh `unmatched` là chỗ bắt được lỗi thầm lặng: layout model thấy một khối text mà
native extraction không trả ra chữ nào → gần như chắc chắn là ảnh chứa chữ nhúng giữa
trang text. Không có bước này thì nội dung đó **biến mất không dấu vết** (vi phạm P6).

### Tier 3 — Specialist recognizers

| Loại | Model | Input | Output |
|---|---|---|---|
| Table structure | `SLANet++` / `StructEqTable` / `unitable` | crop ảnh region | HTML/OTSL với rowspan/colspan |
| Formula | `UniMERNet` / `pix2tex` / `texify` | crop ảnh region | LaTeX string |
| Chart (v2) | `PP-Chart2Table` | crop | bảng số liệu |

Chạy **theo region**, batch được (nhiều crop cùng lúc). Đây là nơi hiệu quả nhất
để dùng GPU: chi phí thấp, độ chính xác cao hơn hẳn VLM full-page cho đúng nhiệm vụ đó.

### Tier 4 — OCR

`PP-OCRv5` (detection `DB++` + recognition `SVTRv2`). Chỉ chạy khi native text không dùng được.
Render trang ở **200 DPI** (đủ cho font 8pt; 300 DPI chỉ cần khi có font < 7pt hoặc scan chất lượng thấp).

Tiền xử lý bắt buộc cho scan: deskew (Hough/projection), despeckle, và **không** binarize
nếu dùng model neural (PP-OCRv5 nhận grayscale/color tốt hơn ảnh nhị phân).

### Tier 5 — Document VLM

Full-page → structured output (Markdown/HTML với bbox). Chỉ ở 3 tình huống:

1. Tier 1–4 fail quality gate cho một trang (layout không phân giải được, OCR sai nhiều).
2. Trang có layout phi-Manhattan (magazine, poster, form) mà XY-cut bó tay.
3. Người dùng bật `force_vlm` cho tài liệu đặc biệt khó.

**VLM không bao giờ được phép trả về nội dung đã dịch** — xem [05](05-vlm.md#9-vì-sao-vlm-không-được-dịch-trực-tiếp).

---

## 3. Parser abstraction (ports)

```python
# app/domain/ports.py  (trích, bản đầy đủ trong repo)

class PageSource(Protocol):
    """Nguồn trang — trừu tượng hoá file PDF."""
    def page_count(self) -> int: ...
    def page_size(self, i: int) -> Size: ...
    def render(self, i: int, dpi: int) -> ImageRef: ...

class NativeExtractor(Protocol):
    def extract(self, src: PageSource, page: int) -> RawExtraction: ...

class LayoutAnalyzer(Protocol):
    def analyze(self, img: ImageRef, hints: LayoutHints) -> list[LayoutRegion]: ...

class RegionRecognizer(Protocol):
    """Table / formula / chart. VLM cũng implement interface này."""
    kinds: frozenset[ElementType]
    def recognize(self, batch: list[RegionCrop]) -> list[RegionResult]: ...

class OcrEngine(Protocol):
    def ocr(self, batch: list[ImageRef]) -> list[OcrPage]: ...

class QualityGate(Protocol):
    def evaluate(self, unit: GateUnit) -> GateVerdict: ...   # PASS | ESCALATE | FAIL
```

Điểm mấu chốt: **VLM implement `RegionRecognizer` và `LayoutAnalyzer`, không có interface riêng.**
Nhờ vậy việc bật/tắt VLM là thay implementation trong DI container, không phải sửa orchestrator.

```python
# Cấu hình = ánh xạ tier -> implementation
PARSER_REGISTRY = {
    "native":   PyMuPDFExtractor(),
    "layout":   [GeometricLayout(), DocLayoutYOLO()],        # thử theo thứ tự
    "table":    [RuledTableParser(), SLANetRecognizer()],
    "formula":  [FontLevelMathExtractor(), UniMERNetRecognizer()],
    "ocr":      [PaddleOcrEngine()],
    "vlm":      [PaddleOcrVLRecognizer()],
}
```

`FontLevelMathExtractor` đứng **trước** `UniMERNetRecognizer` là hiện thân của P5:
với PDF từ LaTeX, ta thường tái tạo được công thức từ chuỗi glyph + font metadata
mà không cần gọi model nào cả.

---

## 4. Fallback ladder — escalation theo region

### 4.1 Vì sao theo region chứ không theo document

Kịch bản thực tế: paper 12 trang, sạch, nhưng trang 7 có một bảng phức tạp.

| Chiến lược | Chi phí |
|---|---|
| Escalate cả document sang VLM | 12 trang × 6 s = **72 s** |
| Escalate cả trang 7 sang VLM | 1 trang × 6 s = **6 s** |
| Escalate **region bảng** sang table recognizer | 1 region × 0.2 s = **0.2 s** |

360× chênh lệch. Đây là quyết định kiến trúc quan trọng nhất về mặt chi phí.

### 4.2 State machine

```mermaid
stateDiagram-v2
    [*] --> Native
    Native --> GateN: extract xong
    GateN --> Done: PASS
    GateN --> Layout: ESCALATE (layout mơ hồ)
    GateN --> Ocr: FAIL (text không dùng được)

    Layout --> GateL
    GateL --> Specialist: PASS + có region rủi ro cao
    GateL --> Done: PASS + không có region rủi ro
    GateL --> Vlm: ESCALATE (reading order confidence thấp)

    Specialist --> GateS
    GateS --> Done: PASS
    GateS --> Vlm: FAIL (bảng/công thức không parse được)

    Ocr --> GateO
    GateO --> Layout: PASS
    GateO --> Vlm: FAIL (OCR confidence thấp)

    Vlm --> GateV
    GateV --> Done: PASS
    GateV --> Degraded: FAIL
    Degraded --> [*]: giữ nguyên nội dung gốc + gắn cờ trong report
    Done --> [*]
```

Trạng thái `Degraded` là hiện thân của P6: khi mọi tầng đều thất bại, hệ thống
**giữ nguyên nội dung gốc chưa dịch** cho region đó và ghi vào report,
chứ không bao giờ trả ra trang thiếu nội dung.

### 4.3 Quality gate cụ thể

```python
@dataclass(frozen=True)
class GateVerdict:
    decision: Literal["PASS", "ESCALATE", "FAIL"]
    score: float
    reasons: list[str]

def native_text_gate(page: RawExtraction, prof: DocumentProfile) -> GateVerdict:
    reasons = []
    if page.char_count < 40 and page.image_coverage > 0.5:
        return GateVerdict("FAIL", 0.0, ["scanned_page"])
    if page.tounicode_coverage < 0.80:
        reasons.append(f"tounicode_coverage={page.tounicode_coverage:.2f}")
    if page.lexical_sanity < 0.55:
        reasons.append(f"lexical_sanity={page.lexical_sanity:.2f}")
    if page.type3_ratio > 0.30:
        reasons.append("type3_fonts")
    if reasons:
        return GateVerdict("FAIL", 0.3, reasons)

    # text ok, nhưng layout có đáng tin không?
    if page.overlap_ratio > 0.08:
        reasons.append("blocks_overlap")
    if prof.is_multi_column and page.column_confidence < 0.6:
        reasons.append("column_ambiguous")
    if page.orphan_line_ratio > 0.25:      # dòng không gộp được vào đoạn nào
        reasons.append("orphan_lines")
    if reasons:
        return GateVerdict("ESCALATE", 0.6, reasons)

    return GateVerdict("PASS", 0.95, [])
```

Các ngưỡng trên là **giá trị khởi điểm cần calibrate trên golden corpus**, không phải hằng số thiêng.
Cách calibrate: gắn nhãn thủ công 50 trang là "native đủ tốt" / "cần escalate",
rồi chọn ngưỡng tối đa hoá F1 với ràng buộc `recall(cần escalate) >= 0.95` —
bỏ sót một trang hỏng đắt hơn nhiều so với escalate thừa một trang tốt.

### 4.4 Ngân sách escalation

Phải có trần cứng, nếu không một PDF độc hại sẽ đẩy mọi trang lên Tier 5:

```python
class EscalationBudget(BaseModel):
    max_vlm_pages: int = 10                # tuyệt đối
    max_vlm_page_ratio: float = 0.30       # tối đa 30% số trang
    max_specialist_regions: int = 200
    max_gpu_seconds: float = 300.0
    on_exhausted: Literal["degrade", "fail_job"] = "degrade"
```

Khi hết ngân sách → các trang còn lại đi đường `Degraded`, job vẫn hoàn thành,
`QualityScore` phản ánh đúng, report liệt kê trang nào bị ảnh hưởng.

---

## 5. Ba đường đi mẫu (đúng như problem.md §4 yêu cầu)

**Text PDF:**
```
PDF -> PyMuPDF rawdict -> spans(text,bbox,font,size,color)
    -> geometric layout -> reading order -> IR          [0 GPU call]
```

**Scanned PDF:**
```
PDF -> render 200dpi -> deskew -> PP-OCRv5 (det+rec)
    -> DocLayout-YOLO -> reading order -> IR            [2 GPU stage, batch theo trang]
```

**Complex academic PDF:**
```
PDF -> PyMuPDF rawdict ─┐
                        ├─> reconcile -> region routing ─┬─> booktabs table parser
     render 150dpi ──> DocLayout-YOLO                    ├─> font-level math extractor
                                                          └─> (chỉ khi fail) UniMERNet / VLM
    -> span-aware XY-cut -> academic hierarchy -> IR
```

Chú ý: ở đường academic, **render ảnh chỉ ở 150 DPI** vì layout model không cần độ phân giải cao;
crop cho specialist recognizer mới render lại vùng đó ở 300 DPI. Tiết kiệm ~4× thời gian rasterize.
