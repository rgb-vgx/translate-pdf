"""AgentLoopPipeline — vòng lặp agent điều phối pipeline + VLM review + retry.

Flow:
  1. Chạy pipeline chuẩn (inspect → extract → translate → render)
  2. VLM review output
  3. Nếu có lỗi → RetryPlanner sinh actions → áp dụng vào state → re-run phần cần thiết
  4. Differential VLM review (chỉ trang lỗi)
  5. Lặp tối đa max_loops lần

PipelineState lưu state xuyên suốt các loop: IR, translated_units, strategy, font_overrides...
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

import pymupdf

from app.domain.ir.enums import NON_TRANSLATABLE_TYPES, ElementType, IssueCode, Severity
from app.domain.ir.inline import InlineText, plain_text
from app.domain.ir.models import DocumentIR, Issue
from app.domain.ports import (
    RenderConfig,
    TranslationConfig as DomainTranslationConfig,
    TranslationUnit,
    TranslatedUnit,
)
from app.infrastructure.config import AppConfig, load_config
from app.parsers.builder import build_ir
from app.parsers.pdf.tables import find_table_regions
from app.parsers.pdf.extractor import PyMuPDFExtractor, PyMuPDFPageSource
from app.rendering.pdf.renderer import StrategyARenderer, StrategyBRenderer
from app.rendering.engine import ColumnFlowLayoutEngine
from app.translation.placeholders import protect, restore
from app.translation.openai_compat import OpenAICompatTranslator
from app.domain.document.inspector import inspect
from app.domain.document.classifier import classify_to_profile
from app.validation.vlm_review import VlmReviewer

from .retry_planner import RetryAction, RetryPlanner


@dataclass
class PipelineState:
    """Lưu trạng thái pipeline giữa các loop.

    Cho phép tái sử dụng IR, translated_units thay vì extract/dịch lại từ đầu.
    """

    input_pdf: str
    output_pdf: str
    config: AppConfig

    # Immutable sau lần chạy đầu tiên
    profile: object | None = None
    ir: DocumentIR | None = None
    translated_units: list[TranslatedUnit] | None = None

    # Có thể thay đổi giữa các loop
    strategy: str = "B"
    font_overrides: dict[str, str] = field(default_factory=dict)  # element_id → font_key

    # Pages chỉ định cần re-render (set rỗng = render lại toàn bộ)
    pages_to_rerender: set[int] = field(default_factory=set)

    # Elements cần dịch lại
    elements_to_retranslate: set[str] = field(default_factory=set)
    retranslate_prompt_suffix: str = ""

    # Tracking
    retry_count: int = 0
    max_retries: int = 30
    retry_history: list[RetryAction] = field(default_factory=list)
    previous_findings: list[dict] = field(default_factory=list)
    previous_images: dict[int, str] = field(default_factory=dict)  # page → path ảnh pre-fix (differential)

    skip_translation: bool = False
    """Chỉ extract + dựng IR, không dịch và không render.

    Trước đây đây là một @property trả về hằng số False, nên cờ --skip-translation
    truyền vào bị nuốt im lặng. Chỉ có run_pipeline() ở tầng worker là còn tôn
    trọng nó, còn agent loop thì không — hai đường đi cùng một cờ cho hai hành vi
    khác nhau.
    """

    @property
    def source_lang(self) -> str:
        return self.config.translation.source_lang

    @property
    def target_lang(self) -> str:
        return self.config.translation.target_lang

    @property
    def debug(self) -> bool:
        return False


def _build_translation_cfg(cfg: AppConfig) -> DomainTranslationConfig:
    return DomainTranslationConfig(
        source_lang=cfg.translation.source_lang,
        target_lang=cfg.translation.target_lang,
        temperature=cfg.translation.default_params.get("temperature", 0.0),
        max_retries=cfg.translation.max_retries,
        concurrency=cfg.translation.concurrency,
    )


def _render_page_images(
    pdf_path: str,
    pages: list[int],
    dpi: int = 100,
    out_dir: str | None = None,
) -> dict[int, str]:
    """Render PDF pages ra ảnh PNG, trả về {page: path}."""
    if out_dir is None:
        out_dir = tempfile.mkdtemp(prefix="vlm_img_")

    doc = pymupdf.open(pdf_path)
    result = {}
    for pno in pages:
        if pno >= doc.page_count:
            continue
        page = doc[pno]
        px = page.get_pixmap(dpi=dpi)
        # Resize nếu quá lớn (VLM constraint)
        if px.width > 1024 or px.height > 1024:
            scale = min(1024 / px.width, 1024 / px.height)
            from PIL import Image
            img = Image.frombytes("RGB", [px.width, px.height], px.samples)
            img = img.resize((int(px.width * scale), int(px.height * scale)))
            path = os.path.join(out_dir, f"page_{pno}.png")
            img.save(path)
        else:
            path = os.path.join(out_dir, f"page_{pno}.png")
            px.save(path)
        result[pno] = path
    doc.close()
    return result


class AgentLoopPipeline:
    """Pipeline với agent loop retry.

    Usage:
        loop = AgentLoopPipeline(max_loops=30)
        result = loop.run("input.pdf", "output.pdf")
    """

    def __init__(self, max_loops: int = 30, conf_path: str | None = None):
        self.max_loops = max_loops
        self.conf_path = conf_path
        self._cfg: AppConfig | None = None

    @property
    def cfg(self) -> AppConfig:
        if self._cfg is None:
            self._cfg = load_config(self.conf_path)
        return self._cfg

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    def run(
        self,
        input_pdf: str,
        output_pdf: str | None = None,
        *,
        source_lang: str = "en",
        target_lang: str = "vi",
        strategy: str = "auto",
        debug: bool = False,
    ) -> dict:
        """Chạy pipeline với agent loop.

        Returns:
            Dict với kết quả, thống kê loop, findings.
        """
        state = self._init_state(input_pdf, output_pdf, source_lang, target_lang, strategy)

        for loop in range(self.max_loops):
            print(f"\n{'─'*60}")
            print(f"  🔁 Loop {loop + 1}/{self.max_loops}")
            print(f"{'─'*60}")

            if loop == 0:
                # Lần đầu: chạy full pipeline
                result = self._run_pipeline(state, debug=debug)
            else:
                # Các lần sau: chỉ re-translate + re-render trang lỗi
                result = self._retry_pipeline(state, debug=debug)

            if result is None:
                print("  ⚠️ Pipeline trả về None, dừng loop")
                break

            # VLM review
            findings = self._vlm_review_loop(state, result["output"], loop, debug=debug)

            if not findings:
                print(f"\n  ✅ Loop {loop + 1}: không phát hiện lỗi!")
                state.retry_count = loop + 1
                return self._build_final_result(result, state, findings)

            # RetryPlanner quyết định actions
            planner = RetryPlanner(max_loops=self.max_loops)
            actions = planner.plan(
                findings,
                loop_count=loop,
                current_strategy=state.strategy,
                previous_actions=state.retry_history[-5:] if state.retry_history else None,
            )

            if not planner.should_continue(actions, loop):
                print(f"\n  ⚠️ Loop {loop + 1}: hết actions hoặc đạt max loops")
                state.retry_count = loop + 1
                return self._build_final_result(result, state, findings)

            # Apply actions vào state
            print(f"\n  🛠️  Fix actions ({len(actions)}):")
            print(planner.summarize_actions(actions))
            self._apply_actions(actions, state)
            state.retry_history.append(actions)
            state.previous_findings = findings

            # Lưu ảnh pre-fix cho differential review
            review_pages = sorted({f.get("page") for f in findings if "page" in f})
            state.previous_images = _render_page_images(result["output"], review_pages, dpi=100)

            state.retry_count = loop + 1

        # Hết max loops
        print(f"\n{'='*60}")
        print(f"  ⚠️ ĐẠT MAX LOOPS ({self.max_loops})")
        print(f"{'='*60}")

        return self._build_final_result(result, state, findings)

    # ------------------------------------------------------------------ #
    # Internal: initialize state
    # ------------------------------------------------------------------ #

    def _init_state(
        self,
        input_pdf: str,
        output_pdf: str | None,
        source_lang: str,
        target_lang: str,
        strategy: str,
    ) -> PipelineState:
        if output_pdf is None:
            inp = Path(input_pdf)
            output_pdf = str(inp.parent / f"{inp.stem}_translated{inp.suffix}")

        # Override config languages nếu cần
        cfg = self.cfg
        if source_lang != "en":
            cfg.translation.source_lang = source_lang
        if target_lang != "vi":
            cfg.translation.target_lang = target_lang

        use_strategy_b = strategy in ("auto", "B")

        return PipelineState(
            input_pdf=input_pdf,
            output_pdf=output_pdf,
            config=cfg,
            strategy="B" if use_strategy_b else "A",
            max_retries=self.max_loops,
        )

    # ------------------------------------------------------------------ #
    # Internal: run full pipeline
    # ------------------------------------------------------------------ #

    def _run_pipeline(self, state: PipelineState, *, debug: bool = False) -> dict | None:
        """Chạy pipeline từ đầu (inspect → extract → translate → render)."""
        cfg = state.config
        input_pdf = state.input_pdf
        doc = pymupdf.open(input_pdf)
        src = PyMuPDFPageSource(doc)
        extractor = PyMuPDFExtractor()

        print(f"\n📄 PDF: {input_pdf}")
        print(f"📃 Pages: {src.page_count()}")
        print(f"🌐 {cfg.translation.source_lang} → {cfg.translation.target_lang}")

        # --- Extract ---
        # Extract TRƯỚC inspect: Inspector nhận RawExtraction (kiểu của domain)
        # thay vì thò tay vào pymupdf.Document. Đổi lại còn bỏ được một lượt duyệt
        # toàn tài liệu.
        print("\n🔍 Extracting text...")
        raw_pages = []
        for i in range(src.page_count()):
            raw_pages.append(extractor.extract(src, i))

        # --- Inspect + Classify ---
        print("\n🔎 Inspecting document...")
        inspection = inspect(raw_pages)
        profile, primary = classify_to_profile(inspection)
        state.profile = profile
        print(f"   Classification: {primary.value}")

        # --- Build IR ---
        print("\n🧠 Building IR + reading order...")
        import sys
        table_regions = {i: find_table_regions(doc[i]) for i in range(src.page_count())}
        ir = build_ir(raw_pages, source_filename=Path(input_pdf).name, profile=profile,
                      table_regions=table_regions)
        state.ir = ir
        elements = list(ir.in_reading_order())
        print(f"   Elements: {len(ir.elements)}")

        # --- Protect + segment ---
        print("\n🛡️ Protecting content...")
        t_cfg = _build_translation_cfg(cfg)
        units, protected_registry = self._segment_elements(ir, elements, t_cfg)
        non_empty = [u for u in units if u.text.strip()]
        to_translate_count = sum(1 for u in non_empty if not u.do_not_translate)
        print(f"   Units: {len(non_empty)} (to translate: {to_translate_count})")

        # --- Translate ---
        print("\n🌍 Translating (concurrent)...")
        translator = OpenAICompatTranslator(
            base_url=cfg.translation.base_url,
            api_key=cfg.translation.api_key,
            model=cfg.translation.model,
            proxy=None,
            timeout=cfg.translation.timeout_seconds,
            max_concurrency=cfg.translation.concurrency or 6,
        )
        translated_units = translator.translate(units, t_cfg)
        state.translated_units = translated_units

        # --- Restore placeholders ---
        print("\n🔧 Restoring placeholders...")
        issues = []
        translated_ir_raw = ir.model_dump(mode="json")
        should_replace_ids = set()
        if state.elements_to_retranslate:
            should_replace_ids = state.elements_to_retranslate

        unit_map = {u.id: u for u in units}

        for t_unit in translated_units:
            if t_unit.issues:
                issues.extend(t_unit.issues)

            if t_unit.id not in ir.elements and t_unit.id not in should_replace_ids:
                continue
            if t_unit.id not in ir.elements and t_unit.id in should_replace_ids:
                # element từ retranslate có thể không nằm trong ir.elements nếu đã đổi ID
                continue

            orig_unit = unit_map.get(t_unit.id)
            if orig_unit and orig_unit.do_not_translate:
                continue
            if not t_unit.text.strip():
                continue

            elem_data = translated_ir_raw["elements"].get(t_unit.id)
            if elem_data is None:
                continue

            reg_info = protected_registry.get(t_unit.id)
            if reg_info:
                result = restore(
                    reg_info["protected"],
                    t_unit.text,
                    target_lang=cfg.translation.target_lang,
                )
                restored_content = result.content
                if result.issues:
                    issues.extend(result.issues)
            else:
                restored_content = [InlineText(text=t_unit.text)]

            content_json = []
            for r in restored_content:
                if isinstance(r, InlineText):
                    content_json.append({"kind": "text", "text": r.text})
                else:
                    content_json.append(r.model_dump(mode="json"))
            elem_data["content"] = content_json

        translated_ir = DocumentIR.model_validate(translated_ir_raw)

        # --- Layout + Render ---
        result = self._layout_and_render(state, translated_ir, issues, input_pdf)
        doc.close()
        return result

    # ------------------------------------------------------------------ #
    # Internal: retry (re-translate + re-render)
    # ------------------------------------------------------------------ #

    def _retry_pipeline(self, state: PipelineState, *, debug: bool = False) -> dict | None:
        """Chạy lại phần cần thiết dựa trên state (không extract lại)."""
        if state.ir is None or state.translated_units is None:
            return self._run_pipeline(state, debug=debug)

        cfg = state.config
        ir = state.ir
        t_cfg = _build_translation_cfg(cfg)

        # --- Re-translate nếu có element lỗi ---
        if state.elements_to_retranslate:
            print(f"\n🌍 Re-translating {len(state.elements_to_retranslate)} elements...")
            elements = list(ir.in_reading_order())
            units, protected_registry = self._segment_elements(
                ir, elements, t_cfg,
                filter_ids=state.elements_to_retranslate,
            )

            # Thêm prompt suffix nếu có
            if state.retranslate_prompt_suffix:
                for u in units:
                    if u.text:
                        u.text = f"{u.text}\n\n{state.retranslate_prompt_suffix}"

            translator = OpenAICompatTranslator(
                base_url=cfg.translation.base_url,
                api_key=cfg.translation.api_key,
                model=cfg.translation.model,
                proxy=None,
                timeout=cfg.translation.timeout_seconds,
                max_concurrency=cfg.translation.concurrency or 6,
            )
            new_translated = translator.translate(units, t_cfg)

            # Merge vào translated_units hiện tại
            unit_map = {u.id: u for u in units}
            for nt in new_translated:
                # Tìm và thay thế trong state.translated_units
                for i, old in enumerate(state.translated_units):
                    if old.id == nt.id:
                        state.translated_units[i] = nt
                        break

            # Restore placeholders cho element mới dịch
            translated_ir_raw = ir.model_dump(mode="json")
            for nt in new_translated:
                if nt.id not in translated_ir_raw["elements"]:
                    continue
                elem_data = translated_ir_raw["elements"][nt.id]
                reg_info = protected_registry.get(nt.id)
                if reg_info:
                    result = restore(
                        reg_info["protected"],
                        nt.text,
                        target_lang=cfg.translation.target_lang,
                    )
                    restored_content = result.content
                else:
                    restored_content = [InlineText(text=nt.text)]

                content_json = []
                for r in restored_content:
                    if isinstance(r, InlineText):
                        content_json.append({"kind": "text", "text": r.text})
                    else:
                        content_json.append(r.model_dump(mode="json"))
                elem_data["content"] = content_json

            updated_ir = DocumentIR.model_validate(translated_ir_raw)
            state.ir = updated_ir

        # --- Layout + Render (có thể chỉ render trang lỗi) ---
        issues: list[Issue] = []
        result = self._layout_and_render(
            state, state.ir, issues, state.input_pdf,
            only_pages=state.pages_to_rerender if state.pages_to_rerender else None,
        )
        return result

    # ------------------------------------------------------------------ #
    # Layout & Render
    # ------------------------------------------------------------------ #

    def _layout_and_render(
        self,
        state: PipelineState,
        ir: DocumentIR,
        issues: list[Issue],
        input_pdf: str,
        only_pages: set[int] | None = None,
    ) -> dict:
        """Tính layout + render PDF."""
        render_cfg = RenderConfig(target_lang=state.config.translation.target_lang)
        use_strategy_b = state.strategy == "B"
        layout_plan = None

        if use_strategy_b:
            try:
                layout_engine = ColumnFlowLayoutEngine()
                layout_plan = layout_engine.plan(ir, render_cfg)
                if layout_plan.issues:
                    print(f"   Layout issues: {len(layout_plan.issues)}")
                if layout_plan.extra_pages:
                    print(f"   Extra pages needed: {len(layout_plan.extra_pages)}")
            except Exception as e:
                print(f"   ⚠️ Layout engine error: {e}, falling back to Strategy A")
                use_strategy_b = False
                state.strategy = "A"

        source_for_render = pymupdf.open(input_pdf)

        if use_strategy_b:
            renderer = StrategyBRenderer()
        else:
            renderer = StrategyARenderer()

        # Pass font overrides nếu có
        render_kwargs = dict(
            ir=ir,
            plan=layout_plan,
            cfg=render_cfg,
            output_path=state.output_pdf,
            source_doc=source_for_render,
        )
        if state.font_overrides:
            render_kwargs["font_overrides"] = state.font_overrides

        report = renderer.render(**render_kwargs)
        source_for_render.close()

        return {
            "output": state.output_pdf,
            "pages": len(ir.pages),
            "elements": len(ir.elements),
            "issues": issues,
            "strategy": "B" if use_strategy_b else "A",
            "extra_pages": len(layout_plan.extra_pages) if layout_plan and layout_plan.extra_pages else 0,
        }

    # ------------------------------------------------------------------ #
    # VLM Review
    # ------------------------------------------------------------------ #

    def _vlm_review_loop(
        self,
        state: PipelineState,
        output_pdf: str,
        loop_count: int,
        *,
        debug: bool = False,
    ) -> list[dict]:
        """VLM review cho agent loop.

        Lần đầu: review 4 trang (0, 1, 2, last).
        Lần sau: differential review — chỉ trang lỗi từ lần trước, so sánh pre/post fix.
        """
        cfg = state.config
        if not cfg.vlm or not cfg.vlm.base_url or not cfg.vlm.api_key:
            return []

        try:
            reviewer = VlmReviewer(
                base_url=cfg.vlm.base_url,
                api_key=cfg.vlm.api_key,
                model=cfg.vlm.model,
                timeout=60,
            )

            ir = state.ir
            if ir is None:
                return []

            # Xác định trang cần review
            if loop_count == 0:
                # Lần đầu: p0, p1, p2, last
                review_pages = list(range(min(len(ir.pages), 3)))
                if len(ir.pages) > 5:
                    review_pages.append(len(ir.pages) - 1)
                print(f"\n🔎 VLM review (lần {loop_count + 1}): {review_pages}")
            else:
                # Differential: chỉ review trang bị lỗi ở lần trước
                review_pages = sorted({
                    f.get("page") for f in state.previous_findings
                    if "page" in f
                })
                if not review_pages:
                    # Fallback: review lại 4 trang
                    review_pages = list(range(min(len(ir.pages), 3)))
                    if len(ir.pages) > 5:
                        review_pages.append(len(ir.pages) - 1)
                print(f"\n🔎 VLM review differential (lần {loop_count + 1}): trang {review_pages}")

            # Render ảnh cho VLM
            all_findings = self._run_vlm_review(
                reviewer, state.input_pdf, output_pdf, review_pages,
            )

            # In kết quả
            errors = sum(1 for f in all_findings if f.get("severity") == "error")
            warnings = sum(1 for f in all_findings if f.get("severity") == "warning")
            by_type: dict[str, int] = {}
            for f in all_findings:
                t = f.get("type", "unknown")
                by_type[t] = by_type.get(t, 0) + 1

            if errors > 0 or warnings > 0:
                print(f"   ⚠️ {errors} errors, {warnings} warnings")
                for t, c in sorted(by_type.items()):
                    print(f"      {t}: {c}")
            else:
                print(f"   ✅ Không phát hiện lỗi ({len(review_pages)} trang)")

            return all_findings

        except Exception as e:
            print(f"   ⚠️ VLM review error (non-fatal): {e}")
            import traceback
            traceback.print_exc()
            return []

    def _run_vlm_review(
        self,
        reviewer: VlmReviewer,
        pdf_orig: str,
        pdf_trans: str,
        pages: list[int],
    ) -> list[dict]:
        """Chạy VLM review, trả về raw findings list."""
        import pymupdf

        doc_orig = pymupdf.open(pdf_orig)
        doc_trans = pymupdf.open(pdf_trans)

        all_findings: list[dict] = []
        tmp_dir = Path(tempfile.mkdtemp(prefix="vlm_review_"))

        for pno in pages:
            if pno >= doc_orig.page_count or pno >= doc_trans.page_count:
                continue

            # Render ảnh
            img_orig = str(tmp_dir / f"orig_{pno}.png")
            img_trans = str(tmp_dir / f"trans_{pno}.png")

            try:
                p_orig = doc_orig[pno]
                px = p_orig.get_pixmap(dpi=100)
                if px.width > 1024 or px.height > 1024:
                    scale = min(1024 / px.width, 1024 / px.height)
                    from PIL import Image
                    img = Image.frombytes("RGB", [px.width, px.height], px.samples)
                    img = img.resize((int(px.width * scale), int(px.height * scale)))
                    img.save(img_orig)
                else:
                    px.save(img_orig)

                p_trans = doc_trans[pno]
                px2 = p_trans.get_pixmap(dpi=100)
                if px2.width > 1024 or px2.height > 1024:
                    scale2 = min(1024 / px2.width, 1024 / px2.height)
                    from PIL import Image
                    img2 = Image.frombytes("RGB", [px2.width, px2.height], px2.samples)
                    img2 = img2.resize((int(px2.width * scale2), int(px2.height * scale2)))
                    img2.save(img_trans)
                else:
                    px2.save(img_trans)
            except Exception as e:
                all_findings.append({
                    "severity": "warning",
                    "type": "review_error",
                    "page": pno,
                    "description": f"Không render được ảnh: {e!r}",
                })
                continue

            # Gọi VLM
            findings = reviewer.review_page_pair(img_orig, img_trans, pno)
            all_findings.extend(findings)

        doc_orig.close()
        doc_trans.close()

        # Dọn tmp
        try:
            shutil.rmtree(tmp_dir)
        except OSError:
            pass

        return all_findings

    # ------------------------------------------------------------------ #
    # Apply retry actions
    # ------------------------------------------------------------------ #

    def _apply_actions(self, actions: list[RetryAction], state: PipelineState) -> None:
        """Apply list RetryAction vào PipelineState."""
        for action in actions:
            if action.action_type == "resize_font":
                # font_scale sẽ được layout engine xử lý ở lần render tiếp
                # Lưu params vào state để layout engine đọc
                if "font_scale" in action.params:
                    if not hasattr(state, "_font_scales"):
                        state._font_scales = {}
                    for pid in action.target_ids:
                        state._font_scales[pid] = action.params.get("font_scale", 0.92)
                # Mark affected pages để re-render
                for pid_str in action.target_ids:
                    try:
                        state.pages_to_rerender.add(int(pid_str))
                    except ValueError:
                        pass

            elif action.action_type == "re_render":
                for pid_str in action.target_ids:
                    try:
                        state.pages_to_rerender.add(int(pid_str))
                    except ValueError:
                        pass
                if "font_override" in action.params:
                    font_key = action.params["font_override"]
                    # Apply font override to all elements on these pages
                    if state.ir:
                        for elem_id, elem in state.ir.elements.items():
                            if elem.page in state.pages_to_rerender:
                                state.font_overrides[elem_id] = font_key

            elif action.action_type == "retranslate":
                for pid_str in action.target_ids:
                    try:
                        page = int(pid_str)
                        # Tìm element IDs trên trang đó
                        if state.ir:
                            for elem_id, elem in state.ir.elements.items():
                                if elem.page == page:
                                    state.elements_to_retranslate.add(elem_id)
                    except ValueError:
                        pass
                if "prompt_suffix" in action.params:
                    state.retranslate_prompt_suffix = action.params["prompt_suffix"]

            elif action.action_type == "fallback_strategy":
                print(f"   ⚠️ Fallback: Strategy {state.strategy} → A")
                state.strategy = "A"
                state.pages_to_rerender = set()  # re-render all pages

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    def _segment_elements(
        self,
        ir: DocumentIR,
        elements: list,
        t_cfg: DomainTranslationConfig,
        filter_ids: set[str] | None = None,
    ) -> tuple[list[TranslationUnit], dict[str, dict]]:
        """Segment elements thành TranslationUnits + bảo vệ placeholder."""
        units: list[TranslationUnit] = []
        protected_registry: dict[str, dict] = {}

        for elem in elements:
            if not hasattr(elem, "content") or not elem.content:
                continue
            if filter_ids is not None and elem.id not in filter_ids:
                continue

            do_not_translate = elem.type in NON_TRANSLATABLE_TYPES

            if not do_not_translate:
                protected = protect(elem.content)
                text_to_translate = protected.text
                protected_registry[elem.id] = {
                    "protected": protected,
                    "source_plain": plain_text(elem.content),
                }
            else:
                text_to_translate = plain_text(elem.content)

            unit = TranslationUnit(
                id=elem.id,
                text=text_to_translate,
                element_type=elem.type or ElementType.PARAGRAPH,
                logical_path=ir.logical_path(elem.id),
                do_not_translate=do_not_translate,
            )
            units.append(unit)

        return units, protected_registry

    @staticmethod
    def _proxy(cfg: AppConfig) -> None:
        return None

    @staticmethod
    def _build_final_result(
        result: dict,
        state: PipelineState,
        findings: list[dict],
    ) -> dict:
        """Build dict kết quả cuối cùng."""
        errors = sum(1 for f in findings if f.get("severity") == "error")
        by_type: dict[str, int] = {}
        for f in findings:
            t = f.get("type", "unknown")
            by_type[t] = by_type.get(t, 0) + 1

        return {
            "input": state.input_pdf,
            "output": state.output_pdf,
            "loops": state.retry_count,
            "max_loops": state.max_retries,
            "pages": result.get("pages", 0),
            "elements": result.get("elements", 0),
            "strategy": state.strategy,
            "strategy_changed": state.strategy != "B",
            "vlm_findings": findings,
            "vlm_errors": errors,
            "vlm_by_type": by_type,
            "retry_history": [
                {"loop": i, "actions": [a.action_type for a in actions]}
                for i, actions in enumerate(state.retry_history)
            ],
        }
