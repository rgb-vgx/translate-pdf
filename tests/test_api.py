"""Test cho HTTP layer.

Tầng này nhận đầu vào từ NGƯỜI LẠ, nên phần lớn test ở đây là về việc từ chối
cho đúng, không phải về đường đi thành công. Mọi chốt đều tương ứng với một
cách gây hại cụ thể (docs/10 §4.1):

  * file khổng lồ            -> hết RAM
  * file không phải PDF      -> đẩy rác vào parser
  * tên file "../../x"       -> ghi ra ngoài thư mục tạm
  * tên file tiếng Việt      -> hỏng header HTTP (header chỉ mang latin-1)
  * PDF hàng nghìn trang     -> chiếm CPU vô hạn

Nhóm còn lại chốt điều khiến API này khác một API chuyển đổi thông thường: cả
PDF nhận được lẫn DOCX sinh ra đều được GIỮ LẠI trên đĩa để đối chiếu.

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

from app.api.service import (  # noqa: E402
    ascii_filename,
    create_app,
    looks_like_pdf,
    run_stem,
    storage_dir_from_env,
)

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
def storage(tmp_path: Path) -> Path:
    return tmp_path / "kho"


@pytest.fixture
def client(storage: Path) -> TestClient:
    return TestClient(create_app(fake_convert, storage_dir=storage))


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


def test_oversized_upload_is_rejected(storage: Path) -> None:
    c = TestClient(create_app(fake_convert, max_upload_bytes=1024, storage_dir=storage))
    r = c.post("/convert", files={"file": ("big.pdf", MINIMAL_PDF + b"\x00" * 5000)})
    assert r.status_code == 413


def test_too_many_pages_becomes_422(storage: Path) -> None:
    """Lỗi của tầng dưới phải thành mã HTTP đúng nghĩa, không phải 500."""

    class TooManyPages(ValueError):
        pass

    def refuse(src, out, *, max_pages=None):
        raise TooManyPages("2000 trang, vượt trần 200")

    c = TestClient(create_app(refuse, storage_dir=storage))
    r = c.post("/convert", files={"file": ("big.pdf", MINIMAL_PDF)})
    assert r.status_code == 422


def test_conversion_failure_becomes_500_not_a_stack_trace(storage: Path) -> None:
    def boom(src, out, *, max_pages=None):
        raise RuntimeError("hỏng")

    c = TestClient(create_app(boom, storage_dir=storage))
    r = c.post("/convert", files={"file": ("x.pdf", MINIMAL_PDF)})
    assert r.status_code == 500
    assert "hỏng" in r.json()["detail"]


def test_page_limit_reaches_the_worker(storage: Path) -> None:
    seen: dict[str, Any] = {}

    def spy(src, out, *, max_pages=None):
        seen["max_pages"] = max_pages
        return fake_convert(src, out)

    c = TestClient(create_app(spy, max_pages=7, storage_dir=storage))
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


def test_stroke_letters_survive_transliteration() -> None:
    """Đ/đ là chữ Việt DUY NHẤT mà NFKD không tách được — nó là nét gạch xuyên
    chứ không phải dấu tổ hợp, nên nó BIẾN MẤT thay vì thành "D".

    Hậu quả thấy ngay trên tên file thật: "Điều lệ HSL 2026" ra "ieu_le_HSL_2026".
    """
    assert ascii_filename("Điều lệ HSL 2026.pdf") == "Dieu_le_HSL_2026"
    assert ascii_filename("Đội tuyển Đà Nẵng.pdf") == "Doi_tuyen_Da_Nang"
    assert ascii_filename("điều lệ.pdf") == "dieu_le"


def test_other_diacritics_keep_their_base_letter() -> None:
    assert ascii_filename("Sơn Tùng.pdf") == "Son_Tung"
    assert ascii_filename("Zażółć gęślą.pdf") == "Zazolc_gesla"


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
# Lưu vào local — lý do API này khác một API chuyển đổi thông thường
# --------------------------------------------------------------------------- #


def test_both_files_are_kept_on_disk(client: TestClient, storage: Path) -> None:
    """Giữ CẢ HAI: mở thư mục ra là thấy đúng cặp vào/ra của từng lần chạy."""
    _post(client, "paper.pdf", MINIMAL_PDF)
    assert sorted(f.suffix for f in storage.iterdir()) == [".docx", ".pdf"]
    pdf = next(f for f in storage.iterdir() if f.suffix == ".pdf")
    assert pdf.read_bytes() == MINIMAL_PDF, "PDF lưu lại phải y nguyên bản gửi lên"


def test_pair_shares_one_stem(client: TestClient, storage: Path) -> None:
    """Cùng tên, khác đuôi — nếu không thì ghép cặp vào/ra phải đoán."""
    _post(client, "paper.pdf", MINIMAL_PDF)
    stems = {f.stem for f in storage.iterdir()}
    assert len(stems) == 1
    assert stems.pop().endswith("_paper")


def test_saved_names_are_reported_in_headers(client: TestClient, storage: Path) -> None:
    r = _post(client, "paper.pdf", MINIMAL_PDF)
    assert (storage / r.headers["x-saved-pdf"]).is_file()
    assert (storage / r.headers["x-saved-docx"]).is_file()


def test_same_file_twice_does_not_overwrite(client: TestClient, storage: Path) -> None:
    """Hai lần upload liên tiếp KHÔNG được đè lên nhau.

    Mốc thời gian chỉ tới giây nên một mình nó không đủ — hai request trong cùng
    một giây là chuyện bình thường, và khi đó lần sau xoá mất kết quả lần trước.
    """
    a = _post(client, "paper.pdf", MINIMAL_PDF).headers["x-saved-docx"]
    b = _post(client, "paper.pdf", MINIMAL_PDF + b"khac").headers["x-saved-docx"]
    assert a != b
    assert len(list(storage.glob("*.pdf"))) == 2


def test_many_uploads_in_the_same_second_all_survive(
    client: TestClient, storage: Path
) -> None:
    for _ in range(12):
        _post(client, "paper.pdf", MINIMAL_PDF)
    assert len(list(storage.glob("*.pdf"))) == 12


def test_run_stem_sorts_chronologically() -> None:
    from datetime import datetime

    early = run_stem("x.pdf", now=datetime(2026, 1, 2, 3, 4, 5))
    late = run_stem("x.pdf", now=datetime(2026, 1, 2, 3, 4, 6))
    assert early < late
    assert early.startswith("20260102-030405-") and early.endswith("_x")


def test_rejected_upload_leaves_no_junk_behind(client: TestClient, storage: Path) -> None:
    """Rác không phải PDF nằm lại chỉ làm thư mục khó đọc — mà dễ đọc đúng là
    lý do duy nhất nó tồn tại."""
    _post(client, "evil.pdf", b"this is plain text, no PDF header")
    assert list(storage.iterdir()) == []


def test_pdf_is_kept_even_when_conversion_fails(storage: Path) -> None:
    """Hỏng chính là lúc cần bản gốc nhất để tìm nguyên nhân."""

    def boom(src, out, *, max_pages=None):
        raise RuntimeError("hỏng")

    c = TestClient(create_app(boom, storage_dir=storage))
    c.post("/convert", files={"file": ("x.pdf", MINIMAL_PDF)})
    assert [f.suffix for f in storage.iterdir()] == [".pdf"]


def test_storage_dir_is_created_if_missing(tmp_path: Path) -> None:
    target = tmp_path / "chua" / "ton" / "tai"
    TestClient(create_app(fake_convert, storage_dir=target))
    assert target.is_dir()


def test_storage_dir_can_come_from_the_environment(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PDF2WORD_STORAGE_DIR", str(tmp_path / "tu-env"))
    assert storage_dir_from_env() == tmp_path / "tu-env"


def test_storage_dir_defaults_into_the_repo(monkeypatch) -> None:
    """Mặc định nằm trong repo để mở xem được ngay, không phải thư mục tạm."""
    monkeypatch.delenv("PDF2WORD_STORAGE_DIR", raising=False)
    assert storage_dir_from_env() == Path("tests/output_translated")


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
