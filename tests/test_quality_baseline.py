"""Baseline chống thoái lui trên PDF thật. `pytest -m slow`.

Đây là thứ biến "chất lượng output" từ cảm giác thành số đo. Không có nó, mọi
thay đổi ở reading order hay layout engine đều là canh bạc: sửa được một tài
liệu, làm hỏng ba tài liệu khác, và không ai biết cho đến khi người dùng báo.

Baseline chỉ chặn TỤT, không chặn TĂNG. Điểm cao hơn sàn là chuyện tốt — khi
điểm tăng ổn định thì nâng sàn bằng `python -m tests.golden.update_baseline`.

Chạy trên đường KHÔNG DỊCH có chủ đích: xem docstring của tests/golden/quality.py.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parents[1]
INPUT_DIR = ROOT / "tests" / "input"
BASELINE = ROOT / "tests" / "golden" / "quality_baseline.json"

#: Dung sai. Điểm dao động vài phần nghìn giữa các phiên bản thư viện là bình
#: thường; tụt quá ngần này là thoái lui thật.
TOLERANCE = 0.01

pytestmark = pytest.mark.slow


def _baseline() -> dict:
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def _cases():
    if not BASELINE.exists():
        return []
    return sorted(_baseline().items())


@pytest.mark.parametrize("name,expected", _cases())
def test_quality_does_not_regress(name: str, expected: dict) -> None:
    from golden.quality import score_pdf

    pdf = INPUT_DIR / name
    if not pdf.exists():
        pytest.skip(f"thiếu {name} trong tests/input")

    score, issues, ir, _plan = score_pdf(pdf)

    assert score.overall >= expected["overall"] - TOLERANCE, (
        f"{name}: điểm tụt {expected['overall']:.4f} -> {score.overall:.4f}"
    )
    for part in ("structural", "layout", "completeness", "rendering"):
        assert getattr(score, part) >= expected[part] - TOLERANCE, (
            f"{name}: {part} tụt {expected[part]:.4f} -> {getattr(score, part):.4f}"
        )

    # Số element là thước đo trực tiếp của khâu hiểu tài liệu: gộp nhầm hai đoạn
    # thành một không làm điểm tụt, nhưng làm mất một ranh giới đoạn thật.
    assert len(ir.elements) >= expected["n_elements"] * 0.98, (
        f"{name}: element {expected['n_elements']} -> {len(ir.elements)}"
    )


@pytest.mark.parametrize("name,expected", _cases())
def test_completeness_invariant_holds_on_real_documents(name: str, expected: dict) -> None:
    """Mọi element phải hoặc được đặt, hoặc được engine khai báo bỏ qua.

    Bất biến này là nền của completeness check. Nếu nó vỡ trên tài liệu thật thì
    mọi con số toàn vẹn phía trên đều vô nghĩa, bất kể điểm đẹp đến đâu.
    """
    from golden.quality import score_pdf

    pdf = INPUT_DIR / name
    if not pdf.exists():
        pytest.skip(f"thiếu {name} trong tests/input")

    _score, _issues, ir, plan = score_pdf(pdf)
    assert set(plan.item_ids) | set(plan.skipped_ids) == set(ir.elements)


def test_baseline_file_is_present_and_sane() -> None:
    assert BASELINE.exists(), "chạy `python -m tests.golden.update_baseline` để tạo"
    data = _baseline()
    assert data, "baseline rỗng"
    for name, entry in data.items():
        assert 0.0 <= entry["overall"] <= 1.0, name
        assert entry["n_elements"] > 0, name
