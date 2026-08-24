Bạn là Principal Document AI Architect + Python Backend Engineer.

Tôi đang xây dựng một hệ thống dịch tài liệu pdf đa định dạng. 
# PDF Translation Pipeline

Mục tiêu:

PDF
→ Document Understanding
→ Document IR
→ Translation
→ PDF Rendering


---

## 1. Bối cảnh

PDF là format khó nhất vì PDF không lưu semantic structure giống DOCX/OOXML.

PDF có thể thuộc nhiều loại:

1. Text-based PDF
2. Scanned PDF
3. Academic paper
4. Technical document
5. Multi-column paper
6. PDF chứa table
7. PDF chứa equation/math
8. PDF chứa figure + caption
9. PDF có header/footer
10. PDF có complex layout

Một số academic paper có thể được generate từ LaTeX nhưng người dùng chỉ upload PDF và không có source `.tex`.

Hệ thống phải xử lý được cả trường hợp này.

---

# 2. Architecture bắt buộc

Thiết kế theo:

PDF
 ↓
PDF Document Understanding
 ↓
Document IR
 ↓
Translation
 ↓
PDF Renderer
 ↓
Translated PDF

Trong đó:

- PDF parser/document understanding không được phụ thuộc vào LLM translation.
- Translation engine không được biết PDF implementation.
- Renderer chỉ nhận Translated IR.
- VLM chỉ là một component trong Document Understanding.
- Không mặc định dùng VLM cho mọi PDF.
- Ưu tiên deterministic extraction khi có thể.

---

# 3. PDF Classification

Thiết kế một PDF analyzer:

PDF
 ↓
Inspect
 ↓
Classify
 ↓
Parser selection

Phân loại:

TEXT_PDF
SCANNED_PDF
COMPLEX_TEXT_PDF
ACADEMIC_PDF
MIXED_PDF

Phân tích cách detect:

- có embedded text hay không
- text density
- image density
- font information
- number of columns
- table presence
- equation presence
- academic-paper characteristics

Đặc biệt phân tích cách detect một PDF có khả năng được generate từ LaTeX/academic typesetting dù không có source `.tex`.

---

# 4. Parser Strategy

Thiết kế parser hierarchy:

PDF
 │
 ├── Native PDF Parser
 │      └── PyMuPDF / Poppler
 │
 ├── Layout Parser
 │
 ├── OCR
 │
 └── VLM Parser

Hãy xác định chính xác khi nào dùng từng tầng.

Ví dụ:

Text PDF:

PDF
→ PyMuPDF
→ text + bbox + font
→ IR

Scanned PDF:

PDF
→ render page
→ OCR/VLM
→ IR

Complex academic PDF:

PDF
→ native extraction
→ layout analysis
→ VLM fallback
→ IR

Không được dùng VLM nếu deterministic parser đã đủ tốt.

---

# 5. Document IR

Thiết kế PDF → IR schema.

IR phải biểu diễn được:

- page
- text block
- heading
- paragraph
- list
- table
- table cell
- figure
- caption
- equation
- inline math
- header
- footer
- footnote
- reference
- citation
- code block

Mỗi element cần:

- id
- type
- content
- page
- bbox
- reading_order
- style
- confidence
- source_ref

Ví dụ:

{
  "id": "p3_block_12",
  "type": "paragraph",
  "page": 3,
  "bbox": [72, 180, 520, 250],
  "reading_order": 12,
  "content": "...",
  "confidence": 0.98
}

Hãy thiết kế Python/Pydantic models cụ thể.

---

# 6. Reading Order

Đây là vấn đề quan trọng.

Ví dụ PDF hai cột:

┌──────────────┬──────────────┐
│ Column 1     │ Column 2     │
│ paragraph A  │ paragraph C  │
│ paragraph B  │ paragraph D  │
└──────────────┴──────────────┘

Extraction không được trả:

A
C
B
D

mà phải:

A
B
C
D

Hãy thiết kế reading-order algorithm.

Phân tích:

- bbox
- columns
- block clustering
- heading hierarchy
- whitespace
- font size
- alignment

Có thể dùng ML/VLM nếu deterministic algorithm không đủ.

---

# 7. Academic PDF

Đây là use case quan trọng.

Ví dụ:

- paper
- proceedings
- research article

Có:

- title
- author
- abstract
- section
- subsection
- paragraph
- equation
- figure
- table
- caption
- references
- appendix

Hãy thiết kế academic-document detector.

Sau đó tạo semantic hierarchy:

Document
├── Title
├── Authors
├── Abstract
├── Section
│   ├── Subsection
│   └── Paragraph
├── Figure
├── Table
├── References
└── Appendix

---

# 8. VLM

Đánh giá các VLM/document models phù hợp hiện nay.

Ưu tiên:

- open-source
- self-host
- GPU inference
- document understanding
- multilingual
- table recognition
- equation recognition
- reading order
- layout analysis

Đặc biệt đánh giá:

PaddleOCR-VL và các model tương đương.

Không chỉ nêu tên model.

Hãy phân tích:

- VRAM requirement
- speed
- accuracy
- input format
- output format
- batch processing
- production suitability

Giả định ban đầu:

NVIDIA RTX 3060 12GB.

Hãy đề xuất model có thể chạy thực tế trên hardware này.

---

# 9. VLM không được trực tiếp dịch PDF

Thiết kế:

PDF
 ↓
VLM
 ↓
Document IR
 ↓
Translation LLM
 ↓
Translated IR
 ↓
PDF Renderer

Không làm:

PDF
 ↓
VLM
 ↓
"Translate this page"
 ↓
image

vì cách này khó preserve layout và mapping.

---

# 10. Protected Content

Phải bảo vệ:

- equations
- mathematical expressions
- code
- URLs
- citations
- reference IDs
- identifiers

Ví dụ:

Original:

The model computes $D = \{d_1,...,d_M\}$ using RAG.

Translation input:

The model computes [MATH_001] using RAG.

Translation:

Mô hình tính toán [MATH_001] bằng RAG.

Restore:

Mô hình tính toán $D = \{d_1,...,d_M\}$ bằng RAG.

Thiết kế placeholder registry.

---

# 11. Tables

Thiết kế:

Table
├── Row
│   ├── Cell
│   └── Cell
└── Row
    ├── Cell
    └── Cell

Cần preserve:

- rowspan
- colspan
- cell bbox
- border
- alignment
- font
- background
- cell content

Translation chỉ thay semantic content.

---

# 12. Equation

Phân biệt:

- inline equation
- display equation
- numbered equation
- equation block

Đề xuất strategy:

Text PDF:
→ extract equation nếu có thể

Complex PDF:
→ equation recognition

Không được để translation LLM làm thay đổi equation.

Nếu equation có LaTeX representation thì ưu tiên giữ nguyên.

---

# 13. PDF Rendering

Đây là phần khó nhất.

Thiết kế:

Translated IR
 ↓
Layout Engine
 ↓
PDF Renderer
 ↓
translated.pdf

Phải xử lý:

- translated text dài hơn original
- line wrapping
- font fallback
- font size adjustment
- paragraph height
- bbox overflow
- collision
- table overflow
- page overflow
- multi-column layout
- headers/footers

Ví dụ:

Original:

[Hello world]

Translated:

[Xin chào thế giới, đây là một câu dài hơn rất nhiều]

Không thể đơn giản vẽ translated text vào cùng bbox.

Hãy thiết kế text-fitting algorithm.

---

# 14. Layout Reconstruction Strategy

So sánh ba chiến lược:

### Strategy A

Replace text trong PDF.

### Strategy B

White-out original text
+
draw translated text.

### Strategy C

Reconstruct page từ Document IR.

Phân tích ưu nhược điểm.

Đưa ra recommendation.

---

# 15. PDF Renderer

Đánh giá:

- PyMuPDF
- ReportLab
- Cairo
- HTML → PDF
- LaTeX → PDF

Đặc biệt trả lời:

Nếu mục tiêu là preserve layout của PDF gốc, renderer nào phù hợp nhất?

Nếu PDF có complex typography thì có nên dùng HTML/CSS làm intermediate representation không?

---

# 16. Visual Validation

Sau render:

Original PDF
       │
       ├───────────┐
       ▼           ▼
Original image   Translated image
       │           │
       └─────┬─────┘
             ▼
            VLM
             ↓
       Layout validation

VLM cần phát hiện:

- text overflow
- missing content
- collision
- broken table
- missing figure
- wrong layout
- broken equation

Nhưng phải kết hợp với deterministic checks.

---

# 17. Quality Score

Thiết kế:

Document Quality Score

structural_score
translation_score
layout_score
completeness_score
rendering_score

Đề xuất cách tính.

---

# 18. PDF Processing Pipeline

Thiết kế end-to-end pipeline:

Upload
 ↓
PDF inspection
 ↓
Classification
 ↓
Parser selection
 ↓
Document Understanding
 ↓
Document IR
 ↓
Semantic segmentation
 ↓
Protected-content extraction
 ↓
Translation
 ↓
Translated IR
 ↓
Layout calculation
 ↓
PDF rendering
 ↓
Deterministic validation
 ↓
Visual validation
 ↓
Final PDF

Hãy tạo sequence diagram bằng Mermaid.

---

# 19. Fallback Strategy

Thiết kế fallback:

Native extraction
 ↓
quality check
 ↓
good?
 ├── yes → continue
 └── no
       ↓
    layout parser
       ↓
    quality check
       ↓
    good?
       ├── yes → continue
       └── no
             ↓
           VLM/OCR

Không được mặc định chạy toàn bộ pipeline nặng nhất.

---

# 20. Performance

Phân tích performance trên:

RTX 3060 12GB.

Đưa ra estimate/benchmark strategy cho:

- PDF parsing
- rendering pages
- OCR
- VLM inference
- translation
- rendering
- validation

Đặc biệt phân tích:

- pages/sec
- VRAM
- batch size
- concurrency
- CPU/GPU utilization

---

# 21. Production Architecture

Thiết kế riêng PDF worker:

API
 ↓
Job Queue
 ↓
PDF Worker
 ├── Parser
 ├── VLM
 ├── Translation
 ├── Renderer
 └── Validator
 ↓
Object Storage

Phân tích MVP modular monolith vs tách microservice.

Tôi không muốn over-engineering.

---

# 22. Security

PDF là untrusted input.

Phân tích:

- malicious PDF
- zip bomb
- decompression bomb
- malformed PDF
- huge page count
- huge image
- memory exhaustion
- VLM prompt injection
- embedded scripts
- external resource loading

Thiết kế sandbox và resource limits.

---

# 23. Project Structure

Đề xuất Python project structure:

app/
├── api/
├── domain/
│   ├── ir/
│   ├── document/
│   └── translation/
├── parsers/
│   ├── pdf/
│   ├── ocr/
│   └── vlm/
├── layout/
├── translation/
├── rendering/
│   └── pdf/
├── validation/
├── workers/
├── storage/
└── infrastructure/

Giải thích responsibility của từng module.

---

# 24. Technology Recommendation

Hãy đưa ra recommendation cuối cùng cho:

PDF parser
OCR
Layout analyzer
VLM
Translation model
PDF renderer
Queue
Storage
Database

Ưu tiên open-source/self-host nếu có thể.

Nếu một component nên dùng external API thì giải thích tại sao.

---

# 25. MVP

Đề xuất MVP chỉ tập trung vào:

- text-based PDF
- academic PDF
- English → Vietnamese
- paragraphs
- headings
- tables cơ bản
- figures
- captions
- equations
- citations
- two-column layout

VLM chỉ được sử dụng khi native parser không đạt quality threshold.

Chưa cần:

- handwriting
- scanned books
- complex forms
- image text replacement

---

# 26. Kết luận

Cuối cùng hãy đưa ra một architecture duy nhất.

Tôi muốn câu trả lời có:

1. Architecture diagram
2. Data flow
3. Document IR schema
4. Parser abstraction
5. VLM integration
6. Translation pipeline
7. PDF renderer design
8. Layout reconstruction algorithm
9. Validation algorithm
10. Technology stack
11. MVP implementation plan
12. Production evolution

Quan trọng nhất:

**Đừng biến bài toán thành "OCR PDF rồi dịch".**

Hãy coi đây là bài toán:

**PDF → Structured Document → Translation → Layout Reconstruction → PDF**

và **Document IR phải là abstraction trung tâm.**