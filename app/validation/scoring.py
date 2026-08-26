"""Document Quality Score — tất định, không GPU, không network. docs/08 §5.

Năm thành phần, tổng hợp bằng TRUNG BÌNH NHÂN có trọng số. Vì sao không phải
trung bình cộng: một tài liệu dịch hoàn hảo nhưng mất ba trang không phải "điểm
0.8" — nó hỏng. Trung bình cộng che giấu thất bại thảm hoạ ở một chiều; trung
bình nhân thì không.

Nguyên tắc thứ hai, quan trọng không kém: **tín hiệu chưa đo được thì không
được gán 1.0**. Gán 1.0 cho thứ chưa đo là bịa ra điểm đẹp, và điểm đẹp giả còn
tệ hơn không có điểm — nó khiến người ta thôi kiểm tra. Ở đây tín hiệu thiếu bị
loại khỏi phép trung bình và trọng số được chia lại cho phần còn đo được, tên
của nó đi vào `QualityScore.not_measured` để report nói thẳng ra.

(Cùng bài toán, docling giải bằng `np.nan` + `np.nanmean` trong
`PageConfidenceScores`. Cơ chế tương đương; ở đây giữ danh sách tên vì report
cần nói ĐƯỢC là thiếu cái gì, chứ không chỉ lặng lẽ bỏ qua.)
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

from app.domain.ir.enums import ElementType, IssueCode, ParserTier, Severity
from app.domain.ir.models import DocumentIR, Issue
from app.domain.ports import QualityScore

#: Lỗi khiến tài liệu KHÔNG được giao bất kể điểm số. docs/08 §5.3.
BLOCKING: frozenset[IssueCode] = frozenset(
    {
        IssueCode.ELEMENT_MISSING_IN_OUTPUT,
        IssueCode.PLACEHOLDER_LOST,
        IssueCode.FONT_GLYPH_MISSING,
    }
)

#: Trọng số của năm thành phần trong trung bình nhân. docs/08 §5.3.
COMPONENT_WEIGHTS: dict[str, float] = {
    "structural": 0.20,
    "translation": 0.25,
    "layout": 0.20,
    "completeness": 0.25,
    "rendering": 0.10,
}

#: Mức leo thang theo tier, dùng cho structural. Native = không leo thang.
_ESCALATION_LEVEL: dict[ParserTier, float] = {
    ParserTier.NATIVE: 0.0,
    ParserTier.INSPECTOR: 0.0,
    ParserTier.LAYOUT: 0.10,
    ParserTier.SPECIALIST: 0.20,
    ParserTier.OCR: 0.25,
    ParserTier.VLM: 0.30,
    ParserTier.SYNTHETIC: 0.15,
}

_TEXT_LIKE = frozenset(
    {
        ElementType.TITLE,
        ElementType.ABSTRACT,
        ElementType.HEADING,
        ElementType.PARAGRAPH,
        ElementType.LIST_ITEM,
        ElementType.CAPTION,
        ElementType.FOOTNOTE,
        ElementType.REFERENCE_ENTRY,
        ElementType.QUOTE,
    }
)


@dataclass(frozen=True)
class Signal:
    """Một tín hiệu vào của thành phần điểm. `value=None` nghĩa là CHƯA ĐO."""

    name: str
    value: float | None
    weight: float


def weighted_mean(signals: Sequence[Signal]) -> tuple[float, list[str]]:
    """Trung bình có trọng số, bỏ qua tín hiệu chưa đo và chia lại trọng số.

    Trả về (điểm, tên các tín hiệu chưa đo). Nếu không đo được gì thì trả 1.0 —
    nhưng kèm theo TOÀN BỘ tên vào `not_measured`, nên điểm 1.0 đó không bao giờ
    đứng một mình mà không có lời giải thích đi kèm.
    """
    missing = [s.name for s in signals if s.value is None]
    present = [s for s in signals if s.value is not None]
    total = sum(s.weight for s in present)
    if total <= 0:
        return 1.0, missing
    score = sum(_clamp(s.value) * s.weight for s in present) / total  # type: ignore[arg-type]
    return _clamp(score), missing


def geometric_overall(parts: dict[str, float]) -> float:
    """Trung bình nhân có trọng số: một thành phần gần 0 kéo tổng về 0."""
    acc = 0.0
    for name, weight in COMPONENT_WEIGHTS.items():
        acc += weight * math.log(max(parts.get(name, 1.0), 1e-6))
    return _clamp(math.exp(acc))


class DeterministicScorer:
    """Khớp Protocol `Scorer`. Mọi tín hiệu đều tính được trên CPU, không model.

    `extra` cho phép orchestrator bơm vào những tín hiệu chỉ nó biết — tỉ lệ
    retry của translator, font scale trung bình mà renderer đã áp dụng.
    """

    name = "deterministic"

    def __init__(self, *, measured_glyphs: bool = False):
        #: Pre-render có chạy kiểm glyph không. Nếu không, `glyph_fallback_rate`
        #: là chưa đo chứ không phải bằng 0.
        self.measured_glyphs = measured_glyphs

    def score(
        self,
        src: DocumentIR,
        tgt: DocumentIR,
        issues: Sequence[Issue],
        *,
        extra: dict[str, float] | None = None,
    ) -> QualityScore:
        extra = extra or {}
        issues = list(issues)
        by_code = _count_by_code(issues)
        not_measured: list[str] = []

        structural, missed = self._structural(tgt, issues)
        not_measured += missed
        translation, missed = self._translation(src, tgt, by_code, extra)
        not_measured += missed
        layout, missed = self._layout(tgt, by_code, extra)
        not_measured += missed
        completeness = self._completeness(src, tgt, by_code)
        rendering, missed = self._rendering(tgt, by_code, extra)
        not_measured += missed

        parts = {
            "structural": structural,
            "translation": translation,
            "layout": layout,
            "completeness": completeness,
            "rendering": rendering,
        }
        overall = geometric_overall(parts)

        per_page = self._per_page(tgt, issues, overall)
        # Trang yếu nhất trước — đó là thứ người dùng cần mở ra xem đầu tiên.
        worst = sorted(per_page, key=lambda p: (per_page[p], p))[:5]

        return QualityScore(
            **parts,
            overall=overall,
            per_page=per_page,
            worst_pages=[p for p in worst if per_page[p] < 0.90],
            blocking_issues=[i for i in issues if i.code in BLOCKING],
            not_measured=sorted(set(not_measured)),
        )

    # -- structural --------------------------------------------------------- #
    def _structural(self, ir: DocumentIR, issues: Sequence[Issue]):
        elements = list(ir.elements.values())
        n = len(elements)
        if n == 0:
            return 1.0, ["structural: tài liệu rỗng"]

        unknown = sum(1 for e in elements if e.type is ElementType.UNKNOWN)
        escalation = sum(
            _ESCALATION_LEVEL.get(e.source_ref.tier, 0.2) for e in elements
        ) / n
        warned = sum(1 for i in issues if i.severity in (Severity.WARNING, Severity.ERROR))

        ro_conf = (
            sum(p.reading_order_confidence for p in ir.pages) / len(ir.pages)
            if ir.pages
            else None
        )

        return weighted_mean(
            [
                Signal("element_confidence", sum(e.confidence for e in elements) / n, 0.30),
                Signal("reading_order_confidence", ro_conf, 0.25),
                Signal("known_element_ratio", 1.0 - unknown / n, 0.20),
                Signal("no_escalation", 1.0 - escalation, 0.15),
                Signal("issue_free_rate", 1.0 - min(1.0, warned / n), 0.10),
            ]
        )

    # -- translation -------------------------------------------------------- #
    def _translation(self, src: DocumentIR, tgt: DocumentIR, by_code, extra):
        units = max(1, sum(1 for e in tgt.elements.values() if e.type in _TEXT_LIKE))

        placeholder_broken = (
            by_code[IssueCode.PLACEHOLDER_LOST]
            + by_code[IssueCode.PLACEHOLDER_DUPLICATED]
            + by_code[IssueCode.PLACEHOLDER_MUTATED]
        )
        untranslated = (
            by_code[IssueCode.TRANSLATION_UNTRANSLATED] + by_code[IssueCode.TRANSLATION_FAILED]
        )
        length_anomaly = by_code[IssueCode.LENGTH_RATIO_ANOMALY]
        glossary = by_code[IssueCode.GLOSSARY_VIOLATION]

        return weighted_mean(
            [
                # Phải là 1.0. Placeholder hỏng nghĩa là công thức hoặc trích dẫn
                # đã bị model nuốt mất — không sửa được sau khi render.
                Signal("placeholder_integrity", 1.0 - min(1.0, placeholder_broken / units), 0.30),
                Signal("translated_ratio", 1.0 - min(1.0, untranslated / units), 0.20),
                Signal("length_ratio_health", 1.0 - min(1.0, length_anomaly / units), 0.15),
                Signal("glossary_adherence", 1.0 - min(1.0, glossary / units), 0.15),
                # LaBSE ~1.8GB / COMET-Kiwi ~2.3GB — chưa nối, xem docs/08 §3.3.
                Signal("semantic_similarity", None, 0.15),
                Signal("retry_rate", _inv(extra.get("retry_rate")), 0.05),
            ]
        )

    # -- layout ------------------------------------------------------------- #
    def _layout(self, tgt: DocumentIR, by_code, extra):
        placed = max(1, len(tgt.elements))
        collisions = by_code[IssueCode.TEXT_COLLISION]
        overflow = by_code[IssueCode.TEXT_OVERFLOW] + by_code[IssueCode.TABLE_OVERFLOW]
        column_violation = by_code[IssueCode.COLUMN_AMBIGUOUS]

        return weighted_mean(
            [
                Signal("no_overlap", 1.0 - min(1.0, collisions / placed), 0.30),
                Signal("no_overflow", 1.0 - min(1.0, overflow / placed), 0.25),
                # Cần so bbox bản dịch với bbox gốc từng khối — chỉ có nghĩa với
                # Strategy B/B+; chưa nối.
                Signal("position_iou_vs_original", None, 0.20),
                Signal("column_integrity", 1.0 - min(1.0, column_violation / placed), 0.15),
                # SSIM trên vùng non-text, docs/08 §4.1 — chưa nối.
                Signal("graphic_fidelity_ssim", None, 0.10),
            ]
        )

    # -- completeness ------------------------------------------------------- #
    def _completeness(self, src: DocumentIR, tgt: DocumentIR, by_code) -> float:
        """Dùng `min`, KHÔNG phải trung bình: mất mát là mất mát.

        Giữ 100% text không bù được cho việc mất 100% figure. Trung bình cộng ở
        đây sẽ cho một tài liệu rụng hết hình điểm 0.8 — con số đó nói dối.
        """
        src_n = max(1, len(src.elements))
        retentions = [_clamp(len(tgt.elements) / src_n)]

        missing = by_code[IssueCode.ELEMENT_MISSING_IN_OUTPUT]
        retentions.append(_clamp(1.0 - missing / src_n))

        for etype in (ElementType.FIGURE, ElementType.TABLE, ElementType.EQUATION):
            n_src = sum(1 for e in src.elements.values() if e.type is etype)
            if n_src == 0:
                continue
            n_tgt = sum(1 for e in tgt.elements.values() if e.type is etype)
            retentions.append(_clamp(n_tgt / n_src))

        if by_code[IssueCode.FIGURE_NOT_EMBEDDED]:
            retentions.append(0.0)

        src_chars = _chars(src)
        if src_chars:
            # Bản dịch tiếng Việt dài hơn bản tiếng Anh, nên tỉ lệ > 1 là bình
            # thường; chỉ phạt khi NGẮN đi.
            retentions.append(_clamp(min(1.0, _chars(tgt) / src_chars)))

        return min(retentions)

    # -- rendering ---------------------------------------------------------- #
    def _rendering(self, tgt: DocumentIR, by_code, extra):
        n = max(1, len(tgt.elements))
        n_pages = max(1, len(tgt.pages))

        glyph_missing = by_code[IssueCode.FONT_GLYPH_MISSING]
        glyph_signal = (
            1.0 - min(1.0, glyph_missing / n) if self.measured_glyphs else None
        )

        extra_pages = by_code[IssueCode.CONTENT_PUSHED_TO_NEW_PAGE]
        clipped = by_code[IssueCode.ROUNDTRIP_MISMATCH]

        return weighted_mean(
            [
                Signal("glyph_coverage", glyph_signal, 0.30),
                Signal("font_scale", extra.get("mean_font_scale"), 0.25),
                Signal("no_extra_pages", 1.0 - min(1.0, extra_pages / n_pages), 0.20),
                Signal("no_clipped_text", 1.0 - min(1.0, clipped / n), 0.15),
                Signal("no_tofu", glyph_signal, 0.10),
            ]
        )

    # -- điểm từng trang ---------------------------------------------------- #
    def _per_page(self, tgt: DocumentIR, issues: Sequence[Issue], overall: float):
        """Phạt trang theo lỗi rơi vào nó, lấy điểm tổng làm mốc.

        Trang không có lỗi nào vẫn không được 1.0: nó nằm trong một tài liệu có
        điểm `overall`, và những lỗi không gắn được vào trang cụ thể vẫn là lỗi
        của nó.
        """
        weights = {Severity.ERROR: 1.0, Severity.WARNING: 0.3, Severity.INFO: 0.0}
        penalty: dict[int, float] = {p.number: 0.0 for p in tgt.pages}
        for i in issues:
            if i.page is None or i.page not in penalty:
                continue
            penalty[i.page] += weights.get(i.severity, 0.0)

        # Phạt TIỆM CẬN chứ không tuyến tính. Với hệ số tuyến tính, chỉ bốn lỗi
        # là trang chạm đúng 0.00 — và mọi trang từ bốn lỗi trở lên đều bằng
        # nhau. Lúc đó `worst_pages` hoà nhau hàng loạt và mất luôn tác dụng duy
        # nhất của nó: nói cho người dùng biết mở trang nào ra xem TRƯỚC.
        #
        # 1/(1+p/3) không bao giờ chạm 0, nên thứ tự vẫn còn thông tin ở mọi mức
        # hỏng: 1 lỗi -> 0.75×, 4 lỗi -> 0.43×, 12 lỗi -> 0.20×.
        return {
            page: _clamp(overall / (1.0 + pen / 3.0)) for page, pen in penalty.items()
        }


# --------------------------------------------------------------------------- #


def _count_by_code(issues: Sequence[Issue]) -> dict[IssueCode, int]:
    counts: dict[IssueCode, int] = {code: 0 for code in IssueCode}
    for i in issues:
        counts[i.code] = counts.get(i.code, 0) + 1
    return counts


def _chars(ir: DocumentIR) -> int:
    return sum(len(getattr(e, "text", "") or "") for e in ir.elements.values())


def _clamp(v: float) -> float:
    return max(0.0, min(1.0, float(v)))


def _inv(v: float | None) -> float | None:
    return None if v is None else _clamp(1.0 - v)
