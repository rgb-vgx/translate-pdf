"""PDF Translation Pipeline — điều phối end-to-end.

Flow:
  load_config()
  >> mở PDF
  >> inspect + classify (document understanding)
  >> extract native (từng trang)
  >> build IR + reading order (với profile từ classifier)
  >> protect content
  >> segment → translate (DeepSeek-V4-Flash)
  >> restore placeholders → TranslatedIR
  >> layout calculation
  >> render PDF (Strategy A/B)

Hiện tại: synchronous pipeline, chạy CLI.
Tương lai: chuyển thành async + Dramatiq job queue.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Sequence

import pymupdf

from app.domain.ir.enums import (
    NON_TRANSLATABLE_TYPES,
    ElementType,
)
from app.domain.ir.inline import InlineText, plain_text
from app.domain.ir.models import DocumentIR
from app.domain.ports import (
    RenderConfig,
    TranslationConfig as DomainTranslationConfig,
    TranslationUnit,
    TranslatedUnit,
)
from app.infrastructure.config import load_config
from app.parsers.builder import build_ir
from app.parsers.pdf.tables import find_table_regions
from app.parsers.pdf.extractor import PyMuPDFExtractor, PyMuPDFPageSource
from app.rendering.pdf.renderer import StrategyARenderer, StrategyBRenderer
from app.rendering.engine import ColumnFlowLayoutEngine
from app.validation import (
    PreRenderValidator,
    TranslationQaValidator,
    render_report,
    report_dict,
)
from app.translation.placeholders import protect, restore, check_translation
from app.translation.openai_compat import OpenAICompatTranslator
from app.domain.document.inspector import inspect
from app.domain.document.classifier import classify_to_profile


def run_pipeline(
    input_pdf: str,
    output_pdf: str | None = None,
    *,
    source_lang: str = "en",
    target_lang: str = "vi",
    conf_path: str | None = None,
    strategy: str = "auto",
    skip_translation: bool = False,
    debug: bool = False,
    max_loops: int = 1,
) -> dict:
    """Chạy toàn bộ pipeline dịch PDF.

    Args:
        input_pdf: Đường dẫn file PDF đầu vào.
        output_pdf: Đường dẫn file PDF đầu ra.
        source_lang: Ngôn ngữ nguồn.
        target_lang: Ngôn ngữ đích.
        conf_path: Đường dẫn conf.json.
        strategy: Chiến lược render ("auto", "A", "B").
        skip_translation: Chỉ extract + build IR, không dịch.
        debug: In thêm debug info.
        max_loops: Số lần retry tối đa khi VLM phát hiện lỗi (1 = chạy 1 lần, không loop).

    Returns:
        Dict chứa kết quả và thống kê.
    """
    # ---------------------------------------------------------------
    # 1. Load config & setup
    # ---------------------------------------------------------------
    cfg = load_config(conf_path)

    t_cfg = DomainTranslationConfig(
        source_lang=source_lang,
        target_lang=target_lang,
        temperature=cfg.translation.default_params.get("temperature", 0.0),
        max_retries=cfg.translation.max_retries,
        concurrency=cfg.translation.concurrency,
    )

    # ---------------------------------------------------------------
    # 2. Mở PDF
    # ---------------------------------------------------------------
    doc = pymupdf.open(input_pdf)
    src = PyMuPDFPageSource(doc)
    extractor = PyMuPDFExtractor()

    print(f"📄 PDF: {input_pdf}")
    print(f"📃 Pages: {src.page_count()}")
    print(f"🌐 {source_lang} → {target_lang}")
    print()

    # ---------------------------------------------------------------
    # 3. Inspect + Classify (Document Understanding)
    # ---------------------------------------------------------------
    print("🔍 Extracting text...")
    raw_pages = []
    for i in range(src.page_count()):
        raw = extractor.extract(src, i)
        raw_pages.append(raw)
        if debug or i < 3:
            print(f"   Page {i}: {raw.char_count} chars, {len(raw.blocks)} blocks")

    print("🔎 Inspecting document...")
    inspection = inspect(raw_pages)
    profile, primary = classify_to_profile(inspection)
    print(f"   Classification: {primary.value}")
    print(f"   LaTeX origin: {profile.latex_origin:.2f}, Academic: {profile.academic_score:.2f}")
    print(f"   Scanned ratio: {profile.scanned_page_ratio:.2f}")
    if debug:
        print(f"   Signals: {profile.signals}")

    # ---------------------------------------------------------------
    # 5. Build IR + reading order
    # ---------------------------------------------------------------
    print("🧠 Building IR + reading order...")
    table_regions = {i: find_table_regions(doc[i]) for i in range(src.page_count())}
    ir = build_ir(raw_pages, source_filename=Path(input_pdf).name, profile=profile,
                  table_regions=table_regions)
    elements_in_order = list(ir.in_reading_order())
    print(f"   Elements: {len(ir.elements)}")

    # Show element type distribution
    type_counts = {}
    for e in elements_in_order:
        t = e.type.value
        type_counts[t] = type_counts.get(t, 0) + 1
    print(f"   Types: {', '.join(f'{k}={v}' for k, v in sorted(type_counts.items()))}")

    if debug:
        for e in elements_in_order[:10]:
            txt = e.text[:60] if hasattr(e, 'text') else str(e.type)
            lvl = f" [lvl {e.level}]" if hasattr(e, 'level') and e.level else ""
            print(f"     [{e.reading_order}] {e.type.value:15s}{lvl} '{txt}'")

    # If skip_translation, just return IR stats
    if skip_translation:
        doc.close()
        return {
            "input": input_pdf,
            "output": "",
            "pages": len(ir.pages),
            "elements": len(ir.elements),
            "types": type_counts,
            "classification": primary.value,
        }

    # ---------------------------------------------------------------
    # 6. Protect + segment
    # ---------------------------------------------------------------
    print("🛡️ Protecting content...")
    units: list[TranslationUnit] = []
    protected_registry: dict[str, dict] = {}

    for elem in elements_in_order:
        if not hasattr(elem, "content") or not elem.content:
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

    non_empty = [u for u in units if u.text.strip()]
    print(f"   Units: {len(non_empty)} (to translate: {sum(1 for u in non_empty if not u.do_not_translate)})")

    # ---------------------------------------------------------------
    # 7. Translate
    # ---------------------------------------------------------------
    print("🌍 Translating (concurrent)...")
    translator = OpenAICompatTranslator(
        base_url=cfg.translation.base_url,
        api_key=cfg.translation.api_key,
        model=cfg.translation.model,
        proxy=None,
        timeout=cfg.translation.timeout_seconds,
        max_concurrency=cfg.translation.concurrency or 6,
    )

    translated_units = translator.translate(units, t_cfg)

    vi_count = sum(1 for u in translated_units if any(ord(c) > 0x00FF for c in u.text[:50]))
    print(f"   Translated: {len(translated_units)} units ({vi_count} contain Vietnamese)")

    # ---------------------------------------------------------------
    # 8. Restore placeholders → TranslatedIR
    # ---------------------------------------------------------------
    print("🔧 Restoring placeholders...")
    translated_ir_raw = ir.model_dump(mode="json")
    issues = []
    restore_count = 0

    unit_map = {u.id: u for u in units}

    for t_unit in translated_units:
        if t_unit.issues:
            issues.extend(t_unit.issues)

        if t_unit.id not in ir.elements:
            continue

        orig_unit = unit_map.get(t_unit.id)
        if orig_unit and orig_unit.do_not_translate:
            continue

        if not t_unit.text.strip():
            continue

        elem_data = translated_ir_raw["elements"][t_unit.id]

        reg_info = protected_registry.get(t_unit.id)
        if reg_info:
            # KHÔNG đặt tên `result`: biến đó đang giữ kết quả của pipeline và
            # bị ghi đè ở đây, khiến cuối hàm `"vlm_findings" not in result` gặp
            # một RestoreResult -> TypeError sau khi PDF ĐÃ ghi xong.
            restore_result = restore(reg_info["protected"], t_unit.text, target_lang=target_lang)
            restored_content = restore_result.content
            if restore_result.issues:
                issues.extend(restore_result.issues)
        else:
            restored_content = [InlineText(text=t_unit.text)]

        content_json = []
        for r in restored_content:
            if isinstance(r, InlineText):
                content_json.append({"kind": "text", "text": r.text})
            else:
                content_json.append(r.model_dump(mode="json"))
        elem_data["content"] = content_json

        restore_count += 1

    translated_ir = DocumentIR.model_validate(translated_ir_raw)

    # ---------------------------------------------------------------
    # 9. Layout calculation (nếu dùng Strategy B)
    # ---------------------------------------------------------------
    print("📐 Calculating layout...")
    if output_pdf is None:
        in_path = Path(input_pdf)
        output_pdf = str(in_path.parent / f"{in_path.stem}_translated{in_path.suffix}")

    render_cfg = RenderConfig(target_lang=target_lang)

    use_strategy_b = strategy in ("auto", "B")
    layout_plan = None

    if use_strategy_b:
        try:
            layout_engine = ColumnFlowLayoutEngine()
            layout_plan = layout_engine.plan(translated_ir, render_cfg)
            if layout_plan.issues:
                print(f"   Layout issues: {len(layout_plan.issues)}")
            if layout_plan.extra_pages:
                print(f"   Extra pages needed: {len(layout_plan.extra_pages)}")
        except Exception as e:
            print(f"   ⚠️ Layout engine error: {e}, falling back to Strategy A")
            use_strategy_b = False

    # ---------------------------------------------------------------
    # 9b. Pre-render validation (docs/08 §2)
    #
    # Chạy TRƯỚC khi vẽ: lỗi bắt ở đây còn kịp nới lỏng, đẩy tràn hoặc dịch
    # lại, còn bắt sau khi render thì đã tốn cả lượt vẽ.
    # ---------------------------------------------------------------
    print("🧪 Pre-render checks...")
    pre_issues = list(TranslationQaValidator().validate(ir, translated_ir))
    if layout_plan is not None:
        pre_issues += PreRenderValidator(glyph_check=_glyph_check).validate(
            ir, translated_ir, layout_plan, render_cfg
        )
    issues.extend(pre_issues)
    _print_issue_summary(pre_issues)

    # ---------------------------------------------------------------
    # 10. Render
    #
    # Vẫn vẽ dù pre_issues có ERROR. docs/08 §5.4: LUÔN cho tải file kèm
    # report trung thực — giữ file lại không giúp ai, nói rõ trang nào hỏng
    # thì có.
    # ---------------------------------------------------------------
    print("🎨 Rendering...")

    doc.close()
    source_for_render = pymupdf.open(input_pdf)

    if use_strategy_b:
        renderer = StrategyBRenderer()
    else:
        renderer = StrategyARenderer()

    report = renderer.render(
        translated_ir,
        plan=layout_plan,
        cfg=render_cfg,
        output_path=output_pdf,
        source_doc=source_for_render,
    )
    source_for_render.close()

    # ---------------------------------------------------------------
    # 11. Agent Loop: VLM Review + Retry (nếu max_loops > 1)
    # ---------------------------------------------------------------
    if max_loops > 1 and cfg.vlm and cfg.vlm.base_url and cfg.vlm.api_key:
        print(f"\n{'='*60}")
        print(f"  🤖 AGENT LOOP: {max_loops} retries tối đa")
        print(f"{'='*60}")

        from app.pipeline.agent_loop import AgentLoopPipeline

        agent = AgentLoopPipeline(max_loops=max_loops, conf_path=conf_path)

        # Tạo state tối thiểu cho agent loop
        from app.pipeline.agent_loop import PipelineState
        state = PipelineState(
            input_pdf=input_pdf,
            output_pdf=output_pdf,
            config=cfg,
            profile=profile,
            ir=translated_ir,
            translated_units=translated_units,
            strategy="B" if use_strategy_b else "A",
            max_retries=max_loops,
        )

        loop_result = agent.run(
            input_pdf, output_pdf,
            source_lang=source_lang,
            target_lang=target_lang,
            strategy=strategy,
            debug=debug,
        )

        # Nếu agent loop chạy được thì dùng kết quả từ nó
        if loop_result.get("loops", 0) > 0:
            # Merge kết quả
            vlm_findings = loop_result.get("vlm_findings", [])
            vlm_issues_count = loop_result.get("vlm_errors", 0)
            result = loop_result
            result["issues"] = len(issues) + loop_result.get("vlm_errors", 0)
        else:
            vlm_findings = []
            vlm_issues_count = 0

    else:
        # VLM single-shot review (original behavior)
        # `result` chỉ được gán trong nhánh agent-loop ở trên. Không khởi tạo ở
        # đây thì mọi lần chạy không dùng agent-loop (hoặc VLM review lỗi) đều
        # kết thúc bằng UnboundLocalError — SAU KHI PDF đã ghi xong, nên người
        # dùng thấy "❌ Lỗi" dù file đã nằm trên đĩa.
        result: dict = {}
        vlm_findings: list = []
        vlm_issues_count = 0
        try:
            if cfg.vlm and cfg.vlm.base_url and cfg.vlm.api_key:
                print("🔎 VLM visual review...")
                from app.validation.vlm_review import VlmReviewer

                reviewer = VlmReviewer(
                    base_url=cfg.vlm.base_url,
                    api_key=cfg.vlm.api_key,
                    model=cfg.vlm.model,
                    timeout=60,
                )

                # Review trang đầu và cuối (hoặc tất cả nếu ít trang)
                review_pages = list(range(min(len(ir.pages), 3)))
                if len(ir.pages) > 5:
                    review_pages.extend([len(ir.pages) - 1])

                vlm_issues, vlm_summary = reviewer.review_document(
                    input_pdf, output_pdf,
                    pages=review_pages,
                    dpi=100,
                )
                issues.extend(vlm_issues)
                vlm_issues_count = len(vlm_issues)
                vlm_findings = vlm_summary

                if vlm_summary.get("errors", 0) > 0:
                    print(f"   ⚠️ VLM tìm thấy {vlm_summary['errors']} lỗi!")
                    for t, c in vlm_summary.get("by_type", {}).items():
                        print(f"      {t}: {c}")
                else:
                    print(f"   ✅ VLM: không phát hiện lỗi ({len(review_pages)} trang checked)")
        except Exception as e:
            print(f"   ⚠️ VLM review error (non-fatal): {e}")

    # ---------------------------------------------------------------
    # 11b. Post-render validation + Quality Score (docs/08 §3, §5)
    # ---------------------------------------------------------------
    print("🧮 Post-render checks + scoring...")
    quality, quality_issues = _score_output(
        src_ir=ir,
        tgt_ir=translated_ir,
        output_pdf=output_pdf,
        source_pdf=input_pdf,
        issues=issues,
    )
    issues = quality_issues
    quality_path = Path(output_pdf).with_suffix(".quality.json")
    with open(quality_path, "w", encoding="utf-8") as f:
        json.dump(report_dict(quality, issues), f, indent=2, ensure_ascii=False)

    # ---------------------------------------------------------------
    # 12. Done
    # ---------------------------------------------------------------
    print()
    print(render_report(quality, issues))
    print(f"   Quality: {quality_path}")
    print(f"✅ Done! Output: {output_pdf}")
    print(f"📊 Stats:")
    print(f"   Pages: {len(ir.pages)}")
    print(f"   Elements: {len(ir.elements)}")
    print(f"   Translated: {restore_count}")
    print(f"   Issues: {len(issues)} (VLM: {vlm_issues_count})")
    print(f"   Strategy: {'B' if use_strategy_b else 'A'}")
    if max_loops > 1:
        print(f"   Loops: {result.get('loops', 1)}/{max_loops}")

    # Build final result dict
    if "vlm_findings" not in result or not result.get("vlm_findings"):
        result = {
            "input": input_pdf,
            "output": output_pdf,
            "pages": len(ir.pages),
            "elements": len(ir.elements),
            "translated": restore_count,
            "issues": len(issues),
            "vlm_issues": vlm_issues_count,
            "vlm_findings": vlm_findings,
            "strategy": "B" if use_strategy_b else "A",
            "classification": primary.value,
            "loops": 1,
            "max_loops": max_loops,
        }
    result["quality"] = report_dict(quality, issues)
    result["verdict"] = quality.verdict
    result["overall"] = quality.overall

    # Lưu IR ra JSON để debug
    ir_path = Path(output_pdf).with_suffix(".ir.json")
    with open(ir_path, "w", encoding="utf-8") as f:
        json.dump(translated_ir.model_dump(mode="json"), f, indent=2, ensure_ascii=False)
    print(f"   IR: {ir_path}")

    return result


# =========================================================================== #
# Validation & scoring — ráp nối, KHÔNG chứa logic kiểm tra
#
# Mọi luật kiểm nằm trong app/validation. Ở đây chỉ TIÊM phụ thuộc vào: đây là
# tầng orchestrator, tầng duy nhất được phép biết cả app.parsers, app.rendering
# lẫn app.validation cùng lúc. Nhờ vậy round-trip check đọc lại PDF được mà
# app.validation không phải import app.parsers — contract kiến trúc còn nguyên.
# =========================================================================== #


def _glyph_check(style, text):
    """Bọc `resolve_font` cho vừa chữ ký `GlyphCheck` của PreRenderValidator."""
    from app.rendering.fonts import resolve_font

    return resolve_font(style, text, lang="vi").issues


def _print_issue_summary(issues, limit: int = 3) -> None:
    if not issues:
        print("   ✅ không có vấn đề")
        return
    counts: dict[str, int] = {}
    for i in issues:
        counts[i.code.value] = counts.get(i.code.value, 0) + 1
    top = sorted(counts.items(), key=lambda kv: -kv[1])
    print(f"   ⚠️  {len(issues)} vấn đề: " + ", ".join(f"{k}×{v}" for k, v in top[:limit]))


def _score_output(*, src_ir, tgt_ir, output_pdf: str, source_pdf: str, issues: list):
    """Chạy hai validator hậu-render rồi chấm điểm. Trả về (QualityScore, issues).

    Round-trip và post-render dùng CHUNG một lần đọc lại PDF: mở và parse cùng
    một file hai lần tốn đúng bằng một lần parse thừa.

    Lỗi ở đây không được làm hỏng cả lần chạy — PDF đã nằm trên đĩa rồi. Đo
    không được thì nói là không đo được, chứ không ném ra ngoài.
    """
    from app.validation import (
        DeterministicScorer,
        PostRenderValidator,
        RoundtripValidator,
        pymupdf_reparse,
    )

    all_issues = list(issues)
    try:
        source_size = Path(source_pdf).stat().st_size
    except OSError:
        source_size = 0

    try:
        roundtrip = RoundtripValidator(pymupdf_reparse, output_pdf)
        all_issues += roundtrip.validate(src_ir, tgt_ir)
        post = PostRenderValidator(
            pymupdf_reparse, output_pdf,
            source_size=source_size,
            reparsed=roundtrip.reparsed(),
        )
        all_issues += post.validate(src_ir, tgt_ir)
    except Exception as e:  # noqa: BLE001 — PDF đã ghi xong, không được ném ra
        print(f"   ⚠️ không đọc lại được PDF đầu ra ({e}) — bỏ qua check hậu-render")

    scorer = DeterministicScorer(measured_glyphs=True)
    return scorer.score(src_ir, tgt_ir, all_issues), all_issues
