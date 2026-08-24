# 09 — Performance: Estimate & Benchmark Strategy

> Mọi con số dưới đây là **ước lượng kỹ thuật để lập kế hoạch**, không phải kết quả đo.
> Phần §4 là harness đo thật, phải chạy trước khi cam kết bất cứ điều gì.

---

## 1. Ngân sách thời gian — paper academic 10 trang, EN→VI, RTX 3060 12GB

### Đường "happy path" (native đủ tốt, không escalate)

| Giai đoạn | Thiết bị | Ước lượng | Ghi chú |
|---|---|---|---|
| Upload + virus/sanity scan | CPU | 0.3 s | |
| Inspect + classify | CPU | 0.2 s | sampling, không quét hết trang |
| Native extraction (10 trang) | CPU | 0.15 s | `rawdict` ~8–15 ms/trang |
| Render ảnh 150 DPI (10 trang) | CPU | 0.6 s | ~50–80 ms/trang |
| Layout detection (batch 10) | GPU | 0.35 s | DocLayout-YOLO ~25 ms/trang |
| Formula recognition (~20 công thức) | GPU | 2.5 s | UniMERNet, batch 8 |
| Table structure (~3 bảng) | GPU | 0.4 s | |
| Reading order + IR build | CPU | 0.15 s | thuần Python |
| Segmentation + protect | CPU | 0.05 s | |
| **Translation (~35k ký tự)** | **API** | **35–70 s** | concurrency 6, ~13k token out |
| Restore + rebuild IR | CPU | 0.05 s | |
| Layout calculation | CPU | 0.4 s | column-flow, ~40 ms/trang |
| Render PDF | CPU | 1.2 s | |
| Deterministic validation | CPU | 0.8 s | gồm round-trip re-extract |
| Visual diff (SSIM, 10 trang) | CPU | 0.6 s | |
| VLM validation (2 trang bị cờ) | GPU | 6 s | chỉ trang có cờ |
| **TỔNG** | | **≈ 50–85 s** | |

**Nhận xét quan trọng: translation chiếm 70–85% thời gian tường.** Toàn bộ công sức
tối ưu GPU chỉ ảnh hưởng ~15% ngân sách. Đây là lý do:
- Ưu tiên tối ưu **concurrency của translation** và **translation memory** trước.
- Chi phí escalate VLM (nếu chỉ vài trang) là **nhiễu** so với tổng — nên chính sách
  escalate có thể rộng rãi hơn cảm giác trực quan, miễn có trần cứng.

### Đường xấu nhất (scanned, VLM toàn bộ)

| Giai đoạn | Ước lượng |
|---|---|
| Render 300 DPI (10 trang) | 2.5 s |
| Deskew + tiền xử lý | 1.0 s |
| OCR (PP-OCRv5) | 3.0 s |
| VLM full-page (10 trang, batch 2) | **40–100 s** |
| Còn lại như trên | ~40–75 s |
| **TỔNG** | **≈ 90–180 s** |

Chênh lệch happy-path / worst-case là **~2×**, không phải 20×, vì translation
là hằng số áp đảo. Điều này làm SLA dễ thiết kế hơn nhiều so với dự đoán ban đầu.

---

## 2. Throughput & concurrency

### 2.1 Pages/sec theo giai đoạn (ước lượng)

| Giai đoạn | pages/s | Nút cổ chai |
|---|---|---|
| Native extraction | 60–120 | CPU đơn luồng |
| Rasterize 150 DPI | 12–20 | CPU, song song hoá tốt |
| Rasterize 300 DPI | 4–7 | CPU |
| Layout detection (batch 8) | 25–40 | GPU |
| OCR | 3–8 | GPU |
| VLM full-page (batch 2–4) | **0.1–0.3** | GPU, **chậm hơn 100×** |
| Render PDF | 8–15 | CPU |
| Validation deterministic | 15–25 | CPU |

Cột cuối cho thấy toàn bộ luận điểm của kiến trúc fallback: VLM chậm hơn
mọi thứ khác **hai bậc độ lớn**.

### 2.2 Mô hình concurrency

```
                    ┌────────────────────────────────────┐
Job queue  ────────►│  CPU worker pool (N = n_cores - 2) │
                    │  parse, render, validate            │
                    └───────────────┬────────────────────┘
                                    │ HTTP
                    ┌───────────────▼────────────────────┐
                    │  Model server (1 process, 1 GPU)   │
                    │  semaphore: 2 request nặng đồng thời│
                    └────────────────────────────────────┘
                                    │
                    ┌───────────────▼────────────────────┐
                    │  Translation API (async, sem=6)     │
                    └────────────────────────────────────┘
```

| Tài nguyên | Concurrency | Vì sao |
|---|---|---|
| CPU worker | `n_cores − 2` | chừa chỗ cho model server và OS |
| GPU (nặng: VLM/OCR) | **1–2** | OOM trên 3060 làm chết cả process |
| GPU (nhẹ: layout/formula) | 4–8 | batch nhỏ, VRAM thấp |
| Translation API | 4–8 | giới hạn bởi rate limit của nhà cung cấp |
| Job đồng thời | 2–3 | mỗi job giữ ~1–2 GB RAM cho IR + ảnh |

**Semaphore GPU là bắt buộc, không phải tối ưu hoá.** Không có nó, hai job cùng
escalate VLM sẽ làm OOM và hỏng cả model server.

### 2.3 VRAM theo thời gian

```
12 GB ┤
      │  ████ CUDA ctx + specialist stack (2.3 GB, thường trú)
 8 GB ┤  ████
      │  ████░░░░ VLM lazy-load (3.5 GB) ── chỉ khi escalate
 4 GB ┤  ████░░░░
      │  ████░░░░  ← còn ~4.7 GB trống: KHÔNG đủ cho LLM dịch chất lượng cao
 0 GB └──────────────────────────────────────────────────────► t
```

VLM có TTL unload (ví dụ 300 s không dùng → giải phóng), nên tài liệu sạch
không bao giờ trả tiền VRAM cho VLM.

---

## 3. Ngân sách bộ nhớ (RAM)

| Thành phần | Trên mỗi job |
|---|---|
| PDF gốc (mmap) | ~size file |
| Ảnh render 150 DPI, 1 trang A4 | ~4 MB (1275×1650×2 bytes hiệu dụng) |
| Ảnh 300 DPI | ~16 MB |
| DocumentIR trong bộ nhớ (30 trang) | 15–60 MB |
| Buffer render | ~50 MB |

**Quy tắc: không bao giờ giữ tất cả ảnh trang trong RAM.** Xử lý theo cửa sổ trượt
(2–4 trang), ghi ảnh ra đĩa/tmpfs khi cần dùng lại. Một PDF 500 trang ở 300 DPI
là 8 GB ảnh — đây là vector DoS hiển nhiên nếu không giới hạn (xem [10](10-production.md#security)).

---

## 4. Benchmark harness

Thiết kế của harness quan trọng hơn con số, vì con số sẽ đổi theo phần cứng và model.

```python
# app/benchmarks/harness.py
@dataclass
class StageTiming:
    stage: str
    page: int | None
    wall_ms: float
    cpu_ms: float
    gpu_ms: float
    vram_peak_mb: float
    rss_peak_mb: float
    tier: ParserTier | None

class Benchmark:
    def __init__(self, corpus: Path, out: Path): ...
    def run(self, config: PipelineConfig) -> BenchmarkReport: ...
```

### 4.1 Corpus chuẩn (giống corpus của classifier, có nhãn thời gian)

| Nhóm | Số file | Trang TB | Mục đích |
|---|---|---|---|
| arXiv 2 cột | 15 | 9 | đường chính |
| arXiv 1 cột | 10 | 14 | |
| Báo cáo Word→PDF | 10 | 20 | nhiều bảng |
| Scanned 300 DPI | 5 | 12 | đường OCR |
| Tài liệu dài | 3 | 120 | kiểm tra scaling & bộ nhớ |
| PDF độc hại/dị dạng | 8 | — | không được crash |

### 4.2 Metric bắt buộc ghi lại

| Nhóm | Metric |
|---|---|
| Thời gian | p50 / p95 / max theo giai đoạn, theo trang |
| Thông lượng | pages/s, docs/hour, chars/s dịch |
| Tài nguyên | VRAM peak, RSS peak, GPU util %, CPU util % |
| Chi phí | `gpu_seconds`, `translation_tokens_in/out`, số lần escalate |
| Chất lượng | QualityScore trung bình, tỉ lệ trang bị cờ |
| Escalation | `%` trang dùng tier 2/3/4/5 |

`escalation_rate` theo tier là metric **quan trọng nhất về mặt vận hành**:
nó cho biết ngân sách GPU đang bị tiêu ở đâu và chính sách gate có đúng không.
Nếu `vlm_rate > 15%` thì hoặc gate quá nhạy, hoặc corpus khó hơn dự kiến —
cả hai đều cần hành động.

### 4.3 Quy tắc benchmark

- **Warm-up** 3 lần trước khi đo (CUDA context, JIT, page cache).
- Đo **wall clock** là chính; `torch.cuda.synchronize()` trước khi lấy mốc thời gian GPU.
- Ghi lại **git sha + model version + driver version** trong mỗi report — không có
  thì so sánh giữa các lần chạy vô nghĩa.
- Chạy trong CI hàng đêm trên tập nhỏ (5 file), báo động khi p95 tăng > 20%.
- **Không tối ưu trước khi đo.** Bảng §1 dự đoán translation chiếm 70–85% —
  nếu đo thật xác nhận điều đó thì mọi tối ưu GPU đều là công sức đặt sai chỗ.

---

## 5. Tối ưu theo thứ tự lợi ích

| # | Tối ưu | Lợi ích ước tính | Công sức |
|---|---|---|---|
| 1 | **Translation memory + cache** | −20 … −60% thời gian tổng với tài liệu lặp | thấp |
| 2 | **Concurrency của translation** | −40% (từ 6 lên 10 luồng nếu rate limit cho phép) | thấp |
| 3 | **Batch theo loại nhiệm vụ, không theo trang** | −30% thời gian GPU | trung bình |
| 4 | Rasterize song song nhiều tiến trình | −50% thời gian rasterize | thấp |
| 5 | Escalation budget siết chặt | chặn worst case | thấp |
| 6 | Quantize VLM (AWQ int4) | −40% VRAM, tốc độ đổi ít | trung bình |
| 7 | Prompt ngắn hơn / output ngắn hơn | −10–20% token | thấp |
| 8 | Viết lại layout engine bằng Rust/C | −5% tổng | **cao, không đáng** |

Mục 8 có ở đây để nói rõ điều ngược lại: đó chính xác là loại tối ưu **không nên làm** —
layout engine chỉ chiếm ~1% ngân sách thời gian.
