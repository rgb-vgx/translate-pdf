"""HTTP layer: route, xác thực, nhận upload, trả trạng thái/SSE.

KHÔNG xử lý PDF và KHÔNG gọi model — mọi việc nặng đi qua job queue.
DTO của API (api/schemas.py) tách riêng khỏi domain/ir/models.py để IR tiến hoá
được mà không phá vỡ hợp đồng API công khai. Xem docs/10-production.md §5.
"""
