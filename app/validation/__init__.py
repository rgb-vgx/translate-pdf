"""Kiểm tra và chấm điểm. KHÔNG được sửa nội dung.

Ba tầng: pre-render (trên LayoutPlan), post-render deterministic (round-trip
re-extraction, ngưỡng tài liệu), và visual/VLM chỉ cho trang đã bị gắn cờ.
Xem docs/08-validation.md.

Hai tầng đầu TẤT ĐỊNH: không GPU, không network, chạy được ở mọi lần build. Tầng
VLM là tuỳ chọn và đắt — nó bổ sung chứ không thay thế.

Mọi validator cần đọc lại PDF đều nhận `Reparse` qua hàm tạo. Đó là cách module
này giữ đúng contract kiến trúc (không import `app.parsers`, module cùng tầng)
và cũng là cách test dựng dữ liệu bằng tay mà không cần PDF thật.
"""

from .post_render import PostRenderValidator
from .pre_render import PreRenderValidator
from .reparse import ExtractedText, Reparse, ReparsedDoc, ReparsedPage, pymupdf_reparse
from .report import has_blocking, render_report, report_dict
from .roundtrip import RoundtripValidator
from .scoring import BLOCKING, DeterministicScorer
from .translation_qa import TranslationQaValidator
from .vlm_review import VlmReviewer

__all__ = [
    "BLOCKING",
    "DeterministicScorer",
    "ExtractedText",
    "PostRenderValidator",
    "PreRenderValidator",
    "Reparse",
    "ReparsedDoc",
    "ReparsedPage",
    "RoundtripValidator",
    "TranslationQaValidator",
    "VlmReviewer",
    "has_blocking",
    "pymupdf_reparse",
    "render_report",
    "report_dict",
]
