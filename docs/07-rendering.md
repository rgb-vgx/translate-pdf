# 07 — PDF Rendering & Layout Reconstruction

Code: [`app/rendering/fitting.py`](../app/rendering/fitting.py), [`app/rendering/fonts.py`](../app/rendering/fonts.py)

> Đây là phần khó nhất của hệ thống. Understanding sai thì bản dịch sai;
> rendering sai thì **người dùng thấy ngay**.

---

## 1. Bài toán cốt lõi

```
Original:    [Hello world]                                  (62 pt)
Translated:  [Xin chào thế giới, đây là một câu dài hơn]    (196 pt)
```

Không thể vẽ text mới vào bbox cũ. Và ba "giải pháp" hiển nhiên đều sai:

| "Giải pháp" | Vì sao sai |
|---|---|
| Thu nhỏ font cho vừa | 3 dòng thành 4pt → không đọc được; và trang mất nhịp vì mỗi khối một cỡ chữ |
| Cắt bớt text | mất nội dung — vi phạm P6, tuyệt đối cấm |
| Cho tràn ra ngoài | đè lên khối bên cạnh, vỡ trang |

Giải pháp đúng là **flow layout**: coi cột là một dòng chảy, không phải tập hợp hộp cố định.

### Ngân sách giãn nở EN→VI

| Đo | Giá trị điển hình |
|---|---|
| Tỉ lệ ký tự VI/EN | 1.10 – 1.30 |
| Tỉ lệ bề rộng render (cùng font, cùng size) | 1.05 – 1.25 |
| Chiều cao dòng cần thêm (do dấu thanh chồng: `ế`, `ộ`, `ữ`) | +5 – 10% |
| Whitespace trống trong một trang academic điển hình | 8 – 15% |

Nhận xét quyết định: **whitespace sẵn có (~10%) KHÔNG đủ bù cho giãn nở (~20%)**.
Nghĩa là mọi tài liệu dịch EN→VI đều cần một cơ chế đẩy tràn thật sự,
không chỉ là "co chữ một chút". Đây là lý do Strategy B thuần tuý không đủ.

---

## 2. So sánh ba chiến lược (problem.md §14)

### Strategy A — Thay text trong content stream

Sửa trực tiếp toán tử `Tj`/`TJ` trong content stream của PDF gốc.

| ✅ | ❌ |
|---|---|
| Giữ nguyên tuyệt đối mọi thứ không đụng tới | **Không reflow được** — độ dài đổi là vỡ ngay |
| Kích thước file nhỏ | Font subset gốc **không có glyph tiếng Việt** (`ế`, `ộ`) → phải nhúng font mới, mất luôn ưu điểm |
| | Content stream là "súp" không theo thứ tự logic; một đoạn có thể nằm rải rác nhiều toán tử |
| | Kerning array `TJ` phải tính lại toàn bộ |

**Kết luận: không khả thi cho EN→VI.** Chỉ dùng được khi bản dịch ngắn hơn hoặc bằng bản gốc
và cùng bộ ký tự (ví dụ EN→ES với font đầy đủ) — không phải trường hợp của chúng ta.

### Strategy B — White-out + vẽ lại

Xoá text gốc (redaction), giữ nguyên vector/ảnh, vẽ text đã dịch lên trên.

| ✅ | ❌ |
|---|---|
| **Giữ nguyên 100% hình, biểu đồ, nền, khung, đường kẻ** | Chỉ reflow được **trong phạm vi khối** |
| Không cần tái tạo thứ không hiểu được | Text nở nhiều → tràn hoặc phải co chữ mạnh |
| Rủi ro thấp: phần không đụng tới chắc chắn đúng | Redaction có thể xoá nhầm nền/hình nếu bbox không chuẩn |
| Nhanh | Không đẩy nội dung sang trang sau được |

### Strategy C — Tái tạo trang từ IR

Dựng lại toàn bộ trang từ Document IR bằng một layout engine.

| ✅ | ❌ |
|---|---|
| **Reflow đầy đủ**: xuống dòng, sang cột, sang trang | Mất mọi thứ IR không nắm bắt được (nền, watermark, trang trí) |
| Typography nhất quán toàn tài liệu | Cần re-embed figure dưới dạng ảnh crop |
| Xử lý được text dài hơn bao nhiêu cũng được | Công sức kỹ thuật lớn nhất |
| Output "sạch", dễ đọc | Không còn *giống* bản gốc, chỉ *tương đương* |

### Khuyến nghị: **B+ mặc định, tự động chuyển C** (ADR-4)

Không chọn một chiến lược cho toàn hệ thống — chọn **theo trang**, dựa trên số đo:

```python
def choose_strategy(page: PageIR, translated: dict[str, FitEstimate]) -> Strategy:
    growth = required_height(translated) / available_height(page)
    graphic_richness = page.vector_coverage + page.image_coverage

    if growth <= 1.02:
        return Strategy.B_INPLACE          # gần như vừa, giữ nguyên trang
    if growth <= 1.25 and page.free_space_ratio > 0.10:
        return Strategy.B_PLUS             # B + đẩy dồn trong cột
    if graphic_richness > 0.35:
        return Strategy.B_PLUS_SPILL       # trang nhiều hình: giữ nền, tràn sang trang phụ
    return Strategy.C_REFLOW               # tái tạo hoàn toàn
```

**Strategy B+** = Strategy B cộng thêm hai khả năng:
1. Các khối trong cùng một cột được **đẩy dồn xuống** (không cố định y).
2. Phần không nhét được **tràn sang cột kế tiếp**, hoặc sang một **trang chèn thêm**
   ngay sau trang gốc (đánh số `12a`, `12b`), giữ nguyên hình ảnh và số trang gốc.

Trang chèn thêm là thoả hiệp then chốt: nó **giữ được fidelity của trang gốc**
(hình vẫn ở đúng chỗ) trong khi **không bao giờ mất nội dung**. Người đọc thấy
một trang phụ có phần văn bản tiếp theo — xấu hơn bản gốc, nhưng đầy đủ và dễ hiểu.

---

## 3. Layout engine: column-flow, không phải per-box fitting (ADR-5)

Sai lầm phổ biến: fit từng khối vào từng bbox một cách độc lập.
Kết quả là mỗi khối một cỡ chữ khác nhau, trang trông như bị vá.

Thiết kế đúng: **mỗi cột là một dòng chảy**.

```mermaid
flowchart TD
    A["Translated IR + LayoutHints"] --> B["Nhóm element theo (page, band, column)"]
    B --> C["Đo chiều cao tự nhiên<br/>tại font size gốc"]
    C --> D{"tổng <= chiều cao cột?"}
    D -->|có| E["Đặt tự nhiên<br/>giữ nguyên vị trí gốc"]
    D -->|không| F["1. Nén khoảng cách giữa khối<br/>(rẻ nhất, mắt không thấy)"]
    F --> G{"vừa?"}
    G -->|không| H["2. Giảm leading toàn cột<br/>1.20 -> 1.05"]
    H --> I{"vừa?"}
    I -->|không| J["3. Tracking âm nhẹ<br/>0 -> -1.5%"]
    J --> K{"vừa?"}
    K -->|không| L["4. Giảm font toàn cột<br/>tối đa -12%, sàn 7.5pt"]
    L --> M{"vừa?"}
    M -->|không| N["5. Đẩy khối cuối sang<br/>cột/trang kế tiếp"]
    E --> O["ColumnPlan"]
    G -->|có| O
    I -->|có| O
    K -->|có| O
    M -->|có| O
    N --> O
```

Thứ tự thang nới lỏng được chọn theo **mức độ mắt người nhận ra**:

| Bậc | Thao tác | Ngưỡng | Mắt nhận ra? |
|---|---|---|---|
| 1 | nén `space_between` | tới 60% | gần như không |
| 2 | giảm leading | 1.20 → 1.05 | khó, nếu đều toàn cột |
| 3 | tracking âm | 0 → −1.5% em | khó ở mức nhẹ |
| 4 | giảm font | tối đa −12%, sàn 7.5pt | có, nhưng chấp nhận được nếu **đều toàn cột** |
| 5 | đẩy tràn | — | có, nhưng trung thực |

**Nguyên tắc quan trọng: mọi thao tác áp dụng cho CẢ CỘT, không cho từng khối.**
Một cột co chữ 8% đều nhau trông bình thường; một cột có khối 10pt cạnh khối 9.2pt
trông như lỗi in.

Heading được miễn trừ khỏi bậc 4 (giảm font) với trọng số phạt cao hơn:
heading nhỏ đi làm vỡ phân cấp thị giác của cả tài liệu.

### Hàm phạt

```python
def penalty(r: Relaxation, is_heading: bool) -> float:
    return (
        6.0 * (1 - r.font_scale) * (3.0 if is_heading else 1.0)
        + 2.0 * (1 - r.leading_scale)
        + 1.5 * abs(r.tracking)
        + 0.5 * (1 - r.space_scale)
    )
```

Layout engine chọn tổ hợp có **penalty nhỏ nhất trong số các tổ hợp vừa**,
không phải tổ hợp đầu tiên vừa. Chênh lệch nhỏ nhưng cho kết quả đẹp hơn rõ rệt.

---

## 4. Line breaking

MVP dùng **greedy** (first-fit): đơn giản, nhanh, đủ tốt cho text căn trái.

Với text **justified** (đa số academic paper), greedy tạo ra "sông" khoảng trắng xấu.
Nâng cấp: **Knuth–Plass** với hàm badness

```
badness(line) = 100 * |stretch_ratio|^3
demerits = (10 + badness)^2 + hyphen_penalty + adjacent_line_mismatch
```

Ghi chú riêng cho tiếng Việt:
- Tiếng Việt **không gạch nối giữa từ**; ngắt dòng chỉ ở khoảng trắng.
- Nhưng tiếng Việt có nhiều **từ ghép hai âm tiết** (`máy tính`, `học máy`) —
  ngắt giữa chúng là hợp lệ về mặt kỹ thuật nhưng khó đọc. Nếu cần chất lượng cao,
  thêm penalty nhẹ cho việc ngắt giữa hai âm tiết của một từ ghép có trong từ điển.
- Không có hyphenation nghĩa là **stretch_ratio biến động lớn hơn** tiếng Anh
  → justified tiếng Việt cần cho phép giãn từ rộng hơn (`max_stretch` ~1.6× thay vì 1.4×),
  nếu không sẽ có nhiều dòng bị nén xấu.

---

## 5. Font

### Vấn đề cụ thể

Một paper LaTeX dùng `CMR10` subset chứa đúng những glyph mà bài báo cần —
**không có `ế`, `ộ`, `ữ`, `ằ`**. Không thể tái sử dụng font gốc.
Đây chính là lý do `latex_origin` từ [01](01-classification.md) hữu ích:
biết trước từ bước classification để chuẩn bị, thay vì fail ở phút cuối.

### Chính sách thay font

| Font gốc | Thay bằng | Vì sao |
|---|---|---|
| Computer Modern (`CMR*`) | **Latin Modern Roman** | LM là bản mở rộng Unicode chính thức của CM — **cùng thiết kế chữ**, có đủ tiếng Việt |
| `CMSS*` (sans) | Latin Modern Sans | |
| `CMTT*` (mono) | Latin Modern Mono | |
| Times / `NimbusRomNo9L` / `TeXGyreTermes` | **TeX Gyre Termes** hoặc Noto Serif | metric tương thích Times |
| Helvetica / Arial | TeX Gyre Heros / Noto Sans / Arimo | metric tương thích Helvetica |
| Palatino | TeX Gyre Pagella | |
| Courier | TeX Gyre Cursor / Noto Sans Mono | |
| Không rõ, serif | Noto Serif | |
| Không rõ, sans | Noto Sans | |
| Math (`CMMI`, `CMSY`, `MSAM`) | **giữ nguyên / Latin Modern Math** | công thức không chứa tiếng Việt |

Cặp Computer Modern → Latin Modern là món quà lớn cho use case academic:
bản dịch trông **gần như y hệt** bản gốc vì đó đúng là cùng một thiết kế chữ.

### Quy tắc bắt buộc

```python
def resolve_font(style: TextStyle, text: str, lang: str) -> ResolvedFont:
    candidate = SUBSTITUTION_TABLE.get(normalize(style.raw_font_name)) or default_for(style)
    missing = candidate.missing_glyphs(text)
    if missing:
        for fb in FALLBACK_CHAIN[lang]:
            if not fb.missing_glyphs(text):
                emit(Issue(FONT_SUBSTITUTED, detail={"from": candidate.name, "to": fb.name}))
                return fb
        emit(Issue(FONT_GLYPH_MISSING, severity=ERROR, detail={"chars": "".join(sorted(missing))}))
    return candidate
```

**Kiểm tra glyph coverage TRƯỚC khi vẽ, không phải sau.** Ô vuông tofu trong PDF
là lỗi không thể sửa sau khi đã render, và deterministic validation khó bắt
(pixel có tồn tại, chỉ là sai). Chi phí kiểm tra: một phép tra `cmap`, ~µs.

Nhúng font ở dạng **subset** — bảng font đầy đủ Noto Serif ~450 KB, subset cho một
tài liệu thường < 40 KB.

---

## 6. Xử lý từng loại nội dung khi render

| Loại | Cách xử lý |
|---|---|
| Paragraph | flow layout như §3 |
| Heading | miễn giảm font (penalty cao); giữ khoảng cách trên/dưới tương đối |
| **Equation** | ưu tiên: (1) chèn lại **crop ảnh gốc** — an toàn tuyệt đối; (2) render lại từ LaTeX nếu có và bật tuỳ chọn. Không bao giờ vẽ lại bằng text thường |
| **Table** | dựng lại lưới; bề rộng cột **tính lại** theo nội dung đã dịch (không giữ nguyên); nếu tràn: giảm padding → giảm font → cho phép ô xuống dòng → cuối cùng xoay ngang hoặc chia bảng |
| Figure | chèn lại ảnh crop gốc, giữ đúng vị trí và tỉ lệ; **không** dịch chữ trong hình (MVP) |
| Caption | flow bình thường, neo dưới figure / trên table |
| Footnote | dồn cuối trang; nếu tràn → chuyển sang endnote của trang kế |
| Header/Footer | vẽ lại y nguyên bản gốc (không dịch) |
| List | giữ marker gốc, chỉ dịch nội dung item |
| Code block | font mono, **không wrap** (thà tràn ngang có scroll còn hơn sai cú pháp); nếu quá rộng thì giảm font |

Về bảng: **tính lại bề rộng cột** là điểm quan trọng dễ bỏ sót. Cột `"Model"` (5 ký tự)
dịch thành `"Mô hình"` (7 ký tự) — giữ nguyên bề rộng cũ sẽ ép xuống dòng vô lý.
Thuật toán: phân bổ bề rộng theo `max(min_content_width)` rồi chia phần dư theo
tỉ lệ `max_content_width`, giống thuật toán bảng tự động của CSS.

---

## 7. Đánh giá renderer (problem.md §15)

| Renderer | Vẽ lên trang có sẵn | Layout/wrap | Shaping quốc tế | Nhúng font | License | Phù hợp |
|---|---|---|---|---|---|---|
| **PyMuPDF** | ✅ xuất sắc (redaction, overlay) | có `insert_htmlbox` (HTML/CSS con) | tốt (HarfBuzz bên trong) | ✅ | **AGPL-3.0** / thương mại | **Strategy A/B/B+** |
| **pypdfium2** | ✅ (render + overlay qua pikepdf) | ❌ tự viết | tự lo | qua pikepdf | BSD-3 | thay thế PyMuPDF khi license là vấn đề |
| **ReportLab** | ⚠️ khó nhập trang PDF gốc | ✅ Platypus flowables | trung bình | ✅ | BSD | **Strategy C** |
| **Cairo + Pango** | ⚠️ | ✅ Pango rất mạnh | ✅ tốt nhất nhóm | ✅ | LGPL/MPL | Strategy C, nếu cần shaping phức tạp |
| **HTML → PDF (WeasyPrint)** | ❌ | ✅ CSS engine | ✅ | ✅ | BSD | Strategy C |
| **HTML → PDF (Chromium)** | ❌ | ✅ **tốt nhất** | ✅ tốt nhất | ✅ | BSD | Strategy C, chất lượng cao nhất |
| **LaTeX → PDF** | ❌ | ✅ typography đẹp nhất | ✅ (XeLaTeX/LuaLaTeX) | ✅ | free | thí nghiệm cho academic |

### Trả lời trực tiếp hai câu hỏi của problem.md §15

**"Nếu mục tiêu là preserve layout của PDF gốc, renderer nào phù hợp nhất?"**

→ **PyMuPDF**, không có đối thủ gần. Lý do: nó là công cụ duy nhất trong danh sách
cho phép **giữ nguyên đối tượng PDF gốc** (hình, vector, nền, annotation) và
chỉ can thiệp có chọn lọc vào tầng text. Mọi renderer khác đều buộc phải
"vẽ lại từ đầu", tức là bạn chỉ giữ được những gì IR nắm bắt được.

⚠️ **Nhưng phải chốt license trước khi viết code.** PyMuPDF là AGPL-3.0;
nếu sản phẩm là SaaS closed-source thì cần license thương mại. Nếu không mua được,
kế hoạch B là `pypdfium2` (render) + `pikepdf` (thao tác object) + layout engine tự viết —
**đắt hơn đáng kể**, và đó là lý do quyết định này phải nằm ở tuần 1, không phải tuần 10.

**"Nếu PDF có complex typography thì có nên dùng HTML/CSS làm intermediate representation không?"**

→ **Không làm IR. Có làm rendering backend.**

Phân biệt hai vai trò:

| | HTML là IR (❌) | HTML là backend của Strategy C (✅) |
|---|---|---|
| Vị trí | thay thế Document IR | nằm sau Translated IR |
| Vấn đề | HTML là **format trình bày**, không có `confidence`, `source_ref`, `reading_order`, quan hệ figure–caption. Nhồi những thứ đó vào `data-*` attribute là dùng sai công cụ | IR vẫn là nguồn sự thật; HTML chỉ là ngôn ngữ mô tả cho engine dàn trang |
| Hệ quả | translation layer bị dính vào cú pháp trình bày; validation không kiểm tra được gì | được dùng miễn phí một engine ngắt dòng/float/shaping trưởng thành |

Cụ thể: `Translated IR → HTML/CSS (@page, absolute positioning) → Chromium → PDF`
là một backend **rất tốt** cho Strategy C, vì bạn nhận được line-breaking,
font fallback, shaping Unicode, float và column layout đã được kiểm nghiệm hàng tỉ lần.
Viết lại những thứ đó là một dự án riêng.

**LaTeX → PDF** cho tài liệu có `latex_origin > 0.9`: hấp dẫn về mặt thẩm mỹ
(bản dịch trông y như một paper thật) nhưng rủi ro cao — biên dịch có thể fail,
chậm (~2–10 s/lần), và một lỗi cú pháp nhỏ làm hỏng cả tài liệu.
Xếp vào **thí nghiệm giai đoạn sau**, có fallback sang Strategy C thường,
không đưa vào đường chính.

---

## 8. Kiến trúc renderer

```python
class PdfRenderer(Protocol):
    def render(self, ir: DocumentIR, plan: LayoutPlan, out: BinaryIO) -> RenderReport: ...

class LayoutEngine(Protocol):
    """Thuần tính toán — KHÔNG chạm PDF. Test được bằng số, không cần file."""
    def plan(self, ir: DocumentIR, cfg: RenderConfig) -> LayoutPlan: ...
```

Tách `LayoutEngine` khỏi `PdfRenderer` là quyết định đáng giá nhất trong module này:

- `LayoutEngine` là hàm thuần: IR vào, `LayoutPlan` (toạ độ, cỡ chữ, ngắt dòng) ra.
  Test được bằng assertion số học, chạy trong mili-giây, không cần font thật hay file PDF.
- `PdfRenderer` chỉ là "thợ vẽ": nhận toạ độ đã tính sẵn và đặt mực lên giấy.
  Đổi từ PyMuPDF sang pypdfium2 chỉ động vào tầng này.
- Bug layout được debug bằng cách in `LayoutPlan` ra JSON, không phải bằng cách
  mở PDF và nheo mắt nhìn.

`LayoutPlan` cũng là input trực tiếp cho deterministic validation ([08](08-validation.md)):
kiểm tra chồng lấn và tràn được thực hiện **trên plan, trước khi render**,
nên lỗi được bắt trước khi tốn công vẽ.
