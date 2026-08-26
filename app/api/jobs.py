"""Hàng đợi job cho HTTP layer — bản in-process.

    POST /jobs        -> 202, job_id       (trả về NGAY, không đợi xử lý)
    GET  /jobs/{id}   -> trạng thái
    GET  /jobs/{id}/result -> DOCX khi xong

Vì sao cần, dù đã có /convert đồng bộ: một tài liệu lớn mất hàng chục giây.
Trong luồng đồng bộ, thời gian đó nằm trong MỘT request HTTP — proxy hết giờ,
trình duyệt hết giờ, và người dùng không có cách nào biết còn bao lâu. Tách
"nhận việc" khỏi "làm việc" là cách duy nhất chữa cả ba.

BẢN NÀY CHẠY TRONG CHÍNH TIẾN TRÌNH WEB. Ba hệ quả phải nói thẳng, vì mỗi cái
đều là thứ người ta hay giả định là đã có:

  * job KHÔNG bền: khởi động lại tiến trình là mất sạch. Không có việc nào được
    làm lại.
  * không scale ra nhiều tiến trình: mỗi worker uvicorn có hàng đợi riêng, nên
    một job nộp ở tiến trình A không tra được ở tiến trình B.
  * kết quả nằm trên đĩa cục bộ, dọn theo TTL.

Đủ cho một máy, một tiến trình — tức là đúng bối cảnh thử nghiệm và nội bộ.
Muốn qua ngưỡng đó thì thay `JobRunner` bằng broker thật (dramatiq/Redis) và
`InMemoryJobStore` bằng bảng Postgres; phần route không đổi. Đó là lý do cả hai
được tách ra sau interface thay vì viết thẳng vào route.
"""

from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Protocol

MAX_WORKERS = 2
"""Số job chạy song song. Nhỏ có chủ đích: việc này ăn CPU liên tục, cho chạy
nhiều hơn số lõi chỉ làm MỌI job cùng chậm đi chứ không tăng thông lượng."""

MAX_PENDING = 32
"""Trần hàng đợi. Hàng đợi không giới hạn không phải là "chịu tải tốt" — nó chỉ
dời chỗ hỏng từ lúc nộp sang lúc hết RAM, và khi đó thì mất sạch."""

JOB_TTL_SECONDS = 3600.0
"""Giữ kết quả bao lâu. Có trần này thì đĩa mới không phình vô hạn — mỗi DOCX
có thể vài MB, và không ai quay lại tải thì cũng không ai xoá."""

MAX_STORED_JOBS = 200
"""Trần số job giữ lại, kể cả khi chưa hết TTL."""


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"

    @property
    def is_final(self) -> bool:
        return self in (JobStatus.DONE, JobStatus.FAILED)


@dataclass
class Job:
    id: str
    filename: str
    status: JobStatus = JobStatus.QUEUED
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    workdir: Path | None = None
    result_path: Path | None = None
    error: str | None = None
    error_status: int = 500
    """Mã HTTP tương ứng với lỗi — quyết định ở nơi biết lỗi, không phải ở route."""
    pages: int = 0
    elements: int = 0
    warnings: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        """Thân JSON trả cho client.

        Luôn có `status` và `job_id`; các trường khác chỉ xuất hiện khi đã có
        nghĩa. Trả về `pages: 0` khi còn đang chạy sẽ bị đọc nhầm thành "tài
        liệu rỗng".
        """
        out: dict[str, Any] = {"job_id": self.id, "status": self.status.value}
        if self.status is JobStatus.DONE:
            out |= {
                "pages": self.pages,
                "elements": self.elements,
                "warnings": self.warnings,
                "seconds": round(self.seconds, 1),
                "result_url": f"/jobs/{self.id}/result",
            }
        elif self.status is JobStatus.FAILED:
            out["error"] = self.error
        return out


class JobStore(Protocol):
    """Chỗ lưu trạng thái job. Đổi sang Postgres = thay đúng lớp này."""

    def add(self, job: Job) -> None: ...
    def get(self, job_id: str) -> Job | None: ...
    def prune(self, *, ttl: float, max_jobs: int) -> list[Job]: ...


class InMemoryJobStore:
    """Bản in-process. Mất hết khi khởi động lại — xem docstring module."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def add(self, job: Job) -> None:
        with self._lock:
            self._jobs[job.id] = job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def prune(self, *, ttl: float, max_jobs: int) -> list[Job]:
        """Bỏ job đã xong và quá hạn, trả về danh sách để bên gọi dọn file.

        KHÔNG tự xoá file ở đây: store chỉ biết trạng thái, không biết cách lưu
        trữ. Trộn hai việc đó vào nhau thì bản Postgres sau này sẽ phải biết về
        hệ thống file cục bộ.
        """
        now = time.time()
        with self._lock:
            expired = [
                j
                for j in self._jobs.values()
                if j.status.is_final and (now - (j.finished_at or j.created_at)) > ttl
            ]
            # Vượt trần thì bỏ thêm những job ĐÃ XONG cũ nhất. Job đang chạy
            # không bao giờ bị đụng tới.
            keep = len(self._jobs) - len(expired)
            if keep > max_jobs:
                done = sorted(
                    (
                        j
                        for j in self._jobs.values()
                        if j.status.is_final and j not in expired
                    ),
                    key=lambda j: j.finished_at or j.created_at,
                )
                expired += done[: keep - max_jobs]
            for j in expired:
                self._jobs.pop(j.id, None)
        return expired


class QueueFull(RuntimeError):
    """Hàng đợi đã đầy. Từ chối sớm còn hơn nhận rồi chết vì hết RAM."""


class JobRunner:
    """Nhận job, chạy trên thread pool có trần, cập nhật store.

    `convert_fn` được tiêm vào giống hệt route đồng bộ, vì cùng một lý do:
    tầng HTTP không được biết tầng worker (contract kiến trúc trong pyproject).
    """

    def __init__(
        self,
        convert_fn: Callable[..., Any],
        store: JobStore,
        *,
        max_workers: int = MAX_WORKERS,
        max_pending: int = MAX_PENDING,
        max_pages: int | None = None,
    ) -> None:
        self._convert = convert_fn
        self._store = store
        self._max_pending = max_pending
        self._max_pages = max_pages
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="job")
        self._pending = 0
        self._lock = threading.Lock()

    @property
    def pending(self) -> int:
        with self._lock:
            return self._pending

    def submit(self, job: Job, src: Path, out: Path) -> Job:
        with self._lock:
            if self._pending >= self._max_pending:
                raise QueueFull(f"đang có {self._pending} job chờ, trần là {self._max_pending}")
            self._pending += 1

        self._store.add(job)
        self._pool.submit(self._run, job, src, out)
        return job

    def _run(self, job: Job, src: Path, out: Path) -> None:
        job.status = JobStatus.RUNNING
        try:
            result = self._convert(src, out, max_pages=self._max_pages)
            job.pages = result.pages
            job.elements = result.elements
            job.warnings = len(result.issues)
            job.seconds = result.seconds
            job.result_path = out
            job.status = JobStatus.DONE
        except Exception as exc:  # noqa: BLE001 — lỗi của MỘT job không được giết worker
            job.error = str(exc)
            job.error_status = 422 if type(exc).__name__ == "TooManyPages" else 500
            job.status = JobStatus.FAILED
        finally:
            job.finished_at = time.time()
            with self._lock:
                self._pending -= 1

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


def new_job_id() -> str:
    """uuid4 chứ không phải số tăng dần: id đoán được cho phép người này tải
    kết quả của người kia."""
    return uuid.uuid4().hex
