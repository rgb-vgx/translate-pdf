"""Cập nhật tests/golden/quality_baseline.json.

    python -m tests.golden.update_baseline

Chạy tay, KHÔNG tự động: baseline là thứ chặn thoái lui, nên nó chỉ được nâng
khi người ta đã nhìn con số mới và đồng ý rằng đó là cải thiện thật. Một
baseline tự cập nhật là một baseline không chặn được gì.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.golden.quality import score_pdf

ROOT = Path(__file__).resolve().parents[2]
INPUT_DIR = ROOT / "tests" / "input"
BASELINE = ROOT / "tests" / "golden" / "quality_baseline.json"


def main() -> None:
    out: dict[str, dict] = {}
    for pdf in sorted(INPUT_DIR.glob("*.pdf")):
        score, issues, ir, _plan = score_pdf(pdf)
        out[pdf.name] = {
            "overall": round(score.overall, 4),
            "structural": round(score.structural, 4),
            "layout": round(score.layout, 4),
            "completeness": round(score.completeness, 4),
            "rendering": round(score.rendering, 4),
            "n_elements": len(ir.elements),
            "n_pages": len(ir.pages),
            "n_issues": len(issues),
        }
        print(f"{pdf.name}: overall={score.overall:.4f} "
              f"elems={len(ir.elements)} issues={len(issues)}")

    BASELINE.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nĐã ghi {BASELINE}")


if __name__ == "__main__":
    main()
