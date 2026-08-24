# 11 — MVP Implementation Plan

## 1. Phạm vi

### Trong phạm vi

| Hạng mục | Mức độ |
|---|---|
| Text-based PDF | đầy đủ |
| Academic PDF (arXiv-style) | **trọng tâm** |
| EN → VI | duy nhất |
| Paragraph, heading | đầy đủ |
| Layout 1 cột và 2 cột | đầy đủ |
| Bảng cơ bản (lưới đều, booktabs) | đầy đủ |
| Figure + caption | giữ nguyên hình, dịch caption |
| Equation | **giữ nguyên bằng crop ảnh gốc**; LaTeX là bonus |
| Citation, cross-reference | bảo vệ + bản địa hoá nhãn |
| Header/footer/số trang | nhận diện, không dịch |
| References | nhận diện, **không dịch** |

### Ngoài phạm vi (ghi rõ để không bị trôi)

handwriting · sách scan · form phức tạp · thay chữ trong hình (image inpainting) ·
ngôn ngữ khác EN/VI · bảng lồng nhau · PDF nhiều hơn 200 trang · chart→data ·
render lại LaTeX · chỉnh sửa tương tác

### VLM ở MVP

**Chỉ chạy khi native parser không đạt quality threshold.** Mặc định `vlm.mode = "fallback"`,
và có thể tắt hoàn toàn (`vlm.mode = "off"`) — MVP phải chạy được và cho kết quả
chấp nhận được **mà không cần GPU nào cả** cho tài liệu arXiv sạch.

Đây là tiêu chí kiểm chứng kiến trúc: nếu tắt VLM mà pipeline gãy, nghĩa là
VLM đã lén trở thành thành phần bắt buộc — vi phạm P4/P5.

---

## 2. Sáu giai đoạn

```mermaid
gantt
    dateFormat X
    axisFormat %s
    title Lộ trình MVP (đơn vị: tuần)
    section Nền tảng
    P0 Skeleton + IR + CI        :p0, 0, 1
    P1 Understanding (native)    :p1, after p0, 2
    section Lõi
    P2 Reading order + Academic  :p2, after p1, 2
    P3 Translation + Protect     :p3, after p2, 2
    section Đầu ra
    P4 Rendering                 :p4, after p3, 3
    P5 Validation + Score        :p5, after p4, 1
    P6 Production hardening      :p6, after p5, 1
```

### P0 — Skeleton (tuần 1)

- Cấu trúc project, `pyproject.toml`, ruff + mypy + import-linter.
- **Document IR đầy đủ** (`app/domain/ir/`) + test round-trip. ✅ *đã có trong repo này*
- Ports (`app/domain/ports.py`). ✅ *đã có*
- Golden corpus 20 file + script tải.
- **Chốt license PyMuPDF** — quyết định này chặn P4, phải làm ngay tuần 1.

**Acceptance:** `DocumentIR` round-trip lossless; CI xanh; import-linter chặn được
một PR cố tình import `fitz` vào `domain`.

### P1 — Understanding, đường native (tuần 2–3)

- Inspector + feature extraction + classifier + LaTeX detection.
- PyMuPDF native extraction ở mức char.
- Chuẩn hoá toạ độ (rotation, CropBox) — **làm đúng một lần, tại đây**.
- Quality gate: ToUnicode coverage, lexical sanity, Type3.
- Sanitize đầu vào (pikepdf) + resource limit.

**Acceptance:**
- Classifier đạt ≥ 90% accuracy trên golden corpus.
- LaTeX detection: precision ≥ 0.95, recall ≥ 0.90.
- Không PDF nào trong nhóm "độc hại/dị dạng" làm crash worker.
- Parse 30 trang < 1 s.

### P2 — Reading order + academic hierarchy (tuần 4–5)

- Span-aware XY-cut. ✅ *đã có trong repo này*
- Marginalia detection, gộp dòng thành đoạn, nối đoạn qua cột.
- Caption anchoring, heading level, logical tree.
- Table detection (ruled + booktabs), equation detection theo font.

**Acceptance:**
- Reading order: `adjacency ≥ 0.97`, `kendall_tau ≥ 0.95` trên corpus arXiv 2 cột.
- Heading hierarchy đúng ≥ 95% (so với nhãn thủ công).
- Caption gán đúng ≥ 95%.

### P3 — Translation (tuần 6–7)

- Placeholder registry. ✅ *đã có trong repo này*
- Segmentation + context injection + batching + retry per-unit.
- Adapter cho một translation API.
- Translation memory (Postgres) + glossary.
- Kiểm tra sau dịch (placeholder, length ratio, language).

**Acceptance:**
- `placeholder_integrity = 1.0` trên toàn corpus (sau repair).
- 0 trường hợp mất element (`assert_same_skeleton` không bao giờ raise trong CI).
- Dịch paper 10 trang < 90 s.

### P4 — Rendering (tuần 8–10) ← **giai đoạn dài nhất**

- Layout engine column-flow. ✅ *đã có trong repo này*
- Font substitution + glyph coverage check. ✅ *đã có*
- Strategy B: redaction + vẽ lại trên nền trang.
- Strategy B+: đẩy dồn trong cột, tràn sang cột/trang phụ.
- Bảng: tính lại bề rộng cột, xử lý tràn.
- Equation: chèn lại crop ảnh gốc.

**Acceptance:**
- 0 trường hợp mất nội dung (completeness = 1.0).
- 0 tofu trong output.
- ≥ 90% trang không cần đẩy sang trang phụ với corpus arXiv.
- Font scale trung bình ≥ 0.95.

### P5 — Validation & score (tuần 11)

- Pre-render checks trên `LayoutPlan`.
- Round-trip re-extraction.
- Visual diff SSIM trên vùng non-text.
- QualityScore + report cho người dùng.
- (Tuỳ chọn) VLM judge cho trang bị gắn cờ.

**Acceptance:** report phản ánh đúng lỗi đã biết trên 10 file được gắn lỗi cố ý.

### P6 — Production hardening (tuần 12)

- Sandbox container, resource limit, seccomp.
- Job state machine + checkpoint + resume.
- API + SSE + object storage + Postgres.
- Metric, log có cấu trúc, trace.
- Benchmark harness chạy trong CI.

---

## 3. Thứ tự ưu tiên khi phải cắt

Nếu thời gian eo hẹp, cắt theo thứ tự này (từ cắt trước đến không được cắt):

| Cắt | Hệ quả |
|---|---|
| 1. VLM hoàn toàn | tài liệu khó sẽ có điểm thấp — chấp nhận được ở MVP |
| 2. Visual validation (VLM judge) | dựa hoàn toàn vào deterministic — vẫn bắt được đa số lỗi |
| 3. Table structure recognition | bảng phức tạp bị giữ nguyên ảnh — xấu nhưng đúng |
| 4. Formula → LaTeX | dùng crop ảnh — **thực ra là lựa chọn an toàn hơn** |
| 5. Strategy C reflow | tài liệu nở nhiều sẽ có nhiều trang phụ |
| 6. Translation memory | chậm hơn và tốn tiền hơn |
| — | **KHÔNG được cắt:** IR, reading order, placeholder registry, completeness check |

Bốn thứ cuối là xương sống. Cắt bất cứ cái nào trong đó thì sản phẩm không còn
là "hệ thống dịch tài liệu" mà là "OCR rồi dịch" — đúng thứ `problem.md` yêu cầu tránh.

---

## 4. Golden corpus & CI

```
tests/
├── unit/                    # nhanh, không I/O — chạy mỗi commit
├── golden/
│   ├── corpus/              # 20-30 PDF, có thể tải bằng script (không commit binary)
│   ├── expected/            # IR đã gắn nhãn thủ công cho 8 file
│   └── test_pipeline.py     # end-to-end, chạy nightly
└── fixtures/                # PDF nhỏ tự sinh cho unit test
```

Chiến lược quan trọng: **tự sinh PDF fixture** cho unit test thay vì phụ thuộc
file thật. Một fixture 2 cột sinh bằng ReportLab trong 20 dòng code cho phép
test reading order chính xác và tất định, không cần tải gì.

Golden test khẳng định **tính chất**, không phải byte:

```python
def test_two_column_paper_ordering(golden_pdf):
    ir = pipeline.understand(golden_pdf)
    metrics = evaluate_order([e.id for e in ir.in_reading_order()], golden.order)
    assert metrics["adjacency"] >= 0.97          # tính chất, không phải bằng nhau
    assert ir.profile.primary is PrimaryClass.ACADEMIC_PDF
    assert ir.profile.latex_origin > 0.8
```

So sánh byte-đối-byte với PDF output là **phản mẫu**: nó fail mỗi khi đổi phiên bản
thư viện và không nói gì về chất lượng.

---

## 5. Rủi ro & giảm thiểu

| Rủi ro | Xác suất | Ảnh hưởng | Giảm thiểu |
|---|---|---|---|
| **License PyMuPDF chặn thương mại** | trung bình | **cao** — phải viết lại renderer | chốt ở tuần 1; giữ `PdfRenderer` là port để thay được |
| Rendering khó hơn dự kiến | **cao** | cao | dành 3 tuần; có đường lui là Strategy C_REFLOW đơn giản (1 cột) |
| Reading order sai với layout lạ | trung bình | trung bình | escalation sang layout model; đo bằng `adjacency` từ sớm |
| Chất lượng dịch thuật ngữ chuyên ngành | trung bình | trung bình | glossary + TM; cho người dùng sửa và học lại |
| Chi phí API dịch vượt dự toán | trung bình | trung bình | TM, cache, đếm token, trần theo tenant |
| Font tiếng Việt thiếu glyph | thấp | cao | check coverage trước khi vẽ; Noto là fallback cuối luôn đủ |
| Vượt VRAM 12GB | trung bình | trung bình | lazy load + TTL unload + semaphore; đo VRAM peak trong CI |

Hai rủi ro cần hành động **ngay tuần đầu**: license PyMuPDF và độ khó thật của rendering.
Cả hai đều không thể phát hiện muộn mà vẫn kịp xoay.
