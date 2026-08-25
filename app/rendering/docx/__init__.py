"""Xuất Document IR ra DOCX.

Đây là phần thưởng của việc coi IR là abstraction trung tâm (docs/12 §3): khi
tài liệu đã được hiểu thành cấu trúc — heading có cấp, bảng có lưới, caption
gắn với hình — thì sinh ra DOCX chỉ là ánh xạ, không phải phân tích lại.

Khác biệt căn bản so với đường PDF:

    PDF renderer   giữ NỀN trang gốc, đặt text vào đúng toạ độ  -> giống bản gốc
    DOCX exporter  bỏ toạ độ, xuất theo dòng chảy                -> tương đương bản gốc

DOCX cố ý KHÔNG mang bbox: Word là định dạng dòng chảy, ép toạ độ tuyệt đối vào
sẽ tạo ra tài liệu không sửa được. Ai cần giữ layout thì dùng đường PDF.
"""

from .exporter import DocxExporter, export_docx

__all__ = ["DocxExporter", "export_docx"]
