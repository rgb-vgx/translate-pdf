"""Test cho HTTP layer.

Tầng này nhận đầu vào từ NGƯỜI LẠ, nên phần lớn test ở đây là về việc từ chối
cho đúng, không phải về đường đi thành công. Mọi chốt đều tương ứng với một
cách gây hại cụ thể (docs/10 §4.1):

  * file khổng lồ            -> hết RAM
  * file không phải PDF      -> đẩy rác vào parser
  * tên file "../../x"       -> ghi ra ngoài thư mục tạm
  * tên file tiếng Việt      -> hỏng header HTTP (header chỉ mang latin-1)
  * PDF hàng nghìn trang     -> chiếm CPU vô hạn

Hàm chuyển đổi được TIÊM VÀO nên phần lớn test chạy với một hàm giả, nhanh và
không cần PDF thật. Có một test chạy end-to-end trên PDF thật để chốt rằng dây
nối giữa hai tầng là thật.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

pytest.importorskip("fastapi", reason="cần fastapi")
pytest.importorskip("multipart", reason="cần python-multipart")

from fastapi.testclient import TestClient  # noqa: E402

from app.api.service import ascii_filename, create_app, looks_like_pdf  # noqa: E402

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MINIMAL_PDF = b"%PDF-1.4\n% test payload\n"


@dataclass
class FakeResult:
    pages: int = 3
    elements: int = 42
    seconds: float = 1.5
    issues: list[Any] = field(default_factory=list)


def fake_convert(src: Path, out: Path, *, max_pages: int | None = None) -> FakeResult:
    assert Path(src).is_file(), "worker phải nhận được file có thật"
    Path(out).write_bytes(b"PK\x03\x04 fake docx")
    return FakeResult()


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(fake_convert))


def _post(client: TestClient, name: str, data: bytes):
    return client.post("/convert", files={"file": (name, data, "application/pdf")})


# --------------------------------------------------------------------------- #
# Đường đi thành công
# --------------------------------------------------------------------------- #


def test_healthz(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}


def test_index_serves_an_upload_form(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200
    assert 'enctype="multipart/form-data"' in r.text


def test_convert_returns_a_docx(client: TestClient) -> None:
    r = _post(client, "paper.pdf", MINIMAL_PDF)
    assert r.status_code == 200
    assert r.headers["content-type"] == DOCX_MIME
    assert r.content.startswith(b"PK")


def test_summary_headers_are_present_and_ascii(client: TestClient) -> None:
    """Gọi từ script phải đọc được số liệu mà không cần mở file.

    Header HTTP chỉ mang được latin-1, nên tất cả phải là số — chuỗi tóm tắt
    tiếng Việt đặt vào đây sẽ làm hỏng cả response.
    """
    r = _post(client, "paper.pdf", MINIMAL_PDF)
    assert r.headers["x-pages"] == "3"
    assert r.headers["x-elements"] == "42"
    assert r.headers["x-warnings"] == "0"
    for key in ("x-pages", "x-elements", "x-warnings", "x-seconds"):
        r.headers[key].encode("ascii")


# --------------------------------------------------------------------------- #
# Từ chối cho đúng
# --------------------------------------------------------------------------- #


def test_non_pdf_is_rejected(client: TestClient) -> None:
    """Kiểm chữ ký file, không tin phần mở rộng và content-type — client tự khai
    cả hai."""
    assert _post(client, "evil.pdf", b"MZ\x90\x00 this is an exe").status_code == 400


def test_empty_file_is_rejected(client: TestClient) -> None:
    assert _post(client, "empty.pdf", b"").status_code == 400


def test_oversized_upload_is_rejected() -> None:
    c = TestClient(create_app(fake_convert, max_upload_bytes=1024))
    r = c.post("/convert", files={"file": ("big.pdf", MINIMAL_PDF + b"\x00" * 5000)})
    assert r.status_code == 413


def test_too_many_pages_becomes_422() -> None:
    """Lỗi của tầng dưới phải thành mã HTTP đúng nghĩa, không phải 500."""

    class TooManyPages(ValueError):
        pass

    def refuse(src, out, *, max_pages=None):
        raise TooManyPages("2000 trang, vượt trần 200")

    c = TestClient(create_app(refuse))
    r = c.post("/convert", files={"file": ("big.pdf", MINIMAL_PDF)})
    assert r.status_code == 422


def test_conversion_failure_becomes_500_not_a_stack_trace() -> None:
    def boom(src, out, *, max_pages=None):
        raise RuntimeError("hỏng")

    c = TestClient(create_app(boom))
    r = c.post("/convert", files={"file": ("x.pdf", MINIMAL_PDF)})
    assert r.status_code == 500
    assert "hỏng" in r.json()["detail"]


def test_page_limit_reaches_the_worker() -> None:
    seen: dict[str, Any] = {}

    def spy(src, out, *, max_pages=None):
        seen["max_pages"] = max_pages
        return fake_convert(src, out)

    c = TestClient(create_app(spy, max_pages=7))
    c.post("/convert", files={"file": ("x.pdf", MINIMAL_PDF)})
    assert seen["max_pages"] == 7


# --------------------------------------------------------------------------- #
# Tên file người dùng gửi lên là dữ liệu KHÔNG TIN CẬY
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "name",
    ["../../../etc/passwd.pdf", "..\\..\\windows\\system32\\x.pdf", "/abs/path.pdf"],
)
def test_path_traversal_in_filename_is_neutralised(name: str) -> None:
    """Tên có thành phần đường dẫn không được dùng để dựng chỗ ghi file."""
    safe = ascii_filename(name)
    assert "/" not in safe and "\\" not in safe and ".." not in safe


def test_vietnamese_filename_survives_as_ascii(client: TestClient) -> None:
    r = _post(client, "tài liệu quan trọng.pdf", MINIMAL_PDF)
    assert r.status_code == 200
    r.headers["content-disposition"].encode("latin-1")
    assert "tai_lieu_quan_trong" in r.headers["content-disposition"]


def test_empty_filename_gets_a_fallback() -> None:
    assert ascii_filename("") == "document"
    assert ascii_filename("...") == "document"


def test_filename_is_length_capped() -> None:
    assert len(ascii_filename("a" * 500 + ".pdf")) <= 80


def test_pdf_magic_may_be_preceded_by_junk() -> None:
    """File thật hay có vài byte rác trước "%PDF-", nên không neo ở vị trí 0."""
    assert looks_like_pdf(b"\n\n" + MINIMAL_PDF)
    assert not looks_like_pdf(b"\x00" * 2000 + MINIMAL_PDF)


# --------------------------------------------------------------------------- #
# End-to-end trên PDF thật — chốt rằng dây nối giữa hai tầng là thật
# --------------------------------------------------------------------------- #

INPUT = Path(__file__).resolve().parents[1] / "tests" / "input"
DOCS = sorted(INPUT.glob("*.pdf")) if INPUT.is_dir() else []


@pytest.mark.skipif(not DOCS, reason="cần PDF mẫu trong tests/input/")
def test_real_pdf_round_trip_through_the_api() -> None:
    """Dùng đúng app mà `uvicorn app.asgi:app` phục vụ.

    Test với hàm giả không phát hiện được lỗi ráp nối — ví dụ worker đổi chữ ký
    hàm. Test này đi qua chính composition root.
    """
    pytest.importorskip("pymupdf", reason="cần pymupdf")
    pytest.importorskip("docx", reason="cần python-docx")
    import docx

    from app.asgi import app as real_app

    pdf = min(DOCS, key=lambda p: p.stat().st_size)
    with TestClient(real_app) as c:
        r = c.post("/convert", files={"file": (pdf.name, pdf.read_bytes())})

    assert r.status_code == 200, r.text
    assert int(r.headers["x-pages"]) > 0
    assert r.headers["x-warnings"] == "0"

    out = Path(pytest.importorskip("tempfile").mkdtemp()) / "out.docx"
    out.write_bytes(r.content)
    assert docx.Document(out).paragraphs, "file trả về phải mở được bằng Word"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
