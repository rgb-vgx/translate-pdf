"""Chấm điểm chất lượng cho một PDF thật, KHÔNG qua bước dịch.

Dùng chung bởi test baseline và script cập nhật baseline, nên hai bên không thể
trôi khỏi nhau — nếu chúng đo bằng hai đường khác nhau thì baseline không còn
nghĩa gì.

Bỏ bước dịch có chủ đích: nó cần LLM (chậm, tốn tiền, và KHÔNG tất định), trong
khi thứ baseline này bảo vệ là chất lượng của khâu HIỂU TÀI LIỆU và BỐ CỤC — hai
khâu tất định hoàn toàn. Dịch cùng một tài liệu hai lần cho hai kết quả khác
nhau; đọc và dàn trang thì không.
"""

from __future__ import annotations

from pathlib import Path

import pymupdf

from app.domain.document.classifier import classify_to_profile
from app.domain.document.inspector import inspect
from app.domain.ports import RenderConfig
from app.parsers.builder import build_ir
from app.parsers.pdf.extractor import PyMuPDFExtractor, PyMuPDFPageSource
from app.parsers.pdf.tables import find_table_regions
from app.rendering.engine import ColumnFlowLayoutEngine
from app.rendering.fonts import resolve_font
from app.validation import (
    DeterministicScorer,
    PreRenderValidator,
    TranslationQaValidator,
)


def _glyph_check(style, text):
    return resolve_font(style, text, lang="vi").issues


def score_pdf(pdf_path: str | Path):
    """Trả về (QualityScore, issues, DocumentIR, LayoutPlan)."""
    pdf_path = Path(pdf_path)
    doc = pymupdf.open(pdf_path)
    try:
        source = PyMuPDFPageSource(doc)
        extractor = PyMuPDFExtractor()
        raw_pages = [extractor.extract(source, i) for i in range(source.page_count())]
        profile, _primary = classify_to_profile(inspect(raw_pages))
        table_regions = {i: find_table_regions(doc[i]) for i in range(source.page_count())}
        ir = build_ir(
            raw_pages,
            source_filename=pdf_path.name,
            profile=profile,
            table_regions=table_regions,
        )
    finally:
        doc.close()

    cfg = RenderConfig()
    plan = ColumnFlowLayoutEngine().plan(ir, cfg)

    # Không có bản dịch nên src và tgt là cùng một IR. Mọi check vẫn có nghĩa
    # trừ những check so hai bên với nhau — chúng chỉ trả về "không có lỗi",
    # điều đó đúng: chưa dịch thì chưa có lỗi dịch nào để tìm.
    issues = list(ir.issues)
    issues += TranslationQaValidator().validate(ir, ir)
    issues += PreRenderValidator(glyph_check=_glyph_check).validate(ir, ir, plan, cfg)

    score = DeterministicScorer(measured_glyphs=True).score(ir, ir, issues)
    return score, issues, ir, plan
