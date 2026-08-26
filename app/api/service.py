"""HTTP tối thiểu cho PDF -> Word: MỘT endpoint.

    POST /convert   multipart "file" -> lưu PDF vào đĩa, trả về DOCX
    GET  /healthz   kiểm tra sống
    GET  /          form upload để thử bằng trình duyệt

Cả PDF nhận được lẫn DOCX sinh ra đều được GIỮ LẠI trên đĩa, không xoá sau
response. Đó là điểm khác so với một API chuyển đổi thông thường, và là thứ cần
khi đang thử: mở thư mục ra là thấy đúng cặp vào/ra của từng lần chạy, đối chiếu
được mà không phải chạy lại.

Cố tình làm ĐỒNG BỘ. Mỗi request giữ một thread suốt thời gian xử lý (~20 giây
cho tài liệu 21 trang), nên nó đủ để thử và demo chứ chưa đủ cho nhiều người
dùng cùng lúc. Muốn qua ngưỡng đó thì tách "nhận việc" khỏi "làm việc" bằng hàng
đợi (docs/10-production.md §2) — và đó là lý do hàm chuyển đổi được TIÊM VÀO chứ
không import thẳng: khi ấy chỉ đổi thứ được tiêm, route không phải viết lại.

Việc tiêm cũng giữ nguyên ranh giới kiến trúc: theo contract trong pyproject,
`app.api` nằm DƯỚI `app.workers`, nên module này không được phép import worker.
Chỗ ráp nối nằm ở app/asgi.py — tầng composition root.

PDF là đầu vào KHÔNG TIN CẬY (docs/10 §4.1). Mọi chốt ở đây đều xuất phát từ đó:
đọc theo từng khối để chặn được kích thước trước khi hết RAM, kiểm chữ ký file
thay vì tin phần mở rộng, và không bao giờ dùng tên file người dùng gửi lên làm
đường dẫn.
"""

from __future__ import annotations

import os
import re
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Protocol

# Import ở cấp module, KHÔNG trong hàm. FastAPI đọc annotation của route để dựng
# schema; với `from __future__ import annotations` chúng là chuỗi, và chuỗi
# "UploadFile" chỉ tra được nếu tên đó có trong namespace của module. Đặt import
# trong hàm thì mọi route nhận file đều chết lúc đăng ký.
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse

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

DEFAULT_STORAGE_DIR = Path("tests/output_translated")
STORAGE_DIR_ENV = "PDF2WORD_STORAGE_DIR"

DOCX_MEDIA_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)

_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")

_STROKE_LETTERS = str.maketrans({
    "Đ": "D", "đ": "d",   # Đ đ — tiếng Việt
    "Ø": "O", "ø": "o",   # Ø ø
    "Ł": "L", "ł": "l",   # Ł ł
    "Æ": "AE", "æ": "ae",
    "Ð": "D", "ð": "d",   # Ð ð
    "Þ": "TH", "þ": "th",
    "ß": "ss",
})
"""Chữ cái có NÉT GẠCH XUYÊN, phải thay bằng tay trước khi chuẩn hoá.

NFKD tách được dấu phụ TỔ HỢP (ê -> e + ^) nhưng nét gạch là một phần của chính
glyph, không tách ra được. Với tiếng Việt, Đ/đ là chữ DUY NHẤT rơi vào diện này
— và nó biến mất hoàn toàn: "Điều lệ" ra "ieu le", mất luôn chữ đầu của từ đầu
tiên trong tên file."""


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
    stem = stem.translate(_STROKE_LETTERS)
    stem = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    stem = _UNSAFE_NAME.sub("_", stem).strip("._-")
    return (stem or fallback)[:80]


def looks_like_pdf(head: bytes) -> bool:
    """Kiểm CHỮ KÝ file, không tin phần mở rộng và cũng không tin content-type —
    cả hai đều do client tự khai."""
    return PDF_MAGIC in head[:MAGIC_SEARCH_WINDOW]


def storage_dir_from_env() -> Path:
    return Path(os.environ.get(STORAGE_DIR_ENV) or DEFAULT_STORAGE_DIR)


def run_stem(original_name: str, now: datetime | None = None) -> str:
    """Tên chung cho cặp file của MỘT lần chạy: "<thời điểm>-<mã>_<tên gốc>".

    Thời gian đứng trước để thư mục tự sắp theo thứ tự chạy.

    Mã ngẫu nhiên là BẮT BUỘC, không phải trang trí: mốc thời gian chỉ tới giây,
    nên hai lần upload trong cùng một giây sẽ trùng tên và lần sau âm thầm xoá
    kết quả lần trước — đúng thứ mình đang muốn giữ lại để đối chiếu. Chuyện này
    không hiếm: chính test chống ghi đè đã rơi vào đúng một giây ngay lần chạy
    đầu tiên.
    """
    ts = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return f"{ts}-{uuid.uuid4().hex[:4]}_{ascii_filename(original_name)}"


def create_app(
    convert_fn: ConvertFn,
    *,
    storage_dir: Path | str | None = None,
    max_upload_bytes: int = MAX_UPLOAD_BYTES,
    max_pages: int = MAX_PAGES,
):
    """Dựng ứng dụng FastAPI quanh một hàm chuyển đổi được tiêm vào.

    `convert_fn` nhận (đường dẫn PDF, đường dẫn DOCX, max_pages=...) và trả về
    một ConversionResult.

    `storage_dir` là nơi giữ cả PDF nhận được lẫn DOCX sinh ra. Mặc định lấy từ
    biến môi trường PDF2WORD_STORAGE_DIR, rồi mới tới tests/output_translated.
    """
    store = Path(storage_dir) if storage_dir else storage_dir_from_env()
    store.mkdir(parents=True, exist_ok=True)

    app = FastAPI(
        title="PDF → Word",
        description="Upload PDF, nhận về DOCX. KHÔNG dịch.",
        version="0.1.0",
    )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return _INDEX_HTML.format(
            max_mb=max_upload_bytes // (1024 * 1024),
            max_pages=max_pages,
            storage=store,
        )

    # `def` chứ KHÔNG phải `async def`: việc chuyển đổi là CPU-bound và chạy hàng
    # chục giây. Trong `async def` nó sẽ khoá event loop và làm chết cả những
    # request chỉ gọi /healthz. Với `def`, FastAPI tự đẩy sang threadpool.
    @app.post("/convert")
    def convert_endpoint(file: UploadFile = File(...)):
        stem = run_stem(file.filename or "")
        src = store / f"{stem}.pdf"
        out = store / f"{stem}.docx"

        _save_upload(file, src, max_upload_bytes)
        try:
            result = convert_fn(src, out, max_pages=max_pages)
        except Exception as exc:  # noqa: BLE001
            # PDF nhận được vẫn GIỮ LẠI khi chuyển đổi hỏng — đó chính là lúc
            # cần nó nhất để tìm nguyên nhân.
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
                "X-Saved-Pdf": src.name,
                "X-Saved-Docx": out.name,
            },
        )

    app.state.storage_dir = store
    return app


def _save_upload(file, dest: Path, max_bytes: int) -> None:
    """Ghi upload ra đĩa theo từng khối, chặn kích thước NGAY KHI vượt.

    Đọc hết vào bộ nhớ rồi mới kiểm tra thì một request đủ lớn đã đủ giết tiến
    trình — chốt kích thước khi đó chỉ còn là trang trí.

    File bị từ chối thì xoá đi: giữ lại rác không phải PDF chỉ làm thư mục lưu
    trữ khó đọc, mà dễ đọc lại đúng là lý do duy nhất nó tồn tại.
    """
    total = 0
    head = b""
    try:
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
    except Exception:
        dest.unlink(missing_ok=True)
        raise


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
 body{{font-family:system-ui,sans-serif;max-width:36rem;margin:4rem auto;padding:0 1rem}}
 form{{border:1px solid #ccc;border-radius:8px;padding:1.5rem}}
 button{{margin-top:1rem;padding:.5rem 1.2rem;font-size:1rem}}
 small{{color:#666}} code{{background:#f4f4f4;padding:.1rem .3rem;border-radius:3px}}
</style>
<h1>PDF → Word</h1>
<form action="/convert" method="post" enctype="multipart/form-data">
  <input type="file" name="file" accept="application/pdf,.pdf" required>
  <button type="submit">Chuyển đổi</button>
  <p><small>Tối đa {max_mb}MB, {max_pages} trang. Không dịch — chỉ chuyển định dạng.<br>
  Cả PDF gửi lên và DOCX sinh ra đều được lưu tại <code>{storage}</code></small></p>
</form>
"""
