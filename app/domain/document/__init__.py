"""Quy tắc nghiệp vụ thuần: classification, academic hierarchy, quality score.

Thuần Python + Pydantic. Không I/O.
"""

from .classifier import classify_to_profile
from .inspector import InspectionReport, PageInspection, inspect, inspect_page

__all__ = [
    "InspectionReport",
    "PageInspection",
    "classify_to_profile",
    "inspect",
    "inspect_page",
]
