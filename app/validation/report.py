"""Report cho người dùng. docs/08-validation.md §5.5.

Nguyên tắc sản phẩm của docs/08 §5.4: **luôn cho tải file** kèm report trung
thực. Giữ file lại không giúp ai; nói rõ trang nào có vấn đề thì có.

Hai đầu ra từ cùng một `QualityScore`:
  - `render_report()` — text tiếng Việt cho CLI
  - `report_dict()`   — JSON ghi cạnh file đầu ra, để so giữa các lần chạy
"""

from __future__ import annotations

from collections import Counter
from typing import Sequence

from app.domain.ir.enums import IssueCode, Severity
from app.domain.ir.models import Issue
from app.domain.ports import QualityScore

_VERDICT_VI: dict[str, str] = {
    "good": "TỐT — giao được ngay",
    "acceptable_with_warnings": "DÙNG ĐƯỢC — có cảnh báo, xem các trang yếu",
    "retry_recommended": "NÊN CHẠY LẠI — các trang yếu cần tier cao hơn",
    "needs_review": "CẦN NGƯỜI XEM — vẫn tải được file, nhưng đừng giao thẳng",
}

_COMPONENT_VI: dict[str, str] = {
    "structural": "Hiểu tài liệu",
    "translation": "Dịch",
    "layout": "Bố cục",
    "completeness": "Toàn vẹn",
    "rendering": "Vẽ ra",
}

#: Tên tiếng Việt cho tín hiệu chưa đo — report nói rõ THIẾU GÌ chứ không chỉ
#: liệt kê định danh nội bộ.
_SIGNAL_VI: dict[str, str] = {
    "semantic_similarity": "tương đồng ngữ nghĩa (cần LaBSE/COMET, chưa nối)",
    "graphic_fidelity_ssim": "độ trung thực hình ảnh (cần SSIM, chưa nối)",
    "position_iou_vs_original": "độ lệch vị trí so với bản gốc (chưa nối)",
    "glyph_coverage": "phủ glyph của font (không tiêm glyph_check)",
    "font_scale": "hệ số co chữ đã áp dụng (renderer chưa báo về)",
    "retry_rate": "tỉ lệ dịch lại (translator chưa báo về)",
    "reading_order_confidence": "độ tin cậy thứ tự đọc (IR không có trang nào)",
}


def report_dict(score: QualityScore, issues: Sequence[Issue]) -> dict:
    counts = Counter(i.code.value for i in issues)
    return {
        "verdict": score.verdict,
        "overall": round(score.overall, 4),
        "components": {
            name: round(getattr(score, name), 4) for name in _COMPONENT_VI
        },
        "worst_pages": score.worst_pages,
        "per_page": {str(p): round(v, 4) for p, v in sorted(score.per_page.items())},
        "not_measured": score.not_measured,
        "n_issues": len(issues),
        "issues_by_code": dict(counts.most_common()),
        "blocking": [
            {
                "code": i.code.value,
                "page": i.page,
                "element_id": i.element_id,
                "message": i.message,
            }
            for i in score.blocking_issues[:50]
        ],
    }


def render_report(score: QualityScore, issues: Sequence[Issue], *, width: int = 66) -> str:
    """Tóm tắt cho terminal. Nói được ba điều: bao nhiêu điểm, hỏng ở đâu, vì gì."""
    lines: list[str] = []
    rule = "─" * width

    lines.append(rule)
    lines.append(f"CHẤT LƯỢNG: {score.overall:.3f}  —  {_VERDICT_VI.get(score.verdict, score.verdict)}")
    lines.append(rule)

    for name, label in _COMPONENT_VI.items():
        value = getattr(score, name)
        lines.append(f"  {label:<16} {value:.3f}  {_bar(value)}")

    if score.not_measured:
        lines.append("")
        lines.append("  Chưa đo (trọng số đã chia lại, KHÔNG mặc định là đạt):")
        for sig in score.not_measured:
            lines.append(f"    · {_SIGNAL_VI.get(sig, sig)}")

    if score.blocking_issues:
        lines.append("")
        lines.append(f"  ⛔ {len(score.blocking_issues)} lỗi chặn giao:")
        for i in score.blocking_issues[:5]:
            where = f"trang {i.page}" if i.page is not None else "toàn tài liệu"
            lines.append(f"    · [{i.code.value}] {where}: {_trim(i.message, width - 12)}")
        if len(score.blocking_issues) > 5:
            lines.append(f"    · … còn {len(score.blocking_issues) - 5} lỗi nữa")

    if score.worst_pages:
        lines.append("")
        pages = ", ".join(f"{p} ({score.per_page[p]:.2f})" for p in score.worst_pages)
        lines.append(f"  Trang yếu nhất: {pages}")

    counts = Counter(i.code for i in issues)
    if counts:
        lines.append("")
        lines.append(f"  {len(issues)} vấn đề, nhiều nhất:")
        for code, n in counts.most_common(5):
            lines.append(f"    {n:>4}×  {code.value}")

    lines.append(rule)
    return "\n".join(lines)


def _bar(value: float, width: int = 20) -> str:
    filled = int(round(max(0.0, min(1.0, value)) * width))
    return "█" * filled + "░" * (width - filled)


def _trim(text: str, limit: int) -> str:
    text = text.replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def has_blocking(issues: Sequence[Issue]) -> bool:
    from app.validation.scoring import BLOCKING

    return any(i.code in BLOCKING and i.severity is Severity.ERROR for i in issues)


__all__ = ["report_dict", "render_report", "has_blocking", "IssueCode"]
