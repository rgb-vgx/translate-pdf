"""Kiểm tra và chấm điểm. KHÔNG được sửa nội dung.

Ba tầng: pre-render (trên LayoutPlan), post-render deterministic (round-trip
re-extraction, SSIM), và visual/VLM chỉ cho trang đã bị gắn cờ.
Xem docs/08-validation.md.
"""

from .vlm_review import VlmReviewer
