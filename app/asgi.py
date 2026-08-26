"""Composition root cho HTTP service — chỗ DUY NHẤT ráp route với worker.

    uvicorn app.asgi:app --host 127.0.0.1 --port 8000

Tách khỏi app/api/service.py vì hai module có hai vai trò khác nhau, và ranh
giới đó được contract kiến trúc cưỡng chế: `app.api` là tầng HTTP thuần, nằm
DƯỚI `app.workers`, nên nó không được phép import worker. Module này ở tầng
điều phối (cùng bậc với app.cli) nên được phép biết cả hai và nối chúng lại.

Đổi lại bước 2 rất rẻ: thay `convert` bằng hàm đẩy job vào hàng đợi, sửa đúng
một dòng ở đây, route không đụng tới.
"""

from __future__ import annotations

from app.api.service import create_app
from app.workers.pdf2word import convert

app = create_app(convert)
