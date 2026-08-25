"""RetryPlanner — phân tích VLM findings và quyết định retry actions.

Input: list[Finding] từ VLM review (mỗi finding là dict với severity, type, page, description)
Output: list[RetryAction] — các hành động sẽ được AgentLoop áp dụng.

Chiến lược fix theo type:
  - overflow  → resize font → nếu vẫn overflow → fallback B→A
  - missing   → retranslate với prompt mạnh hơn
  - collision → resize font → nếu vẫn collision → retranslate shorter
  - font      → re_render với font override (notosans)
  - layout    → fallback B→A
  - blank     → re_render verify
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


@dataclass
class RetryAction:
    """Một hành động fix cụ thể."""

    action_type: Literal[
        "resize_font",        # giảm font size / leading
        "re_render",          # render lại trang với config mới
        "retranslate",        # dịch lại một số element
        "fallback_strategy",  # chuyển từ B → A
    ]
    scope: Literal["page", "element", "global"]
    target_ids: set[str] = field(default_factory=set)  # page numbers hoặc element IDs
    params: dict = field(default_factory=dict)


# Các lần retry có mức độ aggressive tăng dần
_OVERFLOW_STAGES = [
    {"font_scale": 0.92, "leading_scale": 0.90, "label": "overflow_stage_1"},
    {"font_scale": 0.85, "leading_scale": 0.85, "label": "overflow_stage_2"},
    {"font_scale": 0.78, "leading_scale": 0.80, "label": "overflow_stage_3"},
    {"fallback": "A", "label": "overflow_fallback_A"},
]

_MISSING_STAGES = [
    {"prompt_suffix": "Dịch ĐẦY ĐỦ, KHÔNG BỎ SÓT bất kỳ nội dung nào. Giữ nguyên độ dài.", "label": "missing_stage_1"},
    {"prompt_suffix": "CẢNH BÁO: Lần trước bạn đã bỏ sót nội dung. Lần này phải dịch TOÀN BỘ.", "label": "missing_stage_2"},
    {"wrap_with_marker": True, "label": "missing_stage_3_marker"},
]

_COLLISION_STAGES = [
    {"font_scale": 0.90, "label": "collision_stage_1"},
    {"font_scale": 0.82, "label": "collision_stage_2"},
    {"prompt_suffix": "Dịch NGẮN GỌN hơn, rút gọn câu.", "label": "collision_stage_3_shorten"},
    {"fallback": "A", "label": "collision_fallback_A"},
]

_FONT_STAGES = [
    {"font_override": "notosans", "label": "font_notosans"},
    {"font_override": "dejavu", "label": "font_dejavu"},
    {"font_override": "notoserif", "label": "font_notoserif"},
]

_LAYOUT_STAGES = [
    {"fallback": "A", "label": "layout_fallback_A"},
]

_BLANK_STAGES = [
    {"verify_empty": True, "label": "blank_verify"},
    {"re_render_force": True, "label": "blank_re_render"},
]


class RetryPlanner:
    """Phân tích VLM findings và sinh RetryActions."""

    def __init__(self, max_loops: int = 30):
        self.max_loops = max_loops

    def plan(
        self,
        findings: list[dict],
        loop_count: int,
        current_strategy: str,
        previous_actions: list[RetryAction] | None = None,
    ) -> list[RetryAction]:
        """Từ VLM findings, sinh retry actions.

        Args:
            findings: List finding từ VlmReviewer (mỗi item có 'severity', 'type', 'page', 'description')
            loop_count: Số thứ tự loop hiện tại (0-indexed)
            current_strategy: Strategy hiện tại ("A" hoặc "B")
            previous_actions: Các actions đã thực hiện ở loop trước (dùng để tránh lặp)

        Returns:
            List RetryAction rỗng = không cần retry (pass).
        """
        if not findings:
            return []

        # Gom findings theo type
        by_type: dict[str, list[dict]] = {}
        for f in findings:
            ftype = f.get("type", "unknown")
            by_type.setdefault(ftype, []).append(f)

        actions: list[RetryAction] = []
        previous_set = set()
        if previous_actions:
            for pa in previous_actions:
                previous_set.add(pa.action_type)

        # --- overflow ---
        overflow_findings = by_type.get("overflow", [])
        if overflow_findings:
            pages = sorted({f.get("page") for f in overflow_findings if "page" in f})
            stage_idx = min(loop_count, len(_OVERFLOW_STAGES) - 1)
            stage = _OVERFLOW_STAGES[stage_idx]

            if "fallback" in stage and current_strategy == "B":
                actions.append(RetryAction(
                    action_type="fallback_strategy",
                    scope="global",
                    target_ids=set(str(p) for p in pages),
                    params=stage,
                ))
            else:
                actions.append(RetryAction(
                    action_type="resize_font",
                    scope="page",
                    target_ids=set(str(p) for p in pages),
                    params=stage,
                ))

        # --- missing text ---
        missing_findings = by_type.get("missing", [])
        if missing_findings:
            # Cố gắng map page → element IDs từ description nếu có
            pages = sorted({f.get("page") for f in missing_findings if "page" in f})
            stage_idx = min(loop_count, len(_MISSING_STAGES) - 1)
            stage = _MISSING_STAGES[stage_idx]

            actions.append(RetryAction(
                action_type="retranslate",
                scope="page",
                target_ids=set(str(p) for p in pages),
                params=stage,
            ))

        # --- collision ---
        collision_findings = by_type.get("collision", [])
        if collision_findings:
            pages = sorted({f.get("page") for f in collision_findings if "page" in f})
            stage_idx = min(loop_count, len(_COLLISION_STAGES) - 1)
            stage = _COLLISION_STAGES[stage_idx]

            if "fallback" in stage and current_strategy == "B":
                actions.append(RetryAction(
                    action_type="fallback_strategy",
                    scope="global",
                    target_ids=set(str(p) for p in pages),
                    params=stage,
                ))
            else:
                actions.append(RetryAction(
                    action_type="resize_font",
                    scope="page",
                    target_ids=set(str(p) for p in pages),
                    params=stage,
                ))

        # --- font issue / tofu ---
        font_findings = by_type.get("font", [])
        if font_findings:
            pages = sorted({f.get("page") for f in font_findings if "page" in f})
            stage_idx = min(loop_count, len(_FONT_STAGES) - 1)
            stage = _FONT_STAGES[stage_idx]

            actions.append(RetryAction(
                action_type="re_render",
                scope="page",
                target_ids=set(str(p) for p in pages),
                params=stage,
            ))

        # --- layout broken ---
        layout_findings = by_type.get("layout", [])
        if layout_findings:
            if current_strategy == "B":
                actions.append(RetryAction(
                    action_type="fallback_strategy",
                    scope="global",
                    target_ids=set(),
                    params=_LAYOUT_STAGES[0],
                ))

        # --- blank page ---
        blank_findings = by_type.get("blank", [])
        if blank_findings:
            pages = sorted({f.get("page") for f in blank_findings if "page" in f})
            stage_idx = min(loop_count, len(_BLANK_STAGES) - 1)
            stage = _BLANK_STAGES[stage_idx]

            actions.append(RetryAction(
                action_type="re_render",
                scope="page",
                target_ids=set(str(p) for p in pages),
                params=stage,
            ))

        return actions

    def should_continue(self, actions: list[RetryAction], loop_count: int) -> bool:
        """Quyết định có nên tiếp tục loop không."""
        if not actions:
            return False  # không có lỗi → pass
        if loop_count >= self.max_loops - 1:
            return False  # đạt max loops
        return True

    def summarize_actions(self, actions: list[RetryAction]) -> str:
        """Tạo string tóm tắt actions để log."""
        if not actions:
            return "✅ Không có lỗi, pass"

        parts = []
        for a in actions:
            targets = ", ".join(sorted(a.target_ids)[:5])
            if len(a.target_ids) > 5:
                targets += f"... ({len(a.target_ids)} total)"
            label = a.params.get("label", a.action_type)
            parts.append(f"  [{a.action_type}] {label} → {a.scope}: {targets}")
        return "\n".join(parts)
