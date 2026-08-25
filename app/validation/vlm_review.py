"""VLM Visual Reviewer — dùng Qwen3-VL-32B-AWQ đánh giá chất lượng output.

Flow:
  pipeline chạy xong → render ảnh gốc + ảnh dịch từng trang
  → gửi cặp ảnh cho VLM
  → VLM trả về structured findings
  → tổng hợp vào report
"""

from __future__ import annotations

import json
import os
import base64
import tempfile
from pathlib import Path
from typing import Sequence

import httpx

from app.domain.ir.enums import Severity
from app.domain.ir.models import Issue


# Prompt cho VLM visual validation
VISUAL_REVIEW_PROMPT = """Bạn là chuyên gia kiểm định chất lượng dịch PDF. So sánh ảnh GỐC (bên trái) và ảnh DỊCH (bên phải).

Hãy kiểm tra các lỗi sau:
1. **Text overflow**: text dịch bị tràn ra ngoài khung / bị cắt mất chữ
2. **Missing text**: vùng có text gốc nhưng bản dịch trống
3. **Text collision**: text chồng lên nhau
4. **Font lỗi**: text hiển thị dưới dạng ô vuông (tofu) hoặc ký tự lạ
5. **Broken layout**: layout bị sai lệch so với bản gốc
6. **Trang trắng**: trang trống không có nội dung

Trả về JSON array, mỗi phần tử:
{"severity": "error"|"warning"|"info", "type": "overflow"|"missing"|"collision"|"font"|"layout"|"blank", "page": int, "description": "mô tả ngắn gọn lỗi"}

Nếu không có lỗi, trả về []"""


def _encode_image(path: str) -> str | None:
    """Đọc ảnh và encode base64."""
    try:
        with open(path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("utf-8")
        return f"data:image/png;base64,{b64}"
    except Exception:
        return None


class VlmReviewer:
    """Review chất lượng output bằng VLM."""

    def __init__(self, base_url: str, api_key: str, model: str,
                 timeout: int = 60):
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model = model
        self._endpoint = f"{self._base_url}/v1/chat/completions"
        self._timeout = timeout

    def review_page_pair(
        self, original_img: str, translated_img: str, page: int
    ) -> list[dict]:
        """So sánh ảnh gốc và ảnh dịch của một trang.

        Args:
            original_img: Path tới ảnh trang gốc
            translated_img: Path tới ảnh trang dịch
            page: Số thứ tự trang

        Returns:
            List findings (mỗi finding là dict)
        """
        orig_b64 = _encode_image(original_img)
        trans_b64 = _encode_image(translated_img)

        if not orig_b64 or not trans_b64:
            return [{
                "severity": "error",
                "type": "missing",
                "page": page,
                "description": "Không đọc được ảnh để review",
            }]

        payload = {
            "model": self._model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": VISUAL_REVIEW_PROMPT},
                        {
                            "type": "image_url",
                            "image_url": {"url": orig_b64},
                        },
                        {
                            "type": "image_url",
                            "image_url": {"url": trans_b64},
                        },
                    ],
                }
            ],
            "temperature": 0.1,
            "max_tokens": 2048,
            "response_format": {"type": "json_object"},
        }

        try:
            with httpx.Client(timeout=httpx.Timeout(self._timeout),
                              verify=False) as client:
                resp = client.post(
                    self._endpoint,
                    headers={"Authorization": f"Bearer {self._api_key}",
                             "Content-Type": "application/json"},
                    json=payload,
                )
                resp.raise_for_status()
                data = resp.json()
                content = data["choices"][0]["message"]["content"].strip()
                # Parse JSON từ response
                findings = json.loads(content)
                if isinstance(findings, list):
                    for f in findings:
                        f["page"] = page
                    return findings
                return []
        except Exception as e:
            return [{
                "severity": "warning",
                "type": "review_error",
                "page": page,
                "description": f"Lỗi gọi VLM review: {e!r}",
            }]

    def review_document(
        self,
        pdf_orig: str,
        pdf_trans: str,
        pages: list[int] | None = None,
        dpi: int = 150,
    ) -> tuple[list[Issue], dict]:
        """Review toàn bộ tài liệu.

        Args:
            pdf_orig: Path PDF gốc
            pdf_trans: Path PDF đã dịch
            pages: Danh sách trang cần review (None = tất cả)
            dpi: DPI render ảnh

        Returns:
            (list[Issue], summary_dict)
        """
        import pymupdf

        doc_orig = pymupdf.open(pdf_orig)
        doc_trans = pymupdf.open(pdf_trans)

        if pages is None:
            pages = list(range(min(doc_orig.page_count, doc_trans.page_count)))

        all_findings: list[dict] = []
        issues: list[Issue] = []
        # tempfile.gettempdir() thay vì "/tmp": trên Windows đường dẫn đó
        # thành "	mplm_review" trên ổ hiện tại và mkdir thất bại.
        tmp_dir = Path(tempfile.gettempdir()) / "vlm_review"
        tmp_dir.mkdir(exist_ok=True)

        for pno in pages:
            if pno >= doc_orig.page_count or pno >= doc_trans.page_count:
                continue

            # Render ảnh
            p_orig = doc_orig[pno]
            p_trans = doc_trans[pno]

            img_orig = str(tmp_dir / f"orig_{pno}.png")
            img_trans = str(tmp_dir / f"trans_{pno}.png")

            try:
                # Dùng get_pixmap với DPI
                px = p_orig.get_pixmap(dpi=dpi)
                # Resize xuống để VLM dễ xử lý (max 1024px)
                if px.width > 1024 or px.height > 1024:
                    scale = min(1024 / px.width, 1024 / px.height)
                    from PIL import Image
                    img = Image.frombytes("RGB", [px.width, px.height], px.samples)
                    img = img.resize((int(px.width * scale), int(px.height * scale)))
                    img.save(img_orig)
                else:
                    px.save(img_orig)

                px2 = p_trans.get_pixmap(dpi=dpi)
                if px2.width > 1024 or px2.height > 1024:
                    scale2 = min(1024 / px2.width, 1024 / px2.height)
                    from PIL import Image
                    img2 = Image.frombytes("RGB", [px2.width, px2.height], px2.samples)
                    img2 = img2.resize((int(px2.width * scale2), int(px2.height * scale2)))
                    img2.save(img_trans)
                else:
                    px2.save(img_trans)
            except Exception as e:
                issues.append(Issue(
                    code="vlm_render_error",
                    severity=Severity.WARNING,
                    page=pno,
                    message=f"Không render được ảnh trang {pno}: {e}",
                ))
                continue
                continue

            # Gọi VLM review
            findings = self.review_page_pair(img_orig, img_trans, pno)

            for f in findings:
                sev = Severity.WARNING
                if f.get("severity") == "error":
                    sev = Severity.ERROR
                elif f.get("severity") == "info":
                    sev = Severity.INFO

                ftype = f.get("type", "unknown")
                # Map VLM type sang IssueCode
                code_map = {
                    "overflow": "vlm_overflow",
                    "missing": "vlm_missing_text",
                    "collision": "vlm_collision",
                    "font": "vlm_font_issue",
                    "layout": "vlm_layout_broken",
                    "blank": "vlm_blank_page",
                    "review_error": "vlm_review_error",
                }
                icode = code_map.get(ftype, "vlm_review_error")

                issues.append(Issue(
                    code=icode,
                    severity=sev,
                    page=pno,
                    message=f.get("description", ""),
                ))

            all_findings.extend(findings)

            # Dọn ảnh tạm
            try:
                os.remove(img_orig)
                os.remove(img_trans)
            except OSError:
                pass

        doc_orig.close()
        doc_trans.close()

        # Summary
        summary = {
            "total_pages_reviewed": len(pages),
            "total_findings": len(all_findings),
            "errors": sum(1 for f in all_findings if f.get("severity") == "error"),
            "warnings": sum(1 for f in all_findings if f.get("severity") == "warning"),
            "by_type": {},
        }
        for f in all_findings:
            t = f.get("type", "unknown")
            summary["by_type"][t] = summary["by_type"].get(t, 0) + 1

        return issues, summary
