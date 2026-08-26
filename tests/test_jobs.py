"""Test cho luồng job bất đồng bộ.

Tách khỏi test_api.py vì đối tượng khác nhau: ở kia là kiểm soát đầu vào không
tin cậy, ở đây là VÒNG ĐỜI và các bất biến của hàng đợi — thứ chỉ sai khi có
đồng thời hoặc khi chạy đủ lâu:

  * nhận việc phải trả về NGAY, không đợi xử lý xong
  * job hỏng không được giết worker, và phải giữ được mã lỗi đúng
  * hàng đợi có trần, và từ chối bằng 503 chứ không phải 500
  * kết quả phải được dọn, nếu không đĩa phình vô hạn
  * id phải không đoán được
"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

pytest.importorskip("fastapi", reason="cần fastapi")
pytest.importorskip("multipart", reason="cần python-multipart")

from fastapi.testclient import TestClient  # noqa: E402

from app.api.jobs import (  # noqa: E402
    InMemoryJobStore,
    Job,
    JobRunner,
    JobStatus,
    QueueFull,
    new_job_id,
)
from app.api.service import create_app  # noqa: E402

MINIMAL_PDF = b"%PDF-1.4\n% test payload\n"
POLL_TIMEOUT = 10.0


@dataclass
class FakeResult:
    pages: int = 5
    elements: int = 77
    seconds: float = 0.2
    issues: list[Any] = field(default_factory=list)


def fake_convert(src: Path, out: Path, *, max_pages: int | None = None) -> FakeResult:
    Path(out).write_bytes(b"PK\x03\x04 fake docx")
    return FakeResult()


def _submit(client: TestClient, name: str = "paper.pdf"):
    return client.post("/jobs", files={"file": (name, MINIMAL_PDF, "application/pdf")})


def _wait_final(client: TestClient, job_id: str) -> dict:
    """Chờ job về trạng thái cuối. Poll đúng như client thật, không chọc vào
    nội bộ runner."""
    deadline = time.time() + POLL_TIMEOUT
    while time.time() < deadline:
        body = client.get(f"/jobs/{job_id}").json()
        if body["status"] in ("done", "failed"):
            return body
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} không kết thúc sau {POLL_TIMEOUT}s")


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(fake_convert))


# --------------------------------------------------------------------------- #
# Vòng đời
# --------------------------------------------------------------------------- #


def test_submit_returns_202_immediately(client: TestClient) -> None:
    r = _submit(client)
    assert r.status_code == 202
    body = r.json()
    assert body["status"] in ("queued", "running")
    assert body["job_id"]


def test_submit_does_not_block_on_the_work() -> None:
    """Đây là toàn bộ lý do luồng này tồn tại: thời gian xử lý KHÔNG còn nằm
    trong request HTTP."""
    started = threading.Event()
    release = threading.Event()

    def slow(src, out, *, max_pages=None):
        started.set()
        release.wait(POLL_TIMEOUT)
        return fake_convert(src, out)

    c = TestClient(create_app(slow))
    t0 = time.time()
    r = _submit(c)
    elapsed = time.time() - t0

    assert r.status_code == 202
    assert started.wait(POLL_TIMEOUT), "job phải bắt đầu chạy"
    assert elapsed < 1.0, f"nhận việc mất {elapsed:.2f}s — đang đợi xử lý xong"
    release.set()


def test_status_then_result(client: TestClient) -> None:
    job_id = _submit(client).json()["job_id"]
    body = _wait_final(client, job_id)

    assert body["status"] == "done"
    assert body["pages"] == 5 and body["elements"] == 77
    assert body["result_url"] == f"/jobs/{job_id}/result"

    r = client.get(body["result_url"])
    assert r.status_code == 200
    assert r.content.startswith(b"PK")
    assert r.headers["x-pages"] == "5"


def test_result_before_completion_is_409_not_404() -> None:
    """409 = "có job, chưa xong". 404 sẽ bị hiểu là job không tồn tại và client
    ngừng poll."""
    release = threading.Event()

    def slow(src, out, *, max_pages=None):
        release.wait(POLL_TIMEOUT)
        return fake_convert(src, out)

    c = TestClient(create_app(slow))
    job_id = _submit(c).json()["job_id"]
    r = c.get(f"/jobs/{job_id}/result")
    release.set()

    assert r.status_code == 409
    assert r.headers.get("Retry-After")


def test_unknown_job_is_404(client: TestClient) -> None:
    assert client.get(f"/jobs/{new_job_id()}").status_code == 404
    assert client.get(f"/jobs/{new_job_id()}/result").status_code == 404


# --------------------------------------------------------------------------- #
# Hỏng
# --------------------------------------------------------------------------- #


def test_failure_is_reported_not_swallowed() -> None:
    def boom(src, out, *, max_pages=None):
        raise RuntimeError("hỏng giữa chừng")

    c = TestClient(create_app(boom))
    job_id = _submit(c).json()["job_id"]
    body = _wait_final(c, job_id)

    assert body["status"] == "failed"
    assert "hỏng giữa chừng" in body["error"]
    assert c.get(f"/jobs/{job_id}/result").status_code == 500


def test_too_many_pages_keeps_its_422() -> None:
    """Mã lỗi phải sống sót qua hàng đợi. Gộp mọi lỗi thành 500 làm client
    không phân biệt được "tài liệu của bạn quá lớn" với "server hỏng"."""

    class TooManyPages(ValueError):
        pass

    def refuse(src, out, *, max_pages=None):
        raise TooManyPages("2000 trang, vượt trần 200")

    c = TestClient(create_app(refuse))
    job_id = _submit(c).json()["job_id"]
    _wait_final(c, job_id)
    assert c.get(f"/jobs/{job_id}/result").status_code == 422


def test_one_bad_job_does_not_kill_the_worker() -> None:
    calls = {"n": 0}

    def flaky(src, out, *, max_pages=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("lần đầu hỏng")
        return fake_convert(src, out)

    c = TestClient(create_app(flaky))
    first = _submit(c).json()["job_id"]
    _wait_final(c, first)
    second = _submit(c).json()["job_id"]
    assert _wait_final(c, second)["status"] == "done"


# --------------------------------------------------------------------------- #
# Trần hàng đợi
# --------------------------------------------------------------------------- #


def test_queue_full_is_503_with_retry_after() -> None:
    """Hàng đợi không giới hạn không phải là chịu tải tốt — nó chỉ dời chỗ hỏng
    sang lúc hết RAM. Từ chối sớm, và nói rõ đây là quá tải TẠM THỜI."""
    release = threading.Event()

    def slow(src, out, *, max_pages=None):
        release.wait(POLL_TIMEOUT)
        return fake_convert(src, out)

    store = InMemoryJobStore()
    runner = JobRunner(slow, store, max_workers=1, max_pending=1)
    c = TestClient(create_app(slow, runner=runner, store=store))

    assert _submit(c).status_code == 202
    r = _submit(c)
    release.set()

    assert r.status_code == 503
    assert r.headers.get("Retry-After")


def test_queue_slot_is_released_even_when_the_job_fails() -> None:
    """Không trả lại chỗ khi hỏng thì sau vài lỗi hàng đợi tự khoá vĩnh viễn."""

    def boom(src, out, *, max_pages=None):
        raise RuntimeError("hỏng")

    store = InMemoryJobStore()
    runner = JobRunner(boom, store, max_workers=1, max_pending=1)
    c = TestClient(create_app(boom, runner=runner, store=store))

    for _ in range(3):
        job_id = _submit(c).json()["job_id"]
        _wait_final(c, job_id)
    assert runner.pending == 0


# --------------------------------------------------------------------------- #
# Dọn dẹp — không có thì đĩa phình vô hạn
# --------------------------------------------------------------------------- #


def test_prune_drops_expired_finished_jobs() -> None:
    store = InMemoryJobStore()
    old = Job(id="a", filename="a.docx", status=JobStatus.DONE)
    old.finished_at = time.time() - 100
    fresh = Job(id="b", filename="b.docx", status=JobStatus.DONE)
    fresh.finished_at = time.time()
    store.add(old)
    store.add(fresh)

    assert [j.id for j in store.prune(ttl=10, max_jobs=100)] == ["a"]
    assert store.get("a") is None and store.get("b") is not None


def test_prune_never_touches_a_running_job() -> None:
    store = InMemoryJobStore()
    running = Job(id="r", filename="r.docx", status=JobStatus.RUNNING)
    running.created_at = time.time() - 10_000
    store.add(running)

    assert store.prune(ttl=1, max_jobs=0) == []
    assert store.get("r") is not None


def test_prune_enforces_the_job_count_cap() -> None:
    store = InMemoryJobStore()
    for i in range(5):
        j = Job(id=str(i), filename=f"{i}.docx", status=JobStatus.DONE)
        j.finished_at = time.time() + i  # 0 cũ nhất
        store.add(j)

    dropped = {j.id for j in store.prune(ttl=10_000, max_jobs=3)}
    assert dropped == {"0", "1"}


def test_expired_job_files_are_removed_from_disk(tmp_path: Path) -> None:
    """prune() chỉ trả danh sách; route mới là chỗ xoá file. Test này chốt rằng
    dây nối đó có thật — thiếu nó thì trạng thái biến mất mà file thì không."""
    store = InMemoryJobStore()
    c = TestClient(create_app(fake_convert, store=store))

    job_id = _submit(c).json()["job_id"]
    _wait_final(c, job_id)
    workdir = store.get(job_id).workdir
    assert workdir and workdir.is_dir()

    store.get(job_id).finished_at = time.time() - 10_000
    _submit(c)  # lần nhận việc kế tiếp kích hoạt dọn dẹp

    assert not workdir.exists()
    assert c.get(f"/jobs/{job_id}").status_code == 404


# --------------------------------------------------------------------------- #
# Id
# --------------------------------------------------------------------------- #


def test_job_ids_are_unguessable() -> None:
    """Id tăng dần cho phép người này tải kết quả của người kia."""
    ids = {new_job_id() for _ in range(200)}
    assert len(ids) == 200
    assert all(len(i) >= 32 and i.isalnum() for i in ids)


def test_running_job_reports_no_misleading_zeros(client: TestClient) -> None:
    """Trả `pages: 0` khi chưa xong sẽ bị đọc thành "tài liệu rỗng"."""
    body = Job(id="x", filename="x.docx", status=JobStatus.RUNNING).as_dict()
    assert "pages" not in body and "result_url" not in body


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
