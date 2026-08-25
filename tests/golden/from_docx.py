"""Trích nhãn tham chiếu từ DOCX, rồi chấm Document IR theo nhãn đó.

Ý tưởng: DOCX do một công cụ PDF->Word thương mại sinh ra đã mang sẵn cấu trúc
ngữ nghĩa — heading có cấp, bảng có lưới. Dùng nó làm nhãn thì có ngay tập
tham chiếu lớn hơn và rẻ hơn nhiều so với gắn nhãn tay 8 file như docs/11 dự
kiến, mà KHÔNG đưa phụ thuộc thương mại nào vào sản phẩm: nhãn chỉ dùng lúc đo.

Lưu ý khi đọc điểm số: nhãn KHÔNG phải chân lý. Trên bài NIPS 2017, DOCX tham
chiếu bỏ số mục khỏi tiêu đề ("Introduction" thay vì "1 Introduction"), gán
nhầm hai dòng tác giả thành Heading2, và bỏ sót một bảng. Chênh lệch vì vậy cần
đọc kèm nội dung, không đọc như tỉ số thắng thua.

Dùng:
    python tests/golden/from_docx.py tham_chieu.docx ir.json
"""

from __future__ import annotations

import json
import re
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

_LEADING_NUMBER = re.compile(r"^\s*(?:\d+(?:\.\d+)*|[A-Z](?:\.\d+)*)\.?\s+")


@dataclass
class TableLabel:
    n_rows: int
    n_cols: int
    first_row: list[str] = field(default_factory=list)


@dataclass
class DocxLabels:
    title: str | None = None
    headings: list[tuple[int, str]] = field(default_factory=list)
    tables: list[TableLabel] = field(default_factory=list)
    n_paragraphs: int = 0
    n_chars: int = 0


def _ptext(el) -> str:
    return "".join(t.text or "" for t in el.iter(f"{W}t")).strip()


def extract_labels(docx_path: str | Path) -> DocxLabels:
    root = ET.fromstring(zipfile.ZipFile(docx_path).read("word/document.xml"))
    out = DocxLabels()

    for p in root.iter(f"{W}p"):
        st = p.find(f"./{W}pPr/{W}pStyle")
        style = (st.get(f"{W}val") if st is not None else "") or ""
        text = _ptext(p)
        out.n_paragraphs += 1
        out.n_chars += len(text)
        if not text:
            continue
        low = style.lower()
        if low == "title":
            out.title = out.title or text
        elif low.startswith("heading"):
            m = re.search(r"(\d)", low)
            out.headings.append((int(m.group(1)) if m else 1, text))

    for tbl in root.iter(f"{W}tbl"):
        rows = list(tbl.iter(f"{W}tr"))
        if not rows:
            continue
        n_cols = max(len(list(r.iter(f"{W}tc"))) for r in rows)
        out.tables.append(
            TableLabel(
                n_rows=len(rows),
                n_cols=n_cols,
                first_row=[_ptext(c) for c in rows[0].iter(f"{W}tc")],
            )
        )
    return out


# --------------------------------------------------------------------------- #
# Chấm điểm
# --------------------------------------------------------------------------- #


def _norm_heading(text: str) -> str:
    """Bỏ số mục và chuẩn hoá khoảng trắng để so được hai quy ước khác nhau.

    Cần bước này vì DOCX tham chiếu bỏ số mục còn IR thì giữ — so thô sẽ cho
    0% trùng khớp dù cả hai đều đúng.
    """
    return re.sub(r"\s+", " ", _LEADING_NUMBER.sub("", text)).strip().lower()


def score_ir(ir: dict, labels: DocxLabels) -> dict:
    elements = list(ir.get("elements", {}).values())

    ir_headings = [
        (e.get("level") or 1, e.get("_text", "") or _ir_text(e))
        for e in elements
        if e.get("type") == "heading"
    ]
    ir_tables = [e for e in elements if e.get("type") == "table"]

    gold = {_norm_heading(t) for _, t in labels.headings}
    got = {_norm_heading(t) for _, t in ir_headings}
    inter = gold & got

    precision = len(inter) / len(got) if got else 0.0
    recall = len(inter) / len(gold) if gold else 0.0
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0

    # Bảng: ghép theo số hàng gần nhất rồi so kích thước
    gold_tbl = sorted((t.n_rows, t.n_cols) for t in labels.tables)
    got_tbl = sorted((t.get("n_rows", 0), t.get("n_cols", 0)) for t in ir_tables)

    return {
        "heading_gold": len(gold),
        "heading_ir": len(got),
        "heading_precision": round(precision, 3),
        "heading_recall": round(recall, 3),
        "heading_f1": round(f1, 3),
        "heading_missing": sorted(gold - got)[:8],
        "heading_extra": sorted(got - gold)[:8],
        "tables_gold": gold_tbl,
        "tables_ir": got_tbl,
        "chars_gold": labels.n_chars,
        "chars_ir": sum(len(_ir_text(e)) for e in elements),
    }


def _inline_text(content) -> str:
    parts = []
    for run in content or []:
        kind = run.get("kind")
        if kind in ("text", "code", "link"):
            parts.append(run.get("text", ""))
        elif kind == "math":
            parts.append(run.get("latex") or run.get("source_glyphs") or "")
        elif kind in ("citation", "cross_ref"):
            parts.append(run.get("raw", ""))
    return "".join(parts)


def _ir_text(el: dict) -> str:
    """Toàn bộ chữ của một element, KỂ CẢ chữ không nằm trong `content`.

    Bảng giữ chữ trong `cells` và công thức giữ trong `source_glyphs`/`latex`.
    Chỉ đọc `content` sẽ bỏ sót cả hai — trên bài NIPS 2017, hai bảng chiếm gần
    7% số từ, đủ để một phép đo độ đầy đủ báo mất chữ ở chỗ không hề mất.
    """
    parts = [_inline_text(el.get("content"))]

    for cell in el.get("cells", []) or []:
        parts.append(" " + _inline_text(cell.get("content")))

    if el.get("type") == "equation":
        parts.append(" " + (el.get("latex") or el.get("source_glyphs") or ""))

    return "".join(parts)


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    labels = extract_labels(argv[1])
    ir = json.loads(Path(argv[2]).read_text(encoding="utf-8"))
    report = score_ir(ir, labels)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
