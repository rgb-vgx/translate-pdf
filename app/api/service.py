"""HTTP đồng bộ tối thiểu cho PDF -> Word.

    POST /convert           multipart "file" -> trả về DOCX ngay (đồng bộ)
    POST /jobs              multipart "file" -> 202 + job_id (bất đồng bộ)
    GET  /jobs/{id}         trạng thái job
    GET  /jobs/{id}/result  tải DOCX khi xong
    GET  /healthz           kiểm tra sống
    GET  /                  form upload để thử bằng trình duyệt

Hai luồng cùng tồn tại có chủ đích. `/convert` gọn cho file nhỏ và cho `curl`
một dòng; `/jobs` là thứ dùng được với tài liệu lớn, vì thời gian xử lý không
còn nằm trong một request HTTP. Xem app/api/jobs.py.

ĐÂY LÀ BƯỚC 1, cố tình làm đồng bộ. Giới hạn phải nói rõ ngay từ đầu: một tài
liệu 21 trang mất ~15 giây và ăn CPU liên tục, nên MỖI request đang giữ một
thread suốt thời gian đó. Đủ để thử và demo; không đủ cho nhiều người dùng cùng
lúc. Bước 2 (hàng đợi, xem docs/10-production.md §2) thay phần THÂN của route
chứ không phải viết lại — đó là lý do hàm chuyển đổi được TIÊM VÀO chứ không
import thẳng.

Việc tiêm cũng giữ nguyên ranh giới kiến trúc: theo contract trong pyproject,
`app.api` nằm DƯỚI `app.workers`, nên module này không được phép import worker.
Chỗ ráp nối nằm ở app/asgi.py — tầng composition root.

PDF là đầu vào KHÔNG TIN CẬY (docs/10 §4.1). Mọi chốt ở đây đều xuất phát từ đó:
đọc theo từng khối để chặn được kích thước trước khi hết RAM, kiểm chữ ký file
thay vì tin phần mở rộng, và không bao giờ dùng tên file người dùng gửi lên làm
đường dẫn.
"""

from __future__ import annotations

import re
import shutil
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Callable, Protocol

# Import ở cấp module, KHÔNG trong hàm. FastAPI đọc annotation của route để
# dựng schema; với `from __future__ import annotations` chúng là chuỗi, và
# chuỗi "UploadFile" chỉ tra được nếu tên đó có trong namespace của module.
# Đặt import trong hàm thì mọi route nhận file đều chết lúc đăng ký.
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.background import BackgroundTask

from app.api.jobs import (
    JOB_TTL_SECONDS,
    MAX_STORED_JOBS,
    InMemoryJobStore,
    Job,
    JobRunner,
    JobStatus,
    QueueFull,
    new_job_id,
)

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
"""Trần kích thước upload. Chặn theo từng khối đọc được, không đợi đọc hết."""

MAX_PAGES = 200
"""Trần số trang. Cần RIÊNG với trần kích thước: chi phí xử lý tỉ lệ với SỐ
TRANG, và một file 5MB có thể chứa hàng nghìn trang."""

UPLOAD_CHUNK_BYTES = 1 << 20

PDF_MAGIC = b"%PDF-"
MAGIC_SEARCH_WINDOW = 1024
"""Chữ ký "%PDF-" phải nằm trong 1024 byte đầu (theo đặc tả). Không neo ở đúng
vị trí 0 vì file thật hay có vài byte rác phía trước."""

DOCX_MEDIA_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)

_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class ConversionResult(Protocol):
    """Thứ mà hàm chuyển đổi trả về. Chỉ khai báo phần mà HTTP layer thật sự
    đọc, để nó không phụ thuộc vào kiểu cụ thể của tầng worker."""

    pages: int
    elements: int
    issues: list[Any]
    seconds: float


ConvertFn = Callable[..., ConversionResult]


def ascii_filename(name: str, fallback: str = "document") -> str:
    """Tên file AN TOÀN, chỉ ASCII, không có thành phần đường dẫn.

    Hai lý do, cả hai đều là lỗi thật nếu bỏ qua:

      - tên người dùng gửi lên có thể là "../../etc/passwd" hoặc "C:\\x.docx".
        Không bao giờ dùng nó để dựng đường dẫn ghi file.
      - header HTTP chỉ mang được latin-1. Tên tiếng Việt đặt thẳng vào
        Content-Disposition sẽ làm hỏng response.
    """
    stem = Path(name or "").name
    stem = Path(stem).stem or fallback
    stem = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    stem = _UNSAFE_NAME.sub("_", stem).strip("._-")
    return (stem or fallback)[:80]


def looks_like_pdf(head: bytes) -> bool:
    """Kiểm CHỮ KÝ file, không tin phần mở rộng và cũng không tin content-type —
    cả hai đều do client tự khai."""
    return PDF_MAGIC in head[:MAGIC_SEARCH_WINDOW]


def create_app(
    convert_fn: ConvertFn,
    *,
    max_upload_bytes: int = MAX_UPLOAD_BYTES,
    max_pages: int = MAX_PAGES,
    runner: JobRunner | None = None,
    store: InMemoryJobStore | None = None,
):
    """Dựng ứng dụng FastAPI quanh một hàm chuyển đổi được tiêm vào.

    `convert_fn` nhận (đường dẫn PDF, đường dẫn DOCX, max_pages=...) và trả về
    một ConversionResult.

    `runner`/`store` tiêm được để đổi sang broker và cơ sở dữ liệu thật mà
    không đụng route; mặc định là bản in-process (xem app/api/jobs.py).
    """
    store = store or InMemoryJobStore()
    runner = runner or JobRunner(convert_fn, store, max_pages=max_pages)

    app = FastAPI(
        title="PDF → Word",
        description="Chuyển PDF sang Word. KHÔNG dịch.",
        version="0.1.0",
    )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return _INDEX_HTML.format(
            max_mb=max_upload_bytes // (1024 * 1024), max_pages=max_pages
        )

    # `def` chứ KHÔNG phải `async def`: việc chuyển đổi là CPU-bound và chạy
    # hàng chục giây. Trong `async def` nó sẽ khoá event loop và làm chết cả
    # những request chỉ gọi /healthz. Với `def`, FastAPI tự đẩy sang threadpool.
    @app.post("/convert")
    def convert_endpoint(file: UploadFile = File(...)):
        workdir = Path(tempfile.mkdtemp(prefix="pdf2word-"))
        cleanup = BackgroundTask(shutil.rmtree, workdir, ignore_errors=True)

        try:
            src = workdir / "input.pdf"
            _save_upload(file, src, max_upload_bytes)

            stem = ascii_filename(file.filename or "", fallback="document")
            out = workdir / f"{stem}.docx"
            result = convert_fn(src, out, max_pages=max_pages)
        except HTTPException:
            shutil.rmtree(workdir, ignore_errors=True)
            raise
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(workdir, ignore_errors=True)
            raise _to_http_error(exc) from exc

        # Header chỉ ASCII. Số liệu tóm tắt để gọi từ script cũng đọc được mà
        # không phải mở file ra.
        return FileResponse(
            out,
            media_type=DOCX_MEDIA_TYPE,
            filename=out.name,
            headers={
                "X-Pages": str(result.pages),
                "X-Elements": str(result.elements),
                "X-Warnings": str(len(result.issues)),
                "X-Seconds": f"{result.seconds:.1f}",
            },
            background=cleanup,
        )

    # -- luồng bất đồng bộ ------------------------------------------------- #

    @app.post("/jobs", status_code=202)
    def submit_job(file: UploadFile = File(...)) -> JSONResponse:
        _sweep()

        workdir = Path(tempfile.mkdtemp(prefix="pdf2word-job-"))
        try:
            src = workdir / "input.pdf"
            _save_upload(file, src, max_upload_bytes)

            stem = ascii_filename(file.filename or "", fallback="document")
            job = Job(id=new_job_id(), filename=f"{stem}.docx", workdir=workdir)
            runner.submit(job, src, workdir / job.filename)
        except HTTPException:
            shutil.rmtree(workdir, ignore_errors=True)
            raise
        except QueueFull as exc:
            shutil.rmtree(workdir, ignore_errors=True)
            # 503 + Retry-After: nói cho client biết đây là quá tải TẠM THỜI và
            # thử lại là hợp lệ. 500 sẽ bị hiểu là hỏng hẳn.
            raise HTTPException(
                status_code=503, detail=str(exc), headers={"Retry-After": "10"}
            ) from exc
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(workdir, ignore_errors=True)
            raise _to_http_error(exc) from exc

        return JSONResponse(job.as_dict(), status_code=202)

    @app.get("/jobs/{job_id}")
    def job_status(job_id: str) -> JSONResponse:
        job = _require_job(job_id)
        # Job hỏng vẫn trả 200 kèm status="failed": bản thân việc TRA CỨU đã
        # thành công. Mã lỗi thật nằm ở /result, nơi client thật sự đòi kết quả.
        return JSONResponse(job.as_dict())

    @app.get("/jobs/{job_id}/result")
    def job_result(job_id: str):
        job = _require_job(job_id)
        if job.status is JobStatus.FAILED:
            raise HTTPException(status_code=job.error_status, detail=job.error or "")
        if job.status is not JobStatus.DONE or job.result_path is None:
            raise HTTPException(
                status_code=409,
                detail=f"Job chưa xong (status={job.status.value})",
                headers={"Retry-After": "5"},
            )
        return FileResponse(
            job.result_path,
            media_type=DOCX_MEDIA_TYPE,
            filename=job.filename,
            headers={
                "X-Pages": str(job.pages),
                "X-Elements": str(job.elements),
                "X-Warnings": str(job.warnings),
                "X-Seconds": f"{job.seconds:.1f}",
            },
        )

    def _require_job(job_id: str) -> Job:
        job = store.get(job_id)
        if job is None:
            # Không phân biệt "chưa từng tồn tại" với "đã hết hạn": phân biệt
            # cho phép dò xem id nào từng có thật.
            raise HTTPException(status_code=404, detail="Không có job này")
        return job

    def _sweep() -> None:
        """Dọn job hết hạn. Chạy khi nhận job mới — không cần thread nền riêng,
        và cũng không dọn khi hệ thống đang rảnh (lúc đó chẳng ai cần)."""
        for job in store.prune(ttl=JOB_TTL_SECONDS, max_jobs=MAX_STORED_JOBS):
            if job.workdir:
                shutil.rmtree(job.workdir, ignore_errors=True)

    @app.on_event("shutdown")
    def _stop() -> None:
        runner.shutdown()

    app.state.job_store = store
    app.state.job_runner = runner
    return app


def _save_upload(file, dest: Path, max_bytes: int) -> None:
    """Ghi upload ra đĩa theo từng khối, chặn kích thước NGAY KHI vượt.

    Đọc hết vào bộ nhớ rồi mới kiểm tra thì một request đủ lớn đã đủ giết tiến
    trình — chốt kích thước khi đó chỉ còn là trang trí.
    """
    total = 0
    head = b""
    with dest.open("wb") as fh:
        while True:
            chunk = file.file.read(UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"File vượt quá {max_bytes // (1024 * 1024)}MB",
                )
            if len(head) < MAGIC_SEARCH_WINDOW:
                head += chunk[: MAGIC_SEARCH_WINDOW - len(head)]
            fh.write(chunk)

    if total == 0:
        raise HTTPException(status_code=400, detail="File rỗng")
    if not looks_like_pdf(head):
        raise HTTPException(status_code=400, detail="Không phải file PDF")


def _to_http_error(exc: Exception):
    """Ánh xạ lỗi của tầng dưới sang mã HTTP.

    Nhận diện theo TÊN LỚP chứ không import từ app.workers: HTTP layer nằm dưới
    tầng điều phối trong contract kiến trúc, nên nó không được biết tầng đó.
    """
    if type(exc).__name__ == "TooManyPages":
        return HTTPException(status_code=422, detail=str(exc))
    return HTTPException(status_code=500, detail=f"Chuyển đổi thất bại: {exc}")


_INDEX_HTML = """<!doctype html>
<html lang="vi"><meta charset="utf-8">
<title>PDF → Word</title>
<style>
 body{{font-family:system-ui,sans-serif;max-width:34rem;margin:4rem auto;padding:0 1rem}}
 form{{border:1px solid #ccc;border-radius:8px;padding:1.5rem}}
 button{{margin-top:1rem;padding:.5rem 1.2rem;font-size:1rem}}
 small{{color:#666}}
</style>
<h1>PDF → Word</h1>
<form action="/convert" method="post" enctype="multipart/form-data">
  <input type="file" name="file" accept="application/pdf,.pdf" required>
  <button type="submit">Chuyển đổi</button>
  <p><small>Tối đa {max_mb}MB, {max_pages} trang. Không dịch — chỉ chuyển định dạng.</small></p>
</form>
"""
