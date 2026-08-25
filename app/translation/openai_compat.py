"""TranslationProvider cho mọi API tương thích OpenAI chat-completions.

Adapter này không gắn với một nhà cung cấp cụ thể — nó chỉ cần một endpoint
`{base_url}/v1/chat/completions` nhận payload OpenAI. Đã chạy với:
  - LLM local qua proxy OpenAI-compatible (mimo-v2.5, base_url .../v1)
  - API đám mây bất kỳ expose chat-completions

Đây là hiện thân của P2: đổi nhà cung cấp là đổi config, không sửa kiến trúc.

Dùng ThreadPoolExecutor để gửi N request song song, chung một httpx.Client
để giữ HTTP keep-alive cho cả batch.
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Sequence

import httpx

from app.domain.ir.enums import IssueCode, Severity
from app.domain.ir.models import Issue
from app.domain.ports import (
    TranslationConfig,
    TranslationProvider,
    TranslationUnit,
    TranslatedUnit,
)

SYSTEM_PROMPT = """Bạn là dịch giả tài liệu học thuật chuyên ngành. Dịch từ {source_lang} sang {target_lang}.

NGUYÊN TẮC:
1. Dịch CHÍNH XÁC, giữ nguyên thuật ngữ chuyên ngành.
2. KHÔNG tóm tắt, không diễn giải, không thêm bớt nội dung.
3. Giữ nguyên các token đặc biệt có dạng ⟦XN⟧ (placeholder) — KHÔNG được sửa, xoá hoặc thay đổi chúng.
4. Giữ nguyên số liệu, tên riêng, viết tắt.
5. Duy trì cấu trúc câu học thuật, xuống dòng hợp lý.
6. Nếu đoạn văn chứa công thức hoặc code trong token ⟦XN⟧, bỏ qua chúng.
7. Không thêm lời dẫn, không thêm chú thích — CHỈ trả về bản dịch thuần.
8. Giữ nguyên định dạng markdown nếu có (in đậm, in nghiêng)."""


class OpenAICompatTranslator:
    """TranslationProvider cho API tương thích OpenAI, có concurrent batch.

    Gửi song song N request qua ThreadPoolExecutor.
    Dùng CHUNG một httpx.Client để giữ HTTP keep-alive.
    """

    name = "openai-compat"

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        proxy: str | None = None,
        timeout: int = 120,
        max_concurrency: int = 6,
        max_tokens: int = 4096,
        verify_tls: bool | None = None,
    ):
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model = model
        self._endpoint = f"{self._base_url}/v1/chat/completions"
        self._timeout = timeout
        self._max_concurrency = max_concurrency
        self._max_tokens = max_tokens
        # Chỉ bỏ xác thực TLS khi gọi http:// (endpoint local). Với https thì
        # verify=False biến MITM thành chuyện vặt, không được im lặng bật.
        self._verify_tls = (
            verify_tls if verify_tls is not None else not self._base_url.startswith("http://")
        )

    def translate(
        self, batch: Sequence[TranslationUnit], cfg: TranslationConfig
    ) -> list[TranslatedUnit]:
        n_total = len(batch)
        results: list[TranslatedUnit] = [None] * n_total  # placeholder

        # Tách units cần dịch và không cần dịch
        to_translate: list[tuple[int, TranslationUnit]] = []
        for idx, unit in enumerate(batch):
            if unit.do_not_translate:
                results[idx] = TranslatedUnit(id=unit.id, text=unit.text)
            else:
                to_translate.append((idx, unit))

        if not to_translate:
            return results

        # Dùng chung một HTTP session, chạy concurrent
        with httpx.Client(
            timeout=httpx.Timeout(self._timeout),
            verify=self._verify_tls,
            trust_env=False,
        ) as client:

            def _work(item: tuple[int, TranslationUnit]) -> tuple[int, TranslatedUnit]:
                idx, unit = item
                translated = self._translate_one(client, unit, cfg)
                issues: list[Issue] = []
                if translated is None:
                    issues.append(
                        Issue(
                            code=IssueCode.TRANSLATION_FAILED,
                            severity=Severity.ERROR,
                            message=f"Translation failed for {unit.id}",
                        )
                    )
                    translated = unit.text
                return idx, TranslatedUnit(
                    id=unit.id,
                    text=translated,
                    issues=issues,
                )

            with ThreadPoolExecutor(max_workers=self._max_concurrency) as pool:
                futures = [pool.submit(_work, item) for item in to_translate]
                done = 0
                for future in as_completed(futures):
                    idx, translated = future.result()
                    results[idx] = translated
                    done += 1
                    if done % 20 == 0 or done == len(to_translate):
                        print(f"   Translated: {done}/{len(to_translate)}")

        # Đảm bảo không có None
        for i, r in enumerate(results):
            if r is None:
                results[i] = TranslatedUnit(id=batch[i].id, text=batch[i].text)

        return results

    def _translate_one(
        self, client: httpx.Client, unit: TranslationUnit, cfg: TranslationConfig
    ) -> str | None:
        system = SYSTEM_PROMPT.format(
            source_lang=cfg.source_lang or "en",
            target_lang=cfg.target_lang or "vi",
        )

        user_message = unit.text
        # KHÔNG trộn context vào user_message — LLM sẽ dịch cả context.
        # Context được truyền qua logical_path trong data structure,
        # và sẽ được dùng để validate sau này.
        # Thay vào đó, thêm doc_title vào system prompt nếu có:
        system = system
        if unit.doc_title:
            lines = system.split('\n')
            lines.insert(1, f"\nĐây là đoạn trích từ tài liệu: \"{unit.doc_title}\"")
            system = '\n'.join(lines)

        payload = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_message},
            ],
            "temperature": cfg.temperature or 0.0,
            "max_tokens": self._max_tokens,
            "stream": False,
        }

        attempts = max(1, (cfg.max_retries or 0) + 1)
        last_err: Exception | None = None
        for attempt in range(attempts):
            try:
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
                msg = data["choices"][0]["message"]

                # Model có reasoning (mimo, deepseek-r1...) trả `reasoning` RIÊNG
                # với `content`. Chỉ lấy content; reasoning là suy nghĩ nội bộ,
                # đưa vào bản dịch là hỏng.
                content = msg.get("content")
                if not content:
                    finish = data["choices"][0].get("finish_reason")
                    raise ValueError(
                        f"content rỗng (finish_reason={finish!r}) — "
                        f"có thể bị cắt do max_tokens hoặc model chỉ trả reasoning"
                    )
                return content.strip()
            except Exception as e:  # noqa: BLE001 — lỗi nào cũng retry rồi báo cáo
                last_err = e
                if attempt + 1 < attempts:
                    time.sleep(0.5 * (2**attempt))

        import sys

        print(f"  API error for {unit.id} sau {attempts} lần thử: {last_err!r}", file=sys.stderr)
        return None
