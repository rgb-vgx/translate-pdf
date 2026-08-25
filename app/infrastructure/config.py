"""Loader cấu hình tập trung.

Chỉ giữ các model/service hiện đã có:
  - Translation: LLM qua endpoint tương thích OpenAI (cấu hình trong conf.json)
  - VLM: model đa phương thức qua endpoint tương thích OpenAI (OCR/layout/table/formula)

Các model khác (DocLayout-YOLO, PP-OCRv5, UniMERNet, SLANet++...)
sẽ được thêm sau khi có quyền truy cập.

Sử dụng:
    from app.infrastructure.config import load_config

    cfg = load_config()
    cfg.translation.base_url       # endpoint chat-completions
    cfg.translation.model          # tên model dịch
    cfg.vlm.model                  # tên model đa phương thức
    cfg.vlm.prompts["ocr"]         # prompt template cho OCR
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Self

from pydantic import BaseModel, Field

# --------------------------------------------------------------------------- #
# Bí mật không nằm trong file cấu hình được commit
# --------------------------------------------------------------------------- #

_ENV_REF = re.compile(r"^\$\{([A-Z_][A-Z0-9_]*)(?::-(.*))?\}$")
"""Cú pháp ${VAR} hoặc ${VAR:-mặc định} trong giá trị chuỗi của conf.json."""

#: Env var ghi đè trực tiếp, áp dụng SAU khi đã đọc file. Đây là đường dành cho
#: CI/container: không cần sửa file, chỉ set biến môi trường.
_ENV_OVERRIDES: dict[tuple[str, str], str] = {
    ("translation", "api_key"): "TRANSLATION_API_KEY",
    ("translation", "base_url"): "TRANSLATION_BASE_URL",
    ("translation", "model"): "TRANSLATION_MODEL",
    ("vlm", "api_key"): "VLM_API_KEY",
    ("vlm", "base_url"): "VLM_BASE_URL",
    ("vlm", "model"): "VLM_MODEL",
}


def _expand_env(value: Any) -> Any:
    """Thay ${VAR} bằng giá trị biến môi trường, đệ quy qua dict/list.

    Cho phép conf.json commit được mà không chứa bí mật:
        "api_key": "${TRANSLATION_API_KEY}"
    """
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    if isinstance(value, str) and (m := _ENV_REF.match(value.strip())):
        var, default = m.group(1), m.group(2)
        env = os.environ.get(var)
        if env is not None:
            return env
        if default is not None:
            return default
        raise ValueError(
            f"conf.json tham chiếu ${{{var}}} nhưng biến môi trường này chưa được đặt"
        )
    return value


def _apply_env_overrides(data: dict) -> dict:
    for (section, key), env_var in _ENV_OVERRIDES.items():
        val = os.environ.get(env_var)
        if val and isinstance(data.get(section), dict):
            data[section][key] = val
    return data


# --------------------------------------------------------------------------- #
# Translation
# --------------------------------------------------------------------------- #


class TranslationConfig(BaseModel):
    provider: str = "openai_compat"
    base_url: str
    api_key: str
    model: str = "oc/mimo-v2.5-free"
    default_params: dict[str, float | int] = Field(
        default_factory=lambda: {"temperature": 0.0, "max_tokens": 4096}
    )
    timeout_seconds: int = 120
    concurrency: int = 6
    max_retries: int = 2
    source_lang: str = "en"
    target_lang: str = "vi"


# --------------------------------------------------------------------------- #
# VLM (Vision Language Model)
# --------------------------------------------------------------------------- #


class VlmImageConfig(BaseModel):
    max_size_mb: int = 20
    supported_formats: list[str] = Field(
        default_factory=lambda: ["png", "jpg", "jpeg", "gif"]
    )
    default_mime: str = "image/png"


class VlmConfig(BaseModel):
    provider: str = "openai_compat"
    base_url: str
    api_key: str
    model: str = "qwen3-vl"
    default_params: dict[str, float | int] = Field(
        default_factory=lambda: {"temperature": 0.1, "max_tokens": 4096}
    )
    timeout_seconds: int = 120
    mode: str = "fallback"
    max_pages_per_job: int = 10
    max_page_ratio: float = 0.30
    prompts: dict[str, str] = Field(default_factory=dict)
    image: VlmImageConfig = Field(default_factory=VlmImageConfig)


# --------------------------------------------------------------------------- #
# AppConfig — chỉ giữ model đã có thật
# --------------------------------------------------------------------------- #


class AppConfig(BaseModel):
    """Cấu hình toàn bộ ứng dụng.

    Hiện tại chỉ có hai nhóm, đều gọi qua endpoint tương thích OpenAI:
      - translation: LLM dịch
      - vlm: model đa phương thức (OCR/layout/table/formula/validation)

    Các model chuyên dụng (DocLayout-YOLO, PP-OCRv5, UniMERNet, SLANet++)
    sẽ được thêm sau — xem docs/12-final-stack.md.
    """

    _version: str = "1.2"
    translation: TranslationConfig
    vlm: VlmConfig

    @classmethod
    def from_file(cls, path: str | Path) -> Self:
        path = Path(path)
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        data = _apply_env_overrides(_expand_env(data))
        return cls.model_validate(data)


# --------------------------------------------------------------------------- #
# Loader
# --------------------------------------------------------------------------- #

_DEFAULT_CONF_PATH = Path(__file__).resolve().parents[2] / "conf" / "conf.json"


def _find_conf() -> Path:
    """Thứ tự ưu tiên: env var CONF_PATH > mặc định."""
    env_path = os.environ.get("CONF_PATH")
    if env_path:
        return Path(env_path)
    if _DEFAULT_CONF_PATH.exists():
        return _DEFAULT_CONF_PATH
    example = _DEFAULT_CONF_PATH.with_name("conf.example.json")
    raise FileNotFoundError(
        f"Không tìm thấy {_DEFAULT_CONF_PATH}.\n"
        f"conf.json chứa API key nên KHÔNG được commit — hãy tạo nó từ mẫu:\n"
        f"    cp {example} {_DEFAULT_CONF_PATH}\n"
        f"rồi điền api_key, hoặc đặt biến môi trường TRANSLATION_API_KEY / VLM_API_KEY."
    )


_CACHE: AppConfig | None = None


def load_config(path: str | Path | None = None, *, reload: bool = False) -> AppConfig:
    """Load cấu hình (có cache).

    Args:
        path: Đường dẫn tới conf.json. Mặc định: <project_root>/conf/conf.json.
        reload: Bỏ qua cache, load lại từ file.

    Returns:
        AppConfig đã validate.
    """
    global _CACHE
    if _CACHE is not None and not reload:
        return _CACHE
    if path is None:
        path = _find_conf()
    cfg = AppConfig.from_file(path)
    _CACHE = cfg
    return cfg
