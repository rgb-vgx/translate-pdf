"""PDF -> Word, không qua bước dịch.

    PDF -> RawExtraction -> Inspect/Classify -> Document IR -> DOCX

Đây là toàn bộ nửa đầu của pipeline dịch, dừng lại ở IR rồi xuất Word. Dùng
chung mọi thứ với đường dịch — cùng extractor, cùng bộ dựng IR, cùng bộ dò bảng
và hình. Chỉ khác ở đuôi: xuất DOCX thay vì dịch rồi render PDF.

Nhờ vậy mọi cải thiện ở khâu hiểu tài liệu có lợi cho cả hai đường, và chất
lượng pdf2word là thước đo trực tiếp cho chất lượng IR.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf

from app.domain.document.classifier import classify_to_profile
from app.domain.document.inspector import inspect
from app.domain.ir.enums import ElementType, Severity
from app.domain.ir.models import DocumentIR, Issue
from app.parsers.builder import build_ir
from app.parsers.pdf.extractor import PyMuPDFExtractor, PyMuPDFPageSource
from app.parsers.pdf.tables import find_table_regions
from app.rendering.docx import DocxExporter


@dataclass
class Pdf2WordResult:
    input_pdf: str
    output_docx: str
    ir_path: str | None
    pages: int
    elements: int
    type_counts: dict[str, int]
    assets: int
    seconds: float
    classification: str
    issues: list[Issue] = field(default_factory=list)

    @property
    def summary(self) -> str:
        kinds = ", ".join(f"{k}={v}" for k, v in sorted(self.type_counts.items()))
        return (
            f"{self.pages} trang, {self.elements} element ({kinds}), "
            f"{self.assets} hình, {len(self.issues)} cảnh báo, {self.seconds:.1f}s"
        )


def convert(
    input_pdf: str | Path,
    output_docx: str | Path | None = None,
    *,
    asset_dir: str | Path | None = None,
    save_ir: bool = False,
    progress=None,
) -> Pdf2WordResult:
    """Chuyển một PDF thành DOCX.

    Args:
        asset_dir: nơi ghi hình trích ra. Mặc định cạnh file DOCX. Không có thư
            mục này thì hình KHÔNG nhúng được — DOCX chỉ còn chỗ trống có tên.
        save_ir: ghi kèm Document IR dạng JSON. Rẻ và rất đáng: render lại từ IR
            nhanh hơn chạy lại cả pipeline hàng chục lần.
    """
    t0 = time.time()
    src_path = Path(input_pdf)
    out_path = Path(output_docx) if output_docx else src_path.with_suffix(".docx")
    assets = Path(asset_dir) if asset_dir else out_path.parent / f"{out_path.stem}_assets"

    say = progress or (lambda _m: None)

    doc = pymupdf.open(src_path)
    try:
        source = PyMuPDFPageSource(doc)
        extractor = PyMuPDFExtractor(asset_dir=assets)

        say(f"Đọc {source.page_count()} trang...")
        raw_pages = [extractor.extract(source, i) for i in range(source.page_count())]

        say("Phân loại tài liệu...")
        report = inspect(raw_pages)
        profile, primary = classify_to_profile(report)

        say("Dò bảng...")
        table_regions = {i: find_table_regions(doc[i]) for i in range(source.page_count())}

        say("Dựng Document IR...")
        ir = build_ir(
            raw_pages,
            source_filename=src_path.name,
            profile=profile,
            table_regions=table_regions,
        )

        say("Xuất DOCX...")
        exporter = DocxExporter()
        exporter.export(ir, out_path)
    finally:
        doc.close()

    ir_path = None
    if save_ir:
        ir_path = str(out_path.with_suffix(".ir.json"))
        Path(ir_path).write_text(
            json.dumps(ir.model_dump(mode="json"), ensure_ascii=False), encoding="utf-8"
        )

    counts: dict[str, int] = {}
    for el in ir.elements.values():
        counts[el.type.value] = counts.get(el.type.value, 0) + 1

    issues = [
        *extractor.asset_issues,
        *exporter.issues,
        *[i for i in ir.issues if i.severity is not Severity.INFO],
    ]

    return Pdf2WordResult(
        input_pdf=str(src_path),
        output_docx=str(out_path),
        ir_path=ir_path,
        pages=len(ir.pages),
        elements=len(ir.elements),
        type_counts=counts,
        assets=len(ir.assets),
        seconds=time.time() - t0,
        classification=primary.value,
        issues=issues,
    )


def convert_ir(ir: DocumentIR, output_docx: str | Path) -> Path:
    """Xuất DOCX từ một IR đã có sẵn (ví dụ IR đã dịch).

    Tách riêng để render lại không phải parse lại PDF.
    """
    return DocxExporter().export(ir, output_docx)
