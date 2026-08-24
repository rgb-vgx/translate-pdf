# 01 — PDF Inspection & Classification

```
PDF --> Inspect (rẻ, deterministic) --> Feature vector --> Classify --> ParserPlan
```

Nguyên tắc: **Inspector không bao giờ chạm GPU và không bao giờ decode toàn bộ ảnh.**
Chi phí mục tiêu: **< 150 ms cho PDF 30 trang** (sampling), để classification không bao giờ
là bottleneck và có thể chạy đồng bộ ngay trong API request nếu cần preview.

---

## 1. Inspector — thu thập signal

### 1.1 Chiến lược sampling

Không quét toàn bộ trang cho tài liệu dài:

```python
def sample_pages(n_pages: int) -> list[int]:
    if n_pages <= 12:
        return list(range(n_pages))
    # trang đầu (title/abstract) + trang cuối (references) luôn quan trọng
    head = [0, 1, 2]
    tail = [n_pages - 2, n_pages - 1]
    middle = evenly_spaced(3, n_pages - 2, k=7)
    return sorted(set(head + middle + tail))
```

Trang đầu và trang cuối **luôn** được lấy: chúng mang chữ ký academic mạnh nhất
(title block, abstract, references/bibliography).

### 1.2 Feature vector (per-page, rồi aggregate)

| Nhóm | Feature | Cách đo (PyMuPDF) | Ý nghĩa |
|---|---|---|---|
| **Text** | `char_count` | `len(page.get_text("text"))` | có embedded text hay không |
| | `text_density` | chars / (page_area/1000pt²) | phân biệt trang bìa, trang ảnh |
| | `text_coverage` | Σ area(span bbox) / page area | thước đo mạnh hơn char_count |
| | `garbled_ratio` | tỉ lệ ký tự thuộc `[�]` + tỉ lệ token không nằm trong lexicon | phát hiện font thiếu ToUnicode |
| | `invisible_text_ratio` | span có render mode `3` hoặc fill == background | OCR layer ẩn, hoặc injection |
| **Image** | `image_count`, `image_coverage` | `page.get_images()` + bbox, **không decode pixel** | scanned detection |
| | `full_page_image` | 1 ảnh phủ > 85% trang | dấu hiệu scan rõ ràng |
| | `max_pixels` | từ `/Width`×`/Height` trong xref | guard decompression bomb |
| **Vector** | `drawing_count` | `len(page.get_drawings())` | bảng kẻ khung, chart |
| | `hline_count`, `vline_count` | drawing với `abs(dy)<0.5` / `abs(dx)<0.5` | table ruling |
| **Font** | `font_names` | `page.get_fonts()` | LaTeX fingerprint |
| | `font_size_hist` | histogram size của span | heading detection |
| | `body_size` | mode của histogram theo char-weight | baseline cho heading |
| | `subset_ratio` | tỉ lệ font có prefix `ABCDEF+` | tài liệu được generate bằng typesetter |
| **Layout** | `n_columns` | projection profile trên trục x | multi-column |
| | `gutter_stability` | độ lệch chuẩn vị trí gutter qua các trang | 2-column thật hay ngẫu nhiên |
| | `right_margin_variance` | phương sai của `x1` các dòng full-width | justified vs ragged-right |
| | `leading_regularity` | phương sai của baseline delta | typeset grid |
| **Semantic** | `has_abstract`, `has_references`, `has_doi`, `has_arxiv_stamp` | regex trên text | academic |
| | `citation_density` | matches `\[\d+(,\s*\d+)*\]` hoặc `\([A-Z][a-z]+ et al\., \d{4}\)` per 1k chars | academic |
| | `equation_signal` | xem §3 | math |
| **Meta** | `producer`, `creator` | `doc.metadata` | LaTeX/Word origin |
| | `has_toc` | `doc.get_toc()` | structured document |
| | `has_js`, `has_embedded_files` | quét xref | security |

### 1.3 Feature nào quan trọng nhất — thứ tự tin cậy

1. `text_coverage` + `garbled_ratio` → quyết định **có dùng được native text không** (quan trọng nhất, mọi thứ khác phụ thuộc vào nó).
2. `image_coverage` + `full_page_image` → SCANNED.
3. `font_names` → LaTeX + math.
4. `n_columns` + `gutter_stability` → COMPLEX layout.
5. Semantic regex → ACADEMIC.

---

## 2. Bẫy lớn nhất: "có text" ≠ "text dùng được"

Đây là lỗi phổ biến nhất khi tự làm PDF pipeline. Ba trường hợp PDF **có** embedded text
nhưng text đó **vô dụng**:

| Trường hợp | Triệu chứng | Cách phát hiện |
|---|---|---|
| **Font thiếu `ToUnicode` CMap** | `get_text()` trả ra ký tự rác nhưng hiển thị vẫn đẹp (thường gặp ở PDF từ InDesign, hoặc TeX + Type3) | Với mỗi font trong `page.get_fonts()`, đọc xref xem có key `/ToUnicode` không. Nếu font phủ > 20% text mà thiếu ToUnicode → gate FAIL |
| **Type3 font** | Glyph là content stream, không có mã ký tự | `get_fonts()` trả `type == "Type3"` |
| **OCR layer chất lượng thấp** | Text đã có nhưng sai (scan cũ đã qua Acrobat OCR) | `invisible_text_ratio` cao + `garbled_ratio` cao + có full-page image |

**Kiểm tra dứt điểm — dictionary hit-rate:**

```python
def lexical_sanity(text: str, lang: str = "en") -> float:
    """Tỉ lệ token alphabetic nằm trong từ điển. < 0.55 => text hỏng."""
    tokens = [t.lower() for t in re.findall(r"[A-Za-z]{3,}", text)]
    if len(tokens) < 30:
        return 1.0  # quá ít dữ liệu để kết luận, không phạt
    hits = sum(1 for t in tokens if t in LEXICON[lang])
    return hits / len(tokens)
```

Ngưỡng thực dụng: `lexical_sanity < 0.55` **và** `char_count > 200` → coi như text hỏng, escalate OCR.
Dùng một wordlist ~60k từ tiếng Anh (SCOWL), nạp vào `frozenset`, chi phí ~vài ms.

Với PDF không phải tiếng Anh, thay lexicon bằng **character n-gram entropy**: text hỏng
có phân bố ký tự gần uniform, text thật có entropy thấp hơn nhiều.

---

## 3. Equation detection (không cần GPU)

Ba tín hiệu độc lập, cộng điểm:

**(a) Math font fingerprint** — tín hiệu mạnh nhất, gần như zero false positive:

```python
MATH_FONT_PATTERNS = [
    r"CMMI\d*", r"CMSY\d*", r"CMEX\d*",          # Computer Modern math
    r"LMMath", r"LMSans", r"LMRoman.*Math",       # Latin Modern
    r"MSAM\d*", r"MSBM\d*",                       # AMS symbols (blackboard, script)
    r"(STIX|XITS).*Math", r"TeXGyre.*Math",
    r"EUSM\d*", r"EUFM\d*",                       # Euler
    r"MathematicalPi", r"Symbol(MT)?$", r"Euclid(Math|Symbol)",
    r"CambriaMath", r"LatinModernMath",
]
```

Nếu bất kỳ span nào dùng font khớp các pattern trên → **chắc chắn có math**.

**(b) Unicode math block density** — với PDF không dùng math font riêng (Word equation, HTML→PDF):

```
U+2200–U+22FF (Mathematical Operators)
U+27C0–U+27EF, U+2A00–U+2AFF (Supplemental operators)
U+1D400–U+1D7FF (Mathematical Alphanumeric Symbols)
U+0370–U+03FF (Greek, khi xuất hiện lẻ giữa text Latin)
```

**(c) Geometric signal cho display equation:**

- Một dòng đơn lẻ, căn giữa (`|center_x - column_center| < 0.05 * col_width`)
- Cách dòng trên/dưới lớn hơn leading bình thường ≥ 1.4×
- Ở bên phải có `(1)`, `(2)`, `(3.7)` sát lề phải → **numbered equation**
- Chiều cao dòng lớn bất thường (do phân số, tổng, tích phân) — `bbox.height > 1.8 * body_line_height`

Kết hợp: `equation_signal = 0.6*(a) + 0.25*(b) + 0.15*(c)`.

---

## 4. Table detection (không cần GPU)

| Signal | Cách đo | Loại bảng bắt được |
|---|---|---|
| **Ruled lines** | Tìm cụm ≥ 3 horizontal + ≥ 2 vertical line trong một vùng bbox chung | bảng có khung đầy đủ |
| **Booktabs pattern** | 2–3 horizontal rule dài, **không có** vertical rule, cách nhau theo hàng | bảng LaTeX `booktabs` — chiếm đa số trong academic paper |
| **Whitespace grid** | Column alignment: các span có `x0` gần trùng nhau qua ≥ 3 dòng liên tiếp, và tồn tại ≥ 2 gap dọc xuyên suốt | bảng không kẻ |
| **Caption anchor** | Text bắt đầu bằng `Table \d+`, `TABLE \d+`, `Bảng \d+` | xác nhận + gán caption |

Booktabs là trường hợp phải làm cho đúng: rất nhiều pipeline bỏ sót vì tìm vertical line
mà bảng LaTeX chuẩn **không có vertical line nào**.

---

## 5. Column detection

```python
def detect_columns(spans, page_width, page_height) -> list[tuple[float, float]]:
    """Trả về list (x_start, x_end) của từng cột. Dùng vertical whitespace projection."""
    # 1. Chỉ dùng span "body": loại heading lớn, loại span quá ngắn
    body = [s for s in spans if s.size <= body_size * 1.15 and s.width > 8]
    if len(body) < 20:
        return [(0, page_width)]

    # 2. Projection: với mỗi cột pixel x, đếm tổng chiều cao text phủ lên nó
    bins = np.zeros(int(page_width))
    for s in body:
        bins[int(s.x0):int(s.x1)] += s.height

    # 3. Gutter = khoảng liên tục có projection ~0, đủ rộng và nằm giữa 2 vùng đặc
    text_top, text_bottom = text_area_bounds(body)
    min_gutter_w = 0.018 * page_width          # ~11pt trên A4
    min_side_mass = 0.15 * bins.sum()
    gutters = find_zero_runs(bins, min_width=min_gutter_w)
    gutters = [g for g in gutters if mass_left(g) > min_side_mass
                                  and mass_right(g) > min_side_mass]
    return split_by_gutters(page_width, gutters)
```

**Kiểm tra chéo bắt buộc — `gutter_stability`:**
gutter thật của tài liệu 2 cột nằm gần **cùng một vị trí x trên mọi trang**.
Nếu độ lệch chuẩn vị trí gutter qua các trang > 8pt → đó là whitespace ngẫu nhiên,
không phải cột. Đây là cách loại bỏ false positive kiểu "trang có một bảng 2 cột".

---

## 6. LaTeX-origin detection (không có file `.tex`)

Đây là câu hỏi thú vị nhất trong `problem.md` §3. Ta cần một **ensemble** vì mỗi tín hiệu
riêng lẻ đều có thể bị xóa (metadata bị scrub, font bị thay).

### Tier 1 — Metadata (dễ, nhưng dễ bị xóa)

```python
LATEX_PRODUCER = re.compile(
    r"pdfTeX|XeTeX|LuaTeX|LaTeX|dvips|dvipdfm|MiKTeX|TeX Live|"
    r"GPL Ghostscript.*dvips|VTeX|pdfeTeX",
    re.I,
)
```

Ngoài `doc.metadata["producer"]`, còn có khóa ít bị xóa hơn: `PTEX.Fullbanner`
trong document catalog / trailer — pdfTeX ghi chuỗi kiểu
`This is pdfTeX, Version 3.141592653-2.6-1.40.24`. Nhiều tool "clean metadata"
không đụng tới nó.

Ngược lại: `Microsoft® Word`, `Acrobat Distiller`, `Skia/PDF` (Chrome), `Quartz PDFContext` (macOS)
→ chắc chắn **không** phải LaTeX.

### Tier 2 — Font fingerprint (rất mạnh)

| Font family | Ý nghĩa |
|---|---|
| `CMR*, CMBX*, CMTI*, CMSS*, CMTT*, CMMI*, CMSY*, CMEX*` | Computer Modern → TeX gần như chắc chắn |
| `LMRoman*, LMSans*, LMMono*, LatinModern*` | Latin Modern → pdfLaTeX/XeLaTeX hiện đại |
| `NimbusRomNo9L`, `URWPalladioL`, `TeXGyre{Termes,Pagella,Heros,Bonum}` | LaTeX với gói `times`/`palatino`/`newtx` |
| `SFRM*, SFBX*` | Slide/beamer variants |
| `MSAM10, MSBM10, EUSM*, EUFM*` | AMS/Euler → LaTeX |
| `XCharter, Libertine, Biolinum, STIXTwoText` | LaTeX modern font stack |
| `ptmr8t, phvr8t, pcrr8t` (tên 8-char kiểu TFM) | tên font theo chuẩn Berry — chỉ TeX dùng |

Quy tắc tên Berry (`ptmr8t` = **p**ostscript **tm** times **r** regular **8t** T1-encoding)
là chữ ký gần như tuyệt đối của TeX.

### Tier 3 — Typographic fingerprint (không thể xóa)

Đây là phần quan trọng: kể cả khi metadata bị scrub và font bị thay bằng Times New Roman,
**cách TeX đặt chữ vẫn để lại dấu vết đo được**.

| Fingerprint | Cách đo | Vì sao TeX khác |
|---|---|---|
| **Right margin cực đều** | `std(x1)` của các dòng full-justified body < **0.6 pt** | TeX dùng thuật toán Knuth–Plass tối ưu toàn đoạn; Word justify từng dòng greedy → sai số lớn hơn nhiều (thường 1–3pt do rounding) |
| **Tần suất gạch nối cuối dòng cao** | `hyphen_line_ratio` = số dòng kết thúc bằng `-` / tổng dòng. TeX ≈ 0.08–0.20; Word ≈ 0.00–0.03 (mặc định tắt hyphenation) | TeX bật hyphenation mặc định và ưa gạch nối hơn giãn từ |
| **Ligature glyph thật** | Có ký tự `ﬁ ﬂ ﬀ ﬃ ﬄ` (U+FB00–FB04) trong text extract | TeX/OT ligature; Word thường không xuất ligature vào text layer |
| **Leading tuyệt đối đều** | `std(baseline_delta)` trong đoạn < **0.05 pt** | `\baselineskip` là hằng số cứng |
| **Kerning array dày đặc** | Trong content stream, tỉ lệ `TJ` (array có số kerning) so với `Tj` rất cao; mỗi `TJ` chứa nhiều số | TeX xuất vị trí từng glyph/nhóm glyph, không phó mặc cho font engine |
| **Indent đoạn = hằng số** | Các đoạn body có `x0` lệch đúng ~15pt (1em) so với lề, và **đoạn đầu section không indent** | `\parindent` + quy ước `indentfirst` |
| **Section numbering** | Regex `^\d+(\.\d+)*\s+[A-Z]` với font đậm/lớn hơn body | `\section` numbering |
| **Footnote rule** | Một horizontal line ngắn (~0.4×`\textwidth`) ở cuối trang, phía trên text nhỏ | `\footnoterule` mặc định LaTeX |

**arXiv stamp** — nếu có, kết luận ngay:

```python
ARXIV_STAMP = re.compile(r"arXiv:\d{4}\.\d{4,5}v\d+\s+\[[\w\-\.]+\]")
# nằm ở lề trái trang 1, xoay 90 độ: span.dir == (0, 1) hoặc (0, -1)
```

### Tier 4 — Tổng hợp

```python
@dataclass
class LatexEvidence:
    metadata: float      # 0..1
    fonts: float
    typography: float
    arxiv: bool

def latex_score(e: LatexEvidence) -> float:
    if e.arxiv:
        return 1.0
    # Noisy-OR: mỗi tier là một "nhân chứng" độc lập
    p_not = (1 - 0.90 * e.metadata) * (1 - 0.85 * e.fonts) * (1 - 0.75 * e.typography)
    return 1 - p_not
```

Dùng **noisy-OR** chứ không phải trung bình có trọng số: chỉ cần **một** tier
cho bằng chứng mạnh là đủ kết luận, và các tier không bù trừ cho nhau.

### Ta dùng `latex_score` để làm gì?

Đây mới là phần thực dụng — biết PDF từ LaTeX **thay đổi ít nhất 6 quyết định downstream**:

| latex_score cao ⇒ | Hành động |
|---|---|
| Math font có mặt | Bật **equation extraction từ font-level** thay vì gọi formula model |
| Bảng dùng booktabs | Chuyển table detector sang chế độ "không vertical rule" |
| Reading order Manhattan | Tăng độ tin cậy XY-cut, **giảm** khả năng escalate VLM |
| Caption ở dưới figure, trên table | Đặt prior cho caption-anchor matching |
| References dạng `[1] Author...` | Bật reference parser theo `\bibitem` layout |
| Có thể tái tạo bằng LaTeX | Mở đường cho **Strategy C+** (render lại bằng LaTeX, xem [07](07-rendering.md)) |
| Font là subset CM/LM | Cảnh báo sớm: **font gốc không có glyph tiếng Việt** → bắt buộc font substitution |

Điểm cuối cùng là lý do thực tế nhất để detect LaTeX: Computer Modern subset trong
một paper tiếng Anh **không chứa `ế`, `ộ`, `ữ`**. Biết trước điều này ở bước classification
giúp renderer chuẩn bị font thay thế thay vì fail ở phút cuối.

---

## 7. Classifier

### 7.1 Vấn đề với 5 nhãn phẳng

`problem.md` đề xuất `TEXT_PDF | SCANNED_PDF | COMPLEX_TEXT_PDF | ACADEMIC_PDF | MIXED_PDF`.
Nhưng các nhãn này **không loại trừ nhau**: một academic paper 2 cột có bảng vừa là
`ACADEMIC` vừa là `COMPLEX_TEXT`.

**Thiết kế: nhãn chính + profile flags.** Nhãn chính quyết định *đường parser*;
flags quyết định *component nào được bật*.

```python
class PrimaryClass(StrEnum):
    TEXT_PDF          = "text_pdf"           # native text sạch, layout đơn giản
    COMPLEX_TEXT_PDF  = "complex_text_pdf"   # native text sạch, layout khó
    ACADEMIC_PDF      = "academic_pdf"       # complex + semantic hierarchy học thuật
    SCANNED_PDF       = "scanned_pdf"        # không có native text dùng được
    MIXED_PDF         = "mixed_pdf"          # các trang thuộc lớp khác nhau

class DocumentProfile(BaseModel):
    primary: PrimaryClass
    latex_origin: float          # 0..1
    has_tables: bool
    has_equations: bool
    has_figures: bool
    n_columns: int               # mode qua các trang
    is_multi_column: bool
    scanned_page_ratio: float
    native_text_usable: bool
    per_page: list[PageClass]    # cho MIXED_PDF
```

### 7.2 Decision tree (deterministic, có thể audit)

```python
def classify(f: Features) -> PrimaryClass:
    # 1. Native text có dùng được không?  -- câu hỏi quan trọng nhất
    usable = (
        f.text_coverage >= 0.02
        and f.char_count_per_page >= 120
        and f.lexical_sanity >= 0.55
        and f.tounicode_coverage >= 0.80
        and f.type3_ratio < 0.30
    )
    if not usable:
        return PrimaryClass.SCANNED_PDF

    # 2. Trang không đồng nhất?
    if f.scanned_page_ratio > 0.15 and f.scanned_page_ratio < 0.85:
        return PrimaryClass.MIXED_PDF

    # 3. Academic?
    if academic_score(f) >= 0.70:
        return PrimaryClass.ACADEMIC_PDF

    # 4. Layout phức tạp?
    complex_signals = sum([
        f.is_multi_column,
        f.has_tables,
        f.has_equations,
        f.figure_count_per_page > 0.5,
        f.drawing_count_per_page > 40,
    ])
    if complex_signals >= 2:
        return PrimaryClass.COMPLEX_TEXT_PDF

    return PrimaryClass.TEXT_PDF
```

### 7.3 Academic score

```python
def academic_score(f: Features) -> float:
    signals = {
        "abstract_heading":   (f.has_abstract,          0.20),
        "references_section": (f.has_references,        0.20),
        "citation_density":   (f.citation_density > 2,  0.15),
        "doi_or_arxiv":       (f.has_doi or f.has_arxiv,0.15),
        "two_column":         (f.is_multi_column,       0.10),
        "numbered_sections":  (f.numbered_sections >= 3,0.10),
        "latex_origin":       (f.latex_score > 0.6,     0.10),
    }
    return sum(w for present, w in signals.values() if present)
```

Ngưỡng 0.70 nghĩa là cần ít nhất `abstract + references + một tín hiệu nữa`.
Sách giáo trình có references nhưng không có abstract → không bị phân loại nhầm thành paper.

### 7.4 Từ class sang ParserPlan

| Class | Native | Layout model | Table rec. | Formula rec. | OCR | VLM |
|---|---|---|---|---|---|---|
| `TEXT_PDF` | ✅ | chỉ khi gate fail | ❌ | ❌ | ❌ | fallback |
| `COMPLEX_TEXT_PDF` | ✅ | ✅ | nếu `has_tables` | nếu `has_equations` | ❌ | fallback |
| `ACADEMIC_PDF` | ✅ | ✅ | ✅ | ✅ | ❌ | fallback |
| `SCANNED_PDF` | ❌ | ✅ | ✅ | ✅ | ✅ | fallback nếu OCR gate fail |
| `MIXED_PDF` | per-page | per-page | per-page | per-page | per-page | per-page |

`MIXED_PDF` **không** có đường riêng — nó chỉ nghĩa là quyết định được đưa xuống mức trang.
Đây là lý do `PageClass` tồn tại trong IR.

---

## 8. Test plan cho classifier

Classifier là component dễ regress nhất. Golden corpus tối thiểu:

| Nhóm | Số file | Nguồn |
|---|---|---|
| arXiv papers (LaTeX, 2 cột) | 15 | arXiv, đa ngành |
| arXiv papers (LaTeX, 1 cột) | 10 | preprint style |
| Word→PDF report | 10 | 1 cột, có bảng |
| Scanned (300dpi, sạch) | 5 | |
| Scanned (150dpi, nghiêng) | 5 | |
| PDF có OCR layer sai | 5 | Acrobat OCR trên scan xấu |
| PDF thiếu ToUnicode | 3 | InDesign export |
| Mixed (paper + scan phụ lục) | 3 | |
| Slide deck (Beamer / PowerPoint) | 5 | |

Assertion: `primary` đúng, `latex_origin` đúng phía ngưỡng 0.5, `n_columns` đúng.
Chạy trong CI, thời gian < 30s cho toàn corpus.
