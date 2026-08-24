# 08 — Validation & Quality Score

Nguyên tắc: **deterministic trước, VLM sau, và VLM chỉ chạm vào những gì deterministic đã gắn cờ.**
VLM validation đắt gấp ~100× và không đáng tin bằng một phép so sánh tập hợp id.

---

## 1. Ba tầng validation

```mermaid
flowchart TD
    A["Translated IR + LayoutPlan"] --> B["TẦNG 1 — Pre-render checks<br/>chạy TRÊN PLAN, trước khi vẽ<br/>~5 ms/trang"]
    B -->|fail| B2["sửa plan & lặp lại"]
    B2 --> B
    B -->|pass| C["Render PDF"]
    C --> D["TẦNG 2 — Post-render deterministic<br/>re-extract + đối chiếu<br/>~50 ms/trang"]
    D --> E{"trang nào bị gắn cờ?"}
    E -->|không| G["QualityScore"]
    E -->|có| F["TẦNG 3 — Visual/VLM<br/>CHỈ trang bị gắn cờ + 5% mẫu ngẫu nhiên<br/>~2-5 s/trang"]
    F --> G
    G --> H{"score >= ngưỡng?"}
    H -->|có| I["giao kết quả"]
    H -->|không| J["retry ở tier cao hơn<br/>hoặc đánh dấu cần người xem"]
```

Điểm mấu chốt của Tầng 1: **kiểm tra chồng lấn và tràn được thực hiện trên `LayoutPlan`,
trước khi render**. Lỗi bị bắt khi sửa còn rẻ, và không tốn công vẽ ra một trang hỏng.

---

## 2. Tầng 1 — Pre-render (trên LayoutPlan)

| Check | Cách kiểm | Hành động khi fail |
|---|---|---|
| **Completeness** | `set(plan.item_ids) == set(ir.elements)` | fail job — có element không được đặt |
| **Không chồng lấn** | mọi cặp `PlacedItem` trong cùng trang có `iou == 0` (trừ cặp được phép: caption trên nền hình) | nới lỏng thêm hoặc đẩy tràn |
| **Trong lề** | mọi bbox nằm trong `page.margins` (dung sai 2pt) | co lại hoặc đẩy tràn |
| **Không đè hình** | text bbox không giao với figure/table bbox | đẩy |
| **Glyph coverage** | mọi run có font vẽ được mọi ký tự | đổi font (xem [07](07-rendering.md#5-font)) |
| **Cỡ chữ tối thiểu** | `font_size >= 7.5pt` | đẩy tràn thay vì co thêm |
| **Thứ tự đọc bảo toàn** | `reading_order` của item đã đặt là dãy tăng | lỗi logic trong flow engine |

Ba check đầu là những cái bắt được ~90% lỗi rendering thực tế.

---

## 3. Tầng 2 — Post-render deterministic

### 3.1 Round-trip re-extraction (check mạnh nhất)

```python
def roundtrip_check(translated_ir: DocumentIR, output_pdf: Path) -> list[Issue]:
    """Parse lại PDF vừa sinh bằng CHÍNH native extractor, so với IR đã dịch.

    Đây là check giá trị nhất của cả hệ thống: nó kiểm chứng end-to-end rằng
    những gì ta ĐỊNH vẽ đúng là những gì đã VẼ, dùng một đường đi độc lập.
    """
    reparsed = native_parse(output_pdf)
    issues = []

    for eid, el in translated_ir.elements.items():
        if el.type in NON_TEXT_TYPES:
            continue
        expected = normalize_ws(el.text)
        found = find_text_near(reparsed, el.page, el.bbox, expected)
        if found is None:
            issues.append(Issue(ELEMENT_MISSING_IN_OUTPUT, severity=ERROR, element_id=eid))
        elif similarity(expected, found) < 0.98:
            issues.append(Issue(ROUNDTRIP_MISMATCH, element_id=eid,
                                detail={"similarity": similarity(expected, found)}))
    return issues
```

Round-trip bắt được những lỗi không lớp nào khác bắt được:
- text bị clip (vẽ ra nhưng nằm ngoài vùng hiển thị)
- font nhúng sai làm ký tự bị map nhầm
- redaction xoá nhầm cả text mới vẽ
- lỗi encoding làm `ữ` thành `u`

### 3.2 Các check còn lại

| Check | Ngưỡng | Ý nghĩa |
|---|---|---|
| Số trang | `out_pages >= src_pages` | trang phụ được phép, mất trang thì không |
| Số ảnh | `out_images == src_images` | figure bị rơi |
| Ký tự trên trang | `chars_out / chars_expected >= 0.99` | mất nội dung |
| Tofu | không có `.notdef` / U+FFFD trong text extract | glyph hỏng |
| Placeholder rò rỉ | không có `⟦` trong output | lỗi restore |
| Số & citation | mọi số/citation của IR có mặt trong output | |
| Kích thước file | `< 20× file gốc` | lỗi nhúng ảnh/font |

### 3.3 Semantic completeness (rẻ, không cần GPU)

```python
def semantic_check(src: DocumentIR, tgt: DocumentIR) -> list[Issue]:
    """Nhúng đa ngữ để phát hiện bỏ sót/bịa nội dung ở mức đoạn."""
    pairs = [(s.text, t.text) for s, t in aligned_pairs(src, tgt)]
    sims = embed_similarity(pairs, model="LaBSE")   # ~1.8GB, CPU cũng chạy được
    return [Issue(TRANSLATION_FAILED, element_id=eid, detail={"sim": s})
            for (eid, s) in sims if s < 0.65]
```

Ngưỡng 0.65 với LaBSE là điểm cân bằng thực dụng: dưới mức đó gần như luôn là
dịch sai/bỏ đoạn; trên mức đó dao động chủ yếu do phong cách. Chạy trên **mẫu**
(mọi đoạn nếu tài liệu < 50 trang, ngược lại 20% + mọi đoạn đã có cờ).

---

## 4. Tầng 3 — Visual validation

```mermaid
flowchart LR
    O["original.pdf trang N"] --> OR["render 150 DPI"]
    T["translated.pdf trang N"] --> TR["render 150 DPI"]
    OR --> D["Deterministic image diff"]
    TR --> D
    D --> M["Mask vùng text<br/>(từ IR bbox)"]
    M --> S["SSIM trên vùng NGOÀI text<br/>= hình/vector phải giống hệt"]
    S --> Q{"SSIM >= 0.95?"}
    Q -->|không| V["VLM judge"]
    OR --> V
    TR --> V
    V --> R["Findings JSON có cấu trúc"]
```

### 4.1 Deterministic image diff (làm trước, gần như miễn phí)

Ý tưởng quan trọng: **vùng ngoài text phải giống hệt bản gốc** trong Strategy B.
Ta biết chính xác vùng nào là text (từ IR), nên có thể mask chúng ra và so sánh phần còn lại.

```python
def graphic_fidelity(orig_img, trans_img, text_boxes) -> float:
    mask = make_mask(text_boxes, dilate=3)
    return ssim(apply_mask(orig_img, mask), apply_mask(trans_img, mask))
```

`SSIM < 0.95` trên vùng non-text nghĩa là redaction đã xoá nhầm thứ gì đó —
lỗi phổ biến và nghiêm trọng của Strategy B, bắt được bằng ~20ms tính toán CPU.

Ngoài ra, các phép đo rẻ khác:
- **Ink coverage per band**: tỉ lệ pixel có mực theo từng dải ngang. Chênh lệch lớn ở một dải → khả năng tràn/chồng.
- **Connected-component near margin**: component chạm sát mép trang → text bị cắt.
- **Row/column profile của bảng**: số đường kẻ phải khớp bản gốc.

### 4.2 VLM judge — chỉ khi cần

Trigger: trang có cờ ERROR từ tầng 1/2, hoặc `SSIM < 0.95`, hoặc 5% mẫu ngẫu nhiên
(để đo tỉ lệ lỗi mà deterministic không bắt được — không có mẫu ngẫu nhiên thì
không bao giờ biết mình đang bỏ sót gì).

```python
VALIDATION_SCHEMA = {
  "type": "object",
  "required": ["findings", "overall"],
  "properties": {
    "findings": {"type": "array", "items": {
      "type": "object",
      "required": ["kind", "severity", "bbox", "note"],
      "properties": {
        "kind": {"enum": ["text_overflow", "collision", "missing_content",
                          "broken_table", "missing_figure", "wrong_layout",
                          "broken_equation", "font_issue"]},
        "severity": {"enum": ["info", "warning", "error"]},
        "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
        "note": {"type": "string", "maxLength": 200}
      }}},
    "overall": {"enum": ["good", "acceptable", "broken"]}
  }
}
```

Prompt gửi **hai ảnh** (gốc + đã dịch) cùng lúc, kèm chỉ dẫn:

```
So sánh hai ảnh trang tài liệu. Ảnh A là bản gốc, ảnh B là bản đã dịch.
Bố cục phải TƯƠNG ỨNG nhau. Ngôn ngữ KHÁC nhau là bình thường, không phải lỗi.
Chỉ báo cáo lỗi TRÌNH BÀY, không đánh giá chất lượng dịch.
Trả về JSON đúng schema.
```

Câu "ngôn ngữ khác nhau là bình thường" phải có, nếu không VLM sẽ báo
"text mismatch" cho mọi trang.

### 4.3 Vì sao không tin VLM một mình

| | Deterministic | VLM |
|---|---|---|
| Phát hiện mất element | **chính xác 100%** (so tập id) | có thể bỏ sót |
| Phát hiện chồng lấn | chính xác (toán học) | tương đối |
| Phát hiện tràn khỏi bbox | chính xác | tốt |
| "Trang này trông có sai không" | **không làm được** | **tốt** |
| Bảng vỡ về mặt thị giác | khó | tốt |
| Chi phí | ~50 ms | ~2–5 s |
| Ổn định giữa các lần chạy | tuyệt đối | không |

Hai bên bổ sung nhau: deterministic bắt lỗi *có định nghĩa*, VLM bắt lỗi *trông sai*.
Dùng VLM cho việc deterministic đã làm được là lãng phí và kém tin cậy hơn.

---

## 5. Document Quality Score

### 5.1 Năm thành phần

```python
class QualityScore(BaseModel):
    structural: float      # hiểu tài liệu tốt đến đâu
    translation: float     # dịch tốt đến đâu
    layout: float          # bố cục có đúng không
    completeness: float    # có mất gì không
    rendering: float       # vẽ ra có sạch không
    overall: float
    per_page: dict[int, float]
    worst_pages: list[int]
    blocking_issues: list[Issue]
```

### 5.2 Công thức từng thành phần

**structural_score** — chất lượng understanding:

```python
structural = weighted_mean([
    (mean(e.confidence for e in elements),                    0.30),
    (mean(p.reading_order_confidence for p in pages),         0.25),
    (1 - unknown_element_ratio,                               0.20),
    (1 - escalation_level,   # native=0, layout=.1, vlm=.3    0.15),
    (1 - issue_rate(severity >= WARNING),                     0.10),
])
```

**translation_score**:

```python
translation = weighted_mean([
    (placeholder_integrity,                 0.30),   # phải là 1.0
    (1 - untranslated_ratio,                0.20),
    (length_ratio_health,                   0.15),   # phạt ngoài [0.7, 2.0]
    (glossary_adherence,                    0.15),
    (semantic_similarity_score,             0.15),   # LaBSE, mẫu
    (1 - retry_rate,                        0.05),
])
```

Nếu có QE model (COMET-Kiwi wmt22, reference-free, ~2.3GB) thì thay
`semantic_similarity_score` bằng điểm QE — chính xác hơn nhiều, chi phí ~0.5s/100 đoạn trên GPU.

**layout_score**:

```python
layout = weighted_mean([
    (1 - overlap_area_ratio,                0.30),
    (1 - overflow_ratio,                    0.25),
    (position_iou_vs_original,              0.20),   # khối có ở gần chỗ cũ không
    (1 - column_violation_ratio,            0.15),
    (graphic_fidelity_ssim,                 0.10),
])
```

**completeness_score** — thành phần nghiêm khắc nhất:

```python
completeness = min(
    element_retention,          # |out| / |in|  — phải = 1.0
    char_retention,             # ký tự dịch được giữ
    figure_retention,
    table_retention,
    equation_retention,
)
```

Dùng `min` chứ không phải trung bình: mất 100% figure không được bù bởi
việc giữ 100% text. **Mất mát là mất mát.**

**rendering_score**:

```python
rendering = weighted_mean([
    (1 - glyph_fallback_rate,               0.30),
    (mean_font_scale_applied,               0.25),   # càng gần 1.0 càng tốt
    (1 - extra_page_ratio,                  0.20),
    (1 - clipped_text_ratio,                0.15),
    (1 - tofu_rate,                         0.10),
])
```

### 5.3 Tổng hợp — dùng trung bình nhân, không phải trung bình cộng

```python
def overall(s: QualityScore) -> float:
    parts = [s.structural, s.translation, s.layout, s.completeness, s.rendering]
    weights = [0.20, 0.25, 0.20, 0.25, 0.10]
    # trung bình nhân có trọng số: một thành phần gần 0 kéo tổng xuống 0
    return math.exp(sum(w * math.log(max(p, 1e-6)) for p, w in zip(parts, weights)))
```

Vì sao **trung bình nhân**: một tài liệu dịch hoàn hảo nhưng mất 3 trang không phải
"điểm 0.8". Nó **hỏng**. Trung bình cộng che giấu thất bại thảm hoạ ở một chiều;
trung bình nhân thì không.

Ngoài ra, một số lỗi là **blocking** bất kể điểm số:

```python
BLOCKING = {
    IssueCode.ELEMENT_MISSING_IN_OUTPUT,
    IssueCode.PLACEHOLDER_LOST,          # nếu không repair được
    IssueCode.FONT_GLYPH_MISSING,
}
```

### 5.4 Ngưỡng hành động

| overall | Hành động |
|---|---|
| ≥ 0.90 | giao ngay |
| 0.75 – 0.90 | giao + cảnh báo, liệt kê trang yếu nhất |
| 0.60 – 0.75 | tự động **retry ở tier cao hơn** cho các trang yếu, rồi đánh giá lại |
| < 0.60 | không tự giao; đánh dấu cần người xem, vẫn cho tải kèm report |
| có blocking issue | không giao bất kể điểm |

Điểm quan trọng về sản phẩm: **luôn cho tải file** kèm report trung thực.
Giữ file lại không giúp ai; nói rõ trang nào có vấn đề thì có.

### 5.5 Report cho người dùng

```json
{
  "overall": 0.86,
  "verdict": "acceptable_with_warnings",
  "components": {"structural": 0.94, "translation": 0.91, "layout": 0.79,
                 "completeness": 1.00, "rendering": 0.88},
  "worst_pages": [7, 12],
  "issues_summary": {"text_overflow": 3, "font_substituted": 41, "table_holes": 1},
  "notes": [
    "Trang 7: bảng 2 phải giảm cỡ chữ xuống 8.4pt để vừa.",
    "Trang 12: một đoạn được đẩy sang trang phụ 12a.",
    "Font Computer Modern được thay bằng Latin Modern để hiển thị tiếng Việt."
  ]
}
```

`notes` viết bằng ngôn ngữ người dùng hiểu, sinh từ `IssueCode` bằng bảng template —
không phải log kỹ thuật đổ thẳng ra.
