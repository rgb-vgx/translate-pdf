# 03 — Document IR

> IR là **abstraction trung tâm**. Nếu IR đúng, mọi thứ khác chỉ là kỹ thuật.
> Nếu IR sai, không renderer nào cứu được.

Code: [`app/domain/ir/models.py`](../app/domain/ir/models.py), [`app/domain/ir/enums.py`](../app/domain/ir/enums.py)

---

## 1. Ba quyết định thiết kế nền tảng

### 1.1 IR có **hai tầng**: physical và logical

```
PHYSICAL LAYER (nơi nó nằm trên giấy)     LOGICAL LAYER (nó là gì trong tài liệu)
─────────────────────────────────────     ────────────────────────────────────────
DocumentIR.pages[]                        DocumentIR.logical_root
  PageIR.columns[]                          LogicalNode(type=title)
  PageIR.element_ids[]                      LogicalNode(type=abstract)
    Element.bbox, page_no, reading_order     LogicalNode(type=section, level=1)
    Element.style (font, size, color)          LogicalNode(type=section, level=2)
                                                 -> refs: [p3_par_12, p3_par_13]
```

Hai tầng liên kết qua **element id**, không lồng nhau.

Vì sao phải tách:
- Một section trải qua nhiều trang và nhiều cột → không thể là cây theo trang.
- Một figure "thuộc" section 3 về mặt logic nhưng được đặt ở đầu trang 5 về mặt vật lý.
- Renderer cần physical; translation cần logical (để biết ngữ cảnh "đoạn này nằm trong section nào").
- Footnote nằm cuối trang (physical) nhưng thuộc câu ở giữa trang (logical).

Gộp hai tầng làm một là sai lầm thiết kế phổ biến nhất trong các pipeline loại này.

### 1.2 Nội dung text là **inline stream**, không phải `str`

```python
# SAI
content: str = "The model computes $D = \\{d_1,...\\}$ using RAG [3]."

# ĐÚNG
content: list[Inline] = [
    InlineText(text="The model computes "),
    InlineMath(latex="D = \\{d_1,\\dots,d_M\\}", display=False, bbox=...),
    InlineText(text=" using "),
    InlineText(text="RAG", style=TextStyle(bold=True)),
    InlineCitation(keys=["ref_3"], raw="[3]"),
    InlineText(text="."),
]
```

Lý do:
- **Protected content nằm ở mức inline.** Nếu content là `str` thì việc bảo vệ công thức
  trở thành regex trên chuỗi — không bao giờ đủ tin cậy.
- **Style nằm ở mức inline.** Bold/italic giữa câu phải sống sót qua dịch.
- Renderer cần biết run nào đổi font (công thức giữ font toán, text đổi sang font Việt).

### 1.3 Mọi element mang **provenance** và **confidence**

```python
source_ref: SourceRef   # tier nào, parser nào, model version nào, xref/span gốc nào
confidence: float       # 0..1
issues: list[Issue]     # cảnh báo có cấu trúc, không phải log string
```

Không có provenance thì không debug được, không audit được, và không thể trả lời
"vì sao trang này xấu". `source_ref` cũng cho phép **replay có chọn lọc**:
re-parse chỉ những element đến từ tier 5 khi nâng cấp model VLM.

---

## 2. Sơ đồ IR

```mermaid
classDiagram
    class DocumentIR {
        +str ir_version
        +DocumentMeta meta
        +DocumentProfile profile
        +list~PageIR~ pages
        +dict~str,Element~ elements
        +LogicalNode logical_root
        +dict~str,Asset~ assets
        +list~Issue~ issues
    }
    class PageIR {
        +int number
        +Size size
        +int rotation
        +PageClass page_class
        +list~Column~ columns
        +Margins margins
        +list~str~ element_ids
        +str background_asset_id
    }
    class Element {
        <<abstract>>
        +str id
        +ElementType type
        +int page
        +BBox bbox
        +int reading_order
        +str parent_id
        +TextStyle style
        +float confidence
        +SourceRef source_ref
        +list~Issue~ issues
    }
    class TextElement {
        +list~Inline~ content
        +int level
        +LayoutHints layout_hints
    }
    class TableElement {
        +int n_rows
        +int n_cols
        +list~TableCell~ cells
        +str caption_id
        +TableBorders borders
    }
    class FigureElement {
        +str asset_id
        +str caption_id
        +str alt_text
    }
    class EquationElement {
        +str latex
        +bool display
        +str number
        +str image_asset_id
    }
    class ListElement {
        +ListStyle marker_style
        +list~str~ item_ids
    }
    class LogicalNode {
        +str id
        +LogicalType type
        +int level
        +list~str~ element_refs
        +list~LogicalNode~ children
    }

    DocumentIR "1" *-- "n" PageIR
    DocumentIR "1" *-- "n" Element
    DocumentIR "1" *-- "1" LogicalNode
    Element <|-- TextElement
    Element <|-- TableElement
    Element <|-- FigureElement
    Element <|-- EquationElement
    Element <|-- ListElement
    TableElement "1" *-- "n" TableCell
    LogicalNode "1" *-- "n" LogicalNode
```

---

## 3. Element types

| Type | Class | Ghi chú |
|---|---|---|
| `paragraph` | `TextElement` | đơn vị dịch chính |
| `heading` | `TextElement` | `level` 1–6 |
| `title` | `TextElement` | tiêu đề tài liệu, khác heading |
| `author`, `affiliation` | `TextElement` | không dịch tên người |
| `abstract` | `TextElement` | dịch, nhưng heading "Abstract" → "Tóm tắt" |
| `list` | `ListElement` | container |
| `list_item` | `TextElement` | `parent_id` trỏ tới list |
| `table` | `TableElement` | |
| `table_cell` | `TableCell` | không phải Element độc lập, nằm trong table |
| `figure` | `FigureElement` | |
| `caption` | `TextElement` | liên kết 2 chiều với figure/table |
| `equation` | `EquationElement` | display |
| `inline_math` | `InlineMath` | **không phải Element** — là inline |
| `header`, `footer` | `TextElement` | thường **không dịch**, chỉ copy |
| `page_number` | `TextElement` | không dịch |
| `footnote` | `TextElement` | dịch |
| `reference_entry` | `TextElement` | thường **không dịch** (xem [06](06-translation.md)) |
| `code_block` | `TextElement` | **không dịch** nội dung, chỉ dịch comment nếu bật |
| `toc_entry` | `TextElement` | dịch, cần cập nhật số trang sau render |

Quyết định quan trọng: `inline_math` và `citation` **là inline, không phải element**.
Nếu làm chúng thành element thì mỗi câu chứa công thức sẽ vỡ thành 3 element,
và dịch từng mảnh sẽ mất ngữ pháp.

---

## 4. Table model

```python
class TableCell(BaseModel):
    id: str
    row: int
    col: int
    rowspan: int = 1
    colspan: int = 1
    bbox: BBox
    is_header: bool = False
    content: list[Inline]
    align: Alignment = Alignment.LEFT
    valign: VAlign = VAlign.TOP
    style: TextStyle | None = None
    background: Color | None = None
    borders: CellBorders | None = None
    confidence: float = 1.0
```

**Bất biến được validate:**
```python
@model_validator(mode="after")
def check_grid(self) -> "TableElement":
    occupied = np.zeros((self.n_rows, self.n_cols), dtype=bool)
    for c in self.cells:
        sl = (slice(c.row, c.row + c.rowspan), slice(c.col, c.col + c.colspan))
        if occupied[sl].any():
            raise ValueError(f"cell overlap at {c.id}")
        occupied[sl] = True
    if not occupied.all():
        # ô trống hợp lệ trong bảng thật -> chỉ cảnh báo, không raise
        self.issues.append(Issue(code="table_holes", severity="warning"))
    return self
```

Grid consistency phải được kiểm tra ở **IR level**, không phải ở renderer.
Bảng có ô chồng nhau sẽ làm renderer sinh output vô nghĩa mà không ai biết vì sao.

**Dịch bảng:** chỉ `cell.content` được dịch. `rowspan`, `colspan`, `bbox`, `borders`,
`background`, `align` là bất biến. Header row được dịch với context "đây là tiêu đề cột của bảng: {caption}".

---

## 5. Equation model

```python
class EquationElement(Element):
    type: Literal[ElementType.EQUATION]
    latex: str | None            # ưu tiên số 1
    mathml: str | None           # nếu PDF có structure tag
    display: bool = True
    numbered: bool = False
    number: str | None           # "(3.7)"
    image_asset_id: str | None   # fallback: crop ảnh gốc
    source_glyphs: str | None    # chuỗi glyph gốc, để debug
```

Thứ tự ưu tiên khi render lại:

```
latex có sẵn (từ font-level extraction hoặc recognizer)
  -> render lại bằng math typesetter        [tốt nhất: chọn được font, scale được]
latex không có nhưng có crop ảnh
  -> chèn lại ảnh crop gốc                  [an toàn: pixel-perfect với bản gốc]
không có gì
  -> giữ nguyên vùng gốc không đụng vào     [Degraded, ghi vào report]
```

Nhánh 2 (chèn lại crop ảnh) là **giải pháp mặc định thực dụng cho MVP**: nó không đẹp bằng
render lại LaTeX nhưng **không bao giờ sai**, vì công thức chính là ảnh của công thức gốc.
Nhiều pipeline thất bại vì cố render LaTeX từ nhận dạng không hoàn hảo và tạo ra công thức **sai**
— với tài liệu khoa học, công thức sai tệ hơn công thức xấu rất nhiều.

**Bất biến tuyệt đối:** `EquationElement.latex` và `InlineMath.latex` **không bao giờ**
được đưa vào prompt dịch. Chúng đi qua placeholder registry. Xem [06](06-translation.md).

---

## 6. Layout hints — cầu nối tới renderer

```python
class LayoutHints(BaseModel):
    """Thông tin hình học gốc mà renderer dùng để tái tạo."""
    lines: list[LineBox]          # bbox từng dòng gốc
    line_height: float            # leading đo được
    indent_first: float           # thụt đầu dòng
    align: Alignment
    is_justified: bool
    baseline_grid: float | None
    column_index: int             # thuộc cột nào
    space_below: float            # whitespace trống ngay dưới -> ngân sách giãn nở
```

`space_below` là field nhỏ nhưng quan trọng nhất cho rendering: nó cho layout engine biết
**đoạn này có bao nhiêu chỗ để nở ra** trước khi đụng đoạn kế tiếp. Đo một lần lúc parse,
dùng lại nhiều lần lúc fit. Xem [07](07-rendering.md).

---

## 7. Logical layer — academic hierarchy

```python
class LogicalType(StrEnum):
    DOCUMENT = "document"
    TITLE = "title"
    AUTHOR_BLOCK = "author_block"
    ABSTRACT = "abstract"
    KEYWORDS = "keywords"
    SECTION = "section"          # level 1..6
    PARAGRAPH_GROUP = "paragraph_group"
    FIGURE_BLOCK = "figure_block"    # figure + caption
    TABLE_BLOCK = "table_block"      # table + caption
    EQUATION_BLOCK = "equation_block"
    REFERENCES = "references"
    APPENDIX = "appendix"
    FOOTNOTES = "footnotes"
```

Cây mục tiêu cho academic paper (đúng như `problem.md` §7):

```
DOCUMENT
├── TITLE
├── AUTHOR_BLOCK
├── ABSTRACT
├── KEYWORDS
├── SECTION (level=1, "1 Introduction")
│   ├── PARAGRAPH_GROUP -> [p1_par_3, p1_par_4]
│   └── SECTION (level=2, "1.1 Motivation")
│       └── PARAGRAPH_GROUP
├── FIGURE_BLOCK -> [p3_fig_1, p3_cap_1]
├── TABLE_BLOCK  -> [p4_tbl_1, p4_cap_2]
├── REFERENCES   -> [p9_ref_1 ... p9_ref_42]
└── APPENDIX
```

### Thuật toán dựng cây

```python
def build_logical_tree(elements: list[Element], prof: DocumentProfile) -> LogicalNode:
    ordered = sorted(elements, key=lambda e: e.reading_order)
    root = LogicalNode(type=DOCUMENT)

    # Giai đoạn 1: front matter — chỉ tìm trong trang 1
    front = detect_front_matter(ordered)     # title/authors/abstract/keywords
    root.children.extend(front.nodes)

    # Giai đoạn 2: section stack theo heading level
    stack = [root]
    for el in ordered[front.consumed:]:
        if el.type is ElementType.HEADING:
            lvl = heading_level(el)          # từ numbering + font size
            while len(stack) > 1 and stack[-1].level >= lvl:
                stack.pop()
            node = LogicalNode(type=SECTION, level=lvl, element_refs=[el.id])
            stack[-1].children.append(node)
            stack.append(node)
        elif el.type is ElementType.FIGURE:
            stack[-1].children.append(figure_block(el, find_caption(el, ordered)))
        elif el.type is ElementType.TABLE:
            stack[-1].children.append(table_block(el, find_caption(el, ordered)))
        else:
            attach_to_paragraph_group(stack[-1], el)

    # Giai đoạn 3: references / appendix nhận diện theo heading text
    promote_special_sections(root)
    return root
```

### `heading_level` — kết hợp 3 tín hiệu

```python
def heading_level(el: TextElement) -> int:
    text = plain_text(el)
    # 1. Numbering là tín hiệu mạnh nhất: "3.2.1" -> level 3
    if m := re.match(r"^(\d+(?:\.\d+)*)\s+\S", text):
        return min(m.group(1).count(".") + 1, 6)
    # 2. Appendix: "A", "A.1", "Appendix B"
    if m := re.match(r"^(?:Appendix\s+)?([A-Z](?:\.\d+)*)\s+\S", text):
        return min(m.group(1).count(".") + 1, 6)
    # 3. Font size rank: gom các size heading, xếp hạng giảm dần
    return el.style.size_rank + 1
```

Numbering trước font size vì font size không đáng tin: nhiều template dùng cùng cỡ chữ
cho `\section` và `\subsection`, chỉ khác đậm/nhạt hoặc khoảng cách trên.

### Caption anchoring

```python
def find_caption(target: Element, ordered: list[Element]) -> Element | None:
    prefix = r"^(Figure|Fig\.?|Table|TABLE|Algorithm|Listing)\s*\d+" 
    cands = [e for e in ordered
             if e.type is ElementType.CAPTION
             and e.page == target.page
             and horizontal_overlap(e.bbox, target.bbox) > 0.5]
    if not cands:
        return None
    # LaTeX: caption của FIGURE ở DƯỚI, caption của TABLE ở TRÊN
    prefer_below = target.type is ElementType.FIGURE
    key = (lambda c: (c.bbox.y0 - target.bbox.y1)) if prefer_below \
          else (lambda c: (target.bbox.y0 - c.bbox.y1))
    valid = [c for c in cands if key(c) >= -2.0]
    return min(valid, key=key, default=None)
```

Quy ước "figure caption ở dưới, table caption ở trên" là quy ước LaTeX chuẩn —
đây là một ví dụ nữa về việc `latex_origin` từ [01](01-classification.md) trực tiếp
cải thiện độ chính xác downstream.

---

## 8. Ví dụ IR thật (rút gọn)

```json
{
  "ir_version": "1.0",
  "meta": {"source_filename": "attention.pdf", "n_pages": 11, "lang_detected": "en"},
  "profile": {"primary": "academic_pdf", "latex_origin": 0.94, "n_columns": 1,
              "has_equations": true, "has_tables": true},
  "pages": [
    {"number": 3, "size": {"w": 612, "h": 792}, "rotation": 0,
     "page_class": "text", "margins": {"l": 108, "r": 108, "t": 72, "b": 72},
     "columns": [{"index": 0, "bbox": [108, 72, 504, 720]}],
     "element_ids": ["p3_head_2", "p3_par_12", "p3_eq_1", "p3_par_13"]}
  ],
  "elements": {
    "p3_par_12": {
      "id": "p3_par_12",
      "type": "paragraph",
      "page": 3,
      "bbox": [108.0, 180.4, 504.0, 250.1],
      "reading_order": 12,
      "parent_id": "sec_3_1",
      "content": [
        {"kind": "text", "text": "The model computes "},
        {"kind": "math", "latex": "D = \\{d_1,\\dots,d_M\\}", "display": false,
         "bbox": [214.2, 181.0, 288.7, 192.3], "confidence": 0.91},
        {"kind": "text", "text": " using "},
        {"kind": "text", "text": "RAG", "style": {"bold": true}},
        {"kind": "citation", "keys": ["ref_12"], "raw": "[12]"},
        {"kind": "text", "text": "."}
      ],
      "style": {"font_family": "NimbusRomNo9L-Regu", "size": 10.0,
                "line_height": 12.0, "align": "justify"},
      "layout_hints": {
        "lines": [[108.0, 180.4, 504.0, 192.4], [108.0, 192.4, 504.0, 204.4]],
        "line_height": 12.0, "indent_first": 15.0, "is_justified": true,
        "column_index": 0, "space_below": 6.2
      },
      "confidence": 0.98,
      "source_ref": {"tier": "native", "parser": "pymupdf", "version": "1.24.9",
                     "page_block_ids": [4]},
      "issues": []
    }
  },
  "logical_root": {
    "type": "document",
    "children": [
      {"type": "title", "element_refs": ["p1_title_0"]},
      {"type": "abstract", "element_refs": ["p1_par_2"]},
      {"type": "section", "level": 1, "element_refs": ["p1_head_0"], "children": [
        {"type": "section", "level": 2, "element_refs": ["p3_head_2"], "children": [
          {"type": "paragraph_group", "element_refs": ["p3_par_12", "p3_par_13"]}
        ]}
      ]}
    ]
  },
  "assets": {
    "fig_p3_0": {"kind": "image", "uri": "s3://.../assets/fig_p3_0.png",
                 "width": 1200, "height": 800}
  },
  "issues": []
}
```

---

## 9. Versioning & migration

```python
IR_VERSION = "1.0"
```

`ir.json` được lưu vĩnh viễn trong object storage và là input cho mọi lần re-render.
Vì vậy phải có migration path:

- Bump **minor** khi thêm field optional → reader cũ vẫn đọc được.
- Bump **major** khi đổi ngữ nghĩa field → viết migrator `ir_1_0_to_2_0.py`.
- `DocumentIR.model_validate` reject version major khác → không bao giờ đọc nhầm.

Test bắt buộc: round-trip `DocumentIR → json → DocumentIR` phải bằng nhau bit-đối-bit
(dùng `model_dump(mode="json")` và so sánh). Đây là test rẻ nhất bắt được lỗi schema drift.
