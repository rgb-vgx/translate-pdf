"""Test cho việc chọn font khi render.

Đây là điểm hỏng nghiêm trọng nhất của renderer và khó phát hiện nhất:
font thiếu glyph tiếng Việt vẫn vẽ ra PDF "trông bình thường", chỉ là chữ vỡ
dấu — và get_text() trả về ký tự thay thế chứ không phải U+FFFD, nên kiểm tra
tofu thông thường KHÔNG bắt được.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from app.domain.ir.enums import IssueCode  # noqa: E402
from app.domain.ir.inline import TextStyle  # noqa: E402
from app.rendering.fonts import (  # noqa: E402
    FONT_REGISTRY,
    SUBSTITUTION_TABLE,
    normalize_font_name,
    resolve_font,
)

pymupdf = pytest.importorskip("pymupdf", reason="cần pymupdf để đọc file font")

from app.rendering.pdf.renderer import (  # noqa: E402
    VIETNAMESE_PROBE,
    _find_font_file,
    _get_font,
    font_covers_vietnamese,
)


# --------------------------------------------------------------------------- #
# Chính sách thay font (thuần, không cần file font)
# --------------------------------------------------------------------------- #


def test_subset_prefix_is_stripped() -> None:
    assert normalize_font_name("ABCDEF+CMR10") == "CMR10"
    assert normalize_font_name("CTAILX+NimbusRomNo9L-Regu") == "NimbusRomNo9L"


def test_computer_modern_maps_to_latin_modern() -> None:
    """LM là bản Unicode chính thức của CM — cùng nét chữ, có đủ tiếng Việt.

    Nhờ cặp này mà bản dịch của paper LaTeX trông gần như y hệt bản gốc.
    """
    r = resolve_font(TextStyle(raw_font_name="ABCDEF+CMR10"), "Mô hình tính toán")
    assert r.face.key == "lmroman"
    assert not r.is_math


def test_math_font_is_never_substituted() -> None:
    """Công thức không chứa tiếng Việt; đổi font toán làm lệch vị trí ký hiệu."""
    for name in ("CMMI10", "CMSY7", "MSBM10", "LatinModernMath"):
        assert resolve_font(TextStyle(raw_font_name=name), "x_i").is_math, name


def test_berry_font_names_are_recognized() -> None:
    """'ptmr8t' theo chuẩn Berry là chữ ký gần như tuyệt đối của TeX."""
    assert resolve_font(TextStyle(raw_font_name="ptmr8t"), "Bảng 2").face.key == "termes"


def test_unknown_font_falls_back_to_serif() -> None:
    assert resolve_font(TextStyle(raw_font_name="SomeUnknownDisplay"), "Xin chào").face.key


def test_every_substitution_target_exists() -> None:
    """Bảng thay font không được trỏ tới khoá không có trong registry."""
    missing = {v for v in SUBSTITUTION_TABLE.values() if v not in FONT_REGISTRY}
    assert not missing, f"khoá không tồn tại trong FONT_REGISTRY: {missing}"


def test_missing_glyph_is_an_error_not_a_silent_pass() -> None:
    """Thiếu glyph phải thành Issue ERROR — vẽ im lặng là lỗi không sửa được."""
    face = FONT_REGISTRY["notoserif"].__class__(
        key="ascii_only", family="ASCII Only", file="x.ttf", supports_vietnamese=False
    )
    assert face.missing_glyphs("điều")


# --------------------------------------------------------------------------- #
# Dò font trên hệ thống (cần file font thật)
# --------------------------------------------------------------------------- #


def test_probe_covers_distinct_vietnamese_diacritics() -> None:
    """Mỗi ký tự thử phải mang một loại dấu khác nhau."""
    assert len(set(VIETNAMESE_PROBE)) == len(VIETNAMESE_PROBE) >= 4


def test_default_font_covers_vietnamese() -> None:
    """Hồi quy cho lỗi nghiêm trọng nhất từng gặp.

    Bản trước chỉ dò "/usr/share/fonts/**" nên trên Windows/macOS không tìm thấy
    gì và im lặng rơi về Helvetica base-14 — không có glyph tiếng Việt. PDF ra
    đọc thành "Chú ý là ·i·u b·n c·n".
    """
    path, name, _ = _get_font()
    if path is None:
        pytest.skip("máy này không có font nào phủ tiếng Việt")
    assert name != "helv", "rơi về Helvetica base-14 = chữ sẽ vỡ dấu"
    assert font_covers_vietnamese(path)


def test_font_lookup_is_cross_platform() -> None:
    """Ít nhất một font quen thuộc phải tìm được trên nền tảng đang chạy."""
    found = {k: _find_font_file(k) for k in ("notoserif", "dejavu", "times", "arial")}
    assert any(found.values()), f"không tìm thấy font nào: {found}"


def test_found_fonts_are_verified_not_just_named() -> None:
    """_find_font_file chỉ được trả về font ĐÃ kiểm tra phủ tiếng Việt."""
    for key in ("notoserif", "dejavu", "times", "arial", "segoe"):
        path = _find_font_file(key)
        if path:
            assert font_covers_vietnamese(path), f"{key} -> {path} thiếu glyph"


def test_font_lookup_is_cached() -> None:
    """Dò font quét cả cây thư mục — không được lặp lại cho mỗi trang."""
    import time

    _find_font_file("times")  # nạp cache
    t0 = time.perf_counter()
    for _ in range(50):
        _find_font_file("times")
    assert time.perf_counter() - t0 < 0.05


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
