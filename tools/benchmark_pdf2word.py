"""Đo chất lượng PDF -> Word trên toàn bộ corpus, có đối chứng.

Chạy:
    python tools/benchmark_pdf2word.py                  # tests/input/
    python tools/benchmark_pdf2word.py --corpus DIR
    python tools/benchmark_pdf2word.py --json out.json  # để so hai lần chạy

Mỗi PDF được chuyển sang DOCX rồi chấm theo ba trục.

ĐỘ ĐẦY ĐỦ, tách làm HAI phép đo chứ không gộp một:

    pdf → ir      chữ có được ĐỌC RA không     (extractor, builder)
    ir  → docx    chữ đọc được có GHI RA không (exporter)

Gộp lại thành một con số thì biết có lỗi mà không biết sửa ở đâu — và hai bước
này hỏng theo hai kiểu hoàn toàn khác nhau. Không cần nhãn nào cho trục này,
chỉ cần chính file PDF; theo P6, mất chữ là lỗi nặng nhất mà cũng im lặng nhất.

CẤU TRÚC: heading và bảng, chấm theo nhãn trích từ file DOCX cùng tên do một
công cụ thương mại sinh ra (xem tests/golden/from_docx.py).

HÌNH: đếm ảnh nhúng thật trong file ra.

Cột "ref" là chính bản DOCX tham chiếu chấm bằng đúng thước đo đó. Nó KHÔNG
phải chân lý: nó giữ running header (ta cố tình bỏ), có chỗ nhân đôi bảng, và
nuốt số mục khỏi tiêu đề. Vượt nó ở một cột không tự động là tốt hơn.

Vì sao là script chứ không phải test: nó chạy hàng chục giây mỗi tài liệu và
sinh ra SỐ ĐO chứ không phải kết luận đạt/trượt. Ngưỡng cứng nằm ở
tests/test_pdf2word.py; chỗ này để nhìn xu hướng khi chỉnh tham số.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.golden.from_docx import _ir_text, extract_labels, score_ir  # noqa: E402

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

_WORD = re.compile(r"[0-9A-Za-zÀ-ỹ]+")

_SOFT_HYPHEN_BREAK = re.compile(
    "(?<=[A-Za-zÀ-ỹ])[-‐­]\\s*\n\\s*(?=[a-zà-ỹ])"
)

#: Element cố tình KHÔNG đưa vào Word — Word tự quản lý header/footer và số
#: trang. Phải trừ ra khi đo, nếu không việc làm đúng lại bị tính là mất chữ:
#: một tài liệu 16 trang có running header tự trừ mình gần 10%.
_SKIPPED_IN_DOCX = frozenset({"header", "footer", "page_number", "unknown"})

DEFAULT_CORPUS = Path(__file__).resolve().parents[1] / "tests" / "input"


def words(text: str) -> Counter:
    """Túi từ, chữ thường. So theo túi chứ không theo thứ tự.

    Thứ tự đọc đã có thước đo riêng; trộn hai thứ vào một con số làm cả hai
    thành vô nghĩa.

    Nối lại từ bị ngắt dòng bằng gạch nối TRƯỚC khi tách từ. Không có bước này,
    việc nối "assis-\\ntance" thành "assistance" — một việc đúng — lại bị tính
    là mất hai từ và thừa một từ.
    """
    return Counter(w.lower() for w in _WORD.findall(_SOFT_HYPHEN_BREAK.sub("", text)))


def coverage(source: Counter, produced: Counter) -> float:
    """Tỉ lệ từ của bản gốc còn lại trong bản sinh ra, tính cả số lần lặp."""
    total = sum(source.values())
    if not total:
        return 1.0
    kept = sum(min(n, produced.get(w, 0)) for w, n in source.items())
    return kept / total


def docx_text(path: str | Path) -> str:
    root = ET.fromstring(zipfile.ZipFile(path).read("word/document.xml"))
    return "\n".join(
        "".join(t.text or "" for t in p.iter(f"{W}t")) for p in root.iter(f"{W}p")
    )


def docx_figures(path: str | Path) -> int:
    """Số ảnh NHÚNG THẬT, đếm theo file trong word/media/.

    Không đếm <a:blip>: Word gộp các tham chiếu đến cùng một ảnh, nên số tham
    chiếu lớn hơn số ảnh thật và làm bản tham chiếu trông giàu hình hơn thực tế.
    """
    with zipfile.ZipFile(path) as z:
        return sum(1 for n in z.namelist() if n.startswith("word/media/"))


def docx_tables(path: str | Path) -> list[tuple[int, int]]:
    root = ET.fromstring(zipfile.ZipFile(path).read("word/document.xml"))
    out = []
    for tbl in root.iter(f"{W}tbl"):
        rows = list(tbl.iter(f"{W}tr"))
        if rows:
            out.append((len(rows), max(len(list(r.iter(f"{W}tc"))) for r in rows)))
    return sorted(out)


def pdf_text(path: str | Path) -> str:
    import pymupdf

    doc = pymupdf.open(path)
    try:
        return "\n".join(page.get_text() for page in doc)
    finally:
        doc.close()


def run_one(pdf: Path, out_dir: Path) -> dict:
    from app.workers.pdf2word import convert

    res = convert(pdf, out_dir / f"{pdf.stem}.docx", save_ir=True)
    ir = json.loads(Path(res.ir_path or "").read_text(encoding="utf-8"))
    elements = ir["elements"]

    src = words(pdf_text(pdf))
    in_ir = words(" ".join(_ir_text(e) for e in elements.values()))

    # Chữ nung sẵn trong ảnh hình vector nằm trong IR nhưng KHÔNG in lại vào
    # Word — in lại thì vừa trùng vừa rời rạc. Trừ ra như header.
    embedded = {
        eid for e in elements.values() for eid in (e.get("embedded_text_ids") or [])
    }
    expected = words(
        " ".join(
            _ir_text(e)
            for eid, e in elements.items()
            if e.get("type") not in _SKIPPED_IN_DOCX and eid not in embedded
        )
    )

    row: dict = {
        "doc": pdf.stem,
        "pages": res.pages,
        "elements": res.elements,
        "seconds": round(res.seconds, 1),
        "issues": len(res.issues),
        "pdf_to_ir": round(coverage(src, in_ir), 4),
        "ir_to_docx": round(coverage(expected, words(docx_text(res.output_docx))), 4),
        "figures": docx_figures(res.output_docx),
        "tables": docx_tables(res.output_docx),
    }

    ref = pdf.with_suffix(".docx")
    if ref.is_file():
        row["ref_coverage"] = round(coverage(src, words(docx_text(ref))), 4)
        row["ref_figures"] = docx_figures(ref)
        row["ref_tables"] = docx_tables(ref)
        score = score_ir(ir, extract_labels(ref))
        row.update(
            heading_f1=score["heading_f1"],
            heading_precision=score["heading_precision"],
            heading_recall=score["heading_recall"],
            heading_missing=score["heading_missing"],
            heading_extra=score["heading_extra"],
        )
    return row


def _fmt_pct(x) -> str:
    return f"{x * 100:5.1f}%" if isinstance(x, (int, float)) else "    —"


def report(rows: list[dict]) -> None:
    print()
    print(f"{'tài liệu':<34} {'pdf→ir':>7} {'ir→docx':>8} {'(ref)':>7} "
          f"{'hình':>5} {'(ref)':>6} {'bảng':>5} {'(ref)':>6} "
          f"{'headF1':>7} {'c.báo':>6} {'giây':>6}")
    print("-" * 110)
    for r in rows:
        print(
            f"{r['doc'][:33]:<34} "
            f"{_fmt_pct(r['pdf_to_ir']):>7} {_fmt_pct(r['ir_to_docx']):>8} "
            f"{_fmt_pct(r.get('ref_coverage')):>7} "
            f"{r['figures']:>5} {r.get('ref_figures', '—'):>6} "
            f"{len(r['tables']):>5} {len(r.get('ref_tables', [])):>6} "
            f"{r.get('heading_f1', 0):>7.2f} {r['issues']:>6} {r['seconds']:>6.1f}"
        )

    n = len(rows)
    f1 = [r["heading_f1"] for r in rows if "heading_f1" in r]
    print("-" * 110)
    print(f"{'TRUNG BÌNH':<34} "
          f"{_fmt_pct(sum(r['pdf_to_ir'] for r in rows) / n):>7} "
          f"{_fmt_pct(sum(r['ir_to_docx'] for r in rows) / n):>8}"
          f"{'':>7}{'':>5}{'':>6}{'':>5}{'':>6}  "
          f"{(sum(f1) / len(f1) if f1 else 0):>6.2f}")
    print()
    print("  Cột (ref) là bản DOCX thương mại chấm bằng cùng thước đo. Nó GIỮ")
    print("  running header nên phủ từ của nó tính cả phần ta cố tình bỏ —")
    print("  đọc như mốc tham chiếu, không đọc như tỉ số thắng thua.")

    for r in rows:
        gaps = []
        if r.get("heading_missing"):
            gaps.append(f"thiếu heading: {r['heading_missing'][:4]}")
        if r.get("heading_extra"):
            gaps.append(f"thừa heading: {r['heading_extra'][:4]}")
        if r["pdf_to_ir"] < 0.99:
            gaps.append(f"pdf→ir chỉ {r['pdf_to_ir'] * 100:.1f}%")
        if r["ir_to_docx"] < 0.999:
            gaps.append(f"ir→docx {r['ir_to_docx'] * 100:.2f}% — exporter làm rơi chữ")
        if gaps:
            print(f"\n  {r['doc'][:60]}")
            for g in gaps:
                print(f"    - {g}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    ap.add_argument("--out", type=Path, help="thư mục ghi DOCX (mặc định: tests/_bench)")
    ap.add_argument("--json", type=Path, help="ghi số đo ra JSON để so hai lần chạy")
    args = ap.parse_args(argv)

    pdfs = sorted(args.corpus.glob("*.pdf"))
    if not pdfs:
        print(f"Không có PDF nào trong {args.corpus}")
        return 2

    out_dir = args.out or (args.corpus.parent / "_bench")
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = []
    for pdf in pdfs:
        print(f"  {pdf.name} ...", flush=True)
        rows.append(run_one(pdf, out_dir))

    report(rows)
    if args.json:
        args.json.write_text(
            json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"\nĐã ghi: {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
