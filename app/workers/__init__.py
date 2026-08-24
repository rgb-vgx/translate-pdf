"""Điều phối: định nghĩa task, job state machine, checkpoint, retry.

Đây là tầng DUY NHẤT được phép biết tất cả các module khác. Nó chứa thứ tự
các bước, không chứa logic nghiệp vụ. Xem docs/10-production.md §2.
"""
