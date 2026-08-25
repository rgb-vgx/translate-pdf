"""VLM Adapter — gọi model đa phương thức qua endpoint tương thích OpenAI.

Implement `RegionRecognizer` (và 1 phần OcrEngine) protocol.

Dùng cho:
  - OCR full-page khi native extraction fail
  - Layout analysis (nhận diện vùng)
  - Table extraction
  - Formula recognition
  - Visual validation

Cấu hình lấy từ conf/conf.json section `vlm`.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Sequence

import httpx

from app.domain.ir.enums import ElementType, ParserTier
from app.domain.ir.geometry import BBox
from app.domain.ir.inline import Inline, InlineText
from app.domain.ir.models import Issue
from app.domain.ports import (
    ImageRef,
    LayoutRegion,
    OcrEngine,
    RegionCrop,
    RegionRecognizer,
    RegionResult,
)


def _encode_image(image: ImageRef) -> tuple[str, str]:
    """Encode ảnh sang base64. image.uri có thể là path hoặc URL."""
    path = Path(image.uri)
    suffix = path.suffix.lower()
    mime_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif"}
    mime = mime_map.get(suffix, "image/png")

    try:
        with open(image.uri, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("utf-8")
    except FileNotFoundError:
        return "", ""

    return f"data:{mime};base64,{b64}", mime


class QwenVLAdapter:
    """VLM adapter — một model, nhiều vai trò.

    implement `RegionRecognizer` + 1 phần `OcrEngine`.
    """

    kinds = frozenset({
        ElementType.FIGURE,
        ElementType.TABLE,
        ElementType.EQUATION,
        ElementType.CAPTION,
    })
    tier = ParserTier.VLM

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        prompts: dict[str, str] | None = None,
        timeout: int = 120,
    ):
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model = model
        self._endpoint = f"{self._base_url}/v1/chat/completions"
        self._prompts = prompts or {}
        self._timeout = timeout

    def _call_vlm(self, image_b64: str, prompt: str) -> str | None:
        """Gọi VLM API với ảnh + prompt."""
        payload = {
            "model": self._model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": image_b64},
                        },
                    ],
                }
            ],
            "temperature": 0.1,
            "max_tokens": 4096,
        }

        try:
            with httpx.Client(
                timeout=httpx.Timeout(self._timeout),
                verify=False,
            ) as client:
                resp = client.post(
                    self._endpoint,
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                resp.raise_for_status()
                data = resp.json()
                return data["choices"][0]["message"]["content"].strip()

        except Exception:
            return None

    def recognize(self, batch: Sequence[RegionCrop]) -> list[RegionResult]:
        """RegionRecognizer protocol."""
        results: list[RegionResult] = []

        for crop in batch:
            image_b64, _ = _encode_image(crop.image)
            if not image_b64:
                results.append(
                    RegionResult(
                        element_id=crop.element_id,
                        kind=ElementType.UNKNOWN,
                        confidence=0.0,
                        model=self._model,
                    )
                )
                continue

            # Chọn prompt theo kind
            kind_str = crop.context.get("prompt_key", "")
            prompt = self._prompts.get(kind_str, self._prompts.get("ocr", "Describe this image."))

            output = self._call_vlm(image_b64, prompt)
            if output is None:
                results.append(
                    RegionResult(
                        element_id=crop.element_id,
                        kind=ElementType.UNKNOWN,
                        confidence=0.0,
                        model=self._model,
                    )
                )
                continue

            results.append(
                RegionResult(
                    element_id=crop.element_id,
                    kind=crop.context.get("expected_kind", ElementType.PARAGRAPH),
                    content=[InlineText(text=output)],
                    confidence=0.85,
                    model=self._model,
                    raw={"output": output, "prompt": prompt},
                )
            )

        return results

    def ocr_page(self, image: ImageRef) -> str | None:
        """OCR toàn trang — tiện ích."""
        image_b64, _ = _encode_image(image)
        if not image_b64:
            return None
        prompt = self._prompts.get("ocr", "Hãy thực hiện OCR cho ảnh này...")
        return self._call_vlm(image_b64, prompt)

    def analyze_layout(self, image: ImageRef) -> list[LayoutRegion] | None:
        """Phân tích layout — trả về list region."""
        image_b64, _ = _encode_image(image)
        if not image_b64:
            return None
        prompt = self._prompts.get("layout_analysis", "")
        output = self._call_vlm(image_b64, prompt)
        if not output:
            return None

        # Parse JSON từ output nếu có
        try:
            import json
            data = json.loads(output)
            if isinstance(data, list):
                regions = []
                for item in data:
                    b = item.get("bbox", [0, 0, 0, 0])
                    regions.append(
                        LayoutRegion(
                            index=item.get("index", 0),
                            label=item.get("label", "text"),
                            bbox=BBox(x0=b[0], y0=b[1], x1=b[2], y1=b[3]),
                            order=item.get("order", 0),
                            score=item.get("score", 0.85),
                        )
                    )
                return regions
        except (json.JSONDecodeError, KeyError, TypeError):
            pass

        return None
