"""@ui.page('/translate/{project_id}') — the rebuilt translation workspace.

Persistent DOM, virtualized navigator, client-side ghost predictions,
non-blocking confirm. Top bar exposes dark mode toggle.

Module-level imports are kept minimal so that this file can be imported by
main.py without triggering circular imports at module load time. All
resource globals are looked up lazily inside page_translate via `from main
import ...`.
"""
from __future__ import annotations

import asyncio
import logging

log = logging.getLogger(__name__)

from nicegui import background_tasks, ui

from . import intel_panel, kg_search, predictions, segment_editor, segment_navigator, settings as ui_settings, target_search
from .state import WorkspaceState, request_kg_save
from translate_core.entity_extraction.ingest_helpers import ensure_agent
from translate_core.entity_extraction.pending_queue import append_pending
from translate_core import comments as cm
# Segment types excluded from concept promotion (noun-chunk noise). They still
# save to TM and run citation extraction. Defined at module level so tests and
# importers can reference the same vocabulary without loading the page function.
_CONCEPT_SKIP_TYPES = {
    "bibliography", "index", "bibliography_entry", "footnote",
    "book_metadata", "noise", "artist_header", "event_metadata",
    "institution_line", "festival_credit", "artwork_record",
}


# SHARED_CSS (in ui/settings.py) already contains all structural styling.
# No duplicate page-style block here.


@ui.page("/translate/{project_id}")
def page_translate(project_id: str):
    # Read live resource references from the shared state module. Using a
    # dedicated module instead of sys.modules['__main__'] works regardless of
    # whether main.py was launched as __main__ or as a uvicorn worker under
    # __mp_main__ (NiceGUI's auto-reload spawns the latter).
    import app_state
    PROJECTS_DIR = app_state.PROJECTS_DIR
    apply_colors = app_state.apply_colors
    config = app_state.config
    doc_parser = app_state.doc_parser
    glossary = app_state.glossary
    kg = app_state.kg
    load_project = app_state.load_project
    parse_lang_pair = app_state.parse_lang_pair
    qa_engine = app_state.qa_engine
    save_pair_to_tm = app_state.save_pair_to_tm
    save_project = app_state.save_project
    tm = app_state.tm

    # If init_resources hasn't completed yet (page hit during startup window),
    # tell the user instead of feeding None into the rest of the page.
    if any(x is None for x in (tm, glossary, kg, qa_engine, doc_parser,
                                 PROJECTS_DIR, apply_colors, load_project,
                                 save_project, save_pair_to_tm, parse_lang_pair, config)):
        with ui.column().classes("w-full h-screen items-center justify-center"):
            ui.icon("hourglass_empty", size="48px").props("color=primary")
            ui.label("Backend still initializing — please reload in a moment.").classes("text-lg mt-2")
        return

    # Type-narrow for the remainder of this function. The any-None guard above
    # already returned, so every reference is non-Optional from here on.
    assert (
        PROJECTS_DIR is not None and apply_colors is not None and config is not None
        and doc_parser is not None and glossary is not None and kg is not None
        and load_project is not None
        and parse_lang_pair is not None and qa_engine is not None
        and save_pair_to_tm is not None and save_project is not None
        and tm is not None
    )

    apply_colors()
    # Minimal CSS for the ghost-text dual-layer technique only. Everything else
    # is NiceGUI components letting Quasar handle dark/light styling natively.
    ui.add_head_html(f"<style>{ui_settings.SHARED_CSS}</style>")
    predictions.inject_runtime()
    ui.query(".nicegui-content").classes("p-0 gap-0")

    dm = ui_settings.install_dark_mode()

    data = load_project(project_id)
    if data is None:
        with ui.column().classes("w-full h-screen items-center justify-center"):
            ui.label("Project not found.").classes("text-red-500 text-lg")
            ui.button("← Back to projects", on_click=lambda: ui.navigate.to("/")).classes("mt-4")
        return


    # Persistence layer stores 'id' but WorkspaceState wants 'project_id'.
    # Normalize and inject the URL parameter as the canonical id.
    ws_dict = dict(data)
    ws_dict["project_id"] = project_id
    # Capture the NiceGUI Client during page construction so background tasks
    # can safely enter `with state.client:` for any UI-side mutation that fires
    # outside the original request scope.
    page_client = ui.context.client
    state = WorkspaceState(ws_dict, save_callback=save_project, client=page_client)

    deps = {
        "tm": tm,
        "glossary": glossary,
        "kg": kg,
        "qa_engine": qa_engine,
        "parse_lang_pair": parse_lang_pair,
    }

    # ------------------------------------------------------------------
    # Top bar
    # ------------------------------------------------------------------
    progress_value = {"value": state.progress()}

    # Top bar — flat-bordered QCard auto-darks. No color classes needed.
    with ui.card().classes(
        "w-full flex-row items-center justify-between rounded-none px-5 py-3 shrink-0"
    ).props("flat bordered"):
        with ui.row().classes("items-center gap-3"):
            ui.button(icon="arrow_back", on_click=lambda: ui.navigate.to("/")).props(
                "flat round dense"
            ).tooltip("Back to projects")
            with ui.column().classes("gap-0"):
                ui.label(state.filename).classes("text-sm font-bold leading-none")
                ui.label(state.lang_pair).classes("text-[10px] opacity-60")
            ui.button(
                icon="menu_book",
                on_click=lambda: _open_glossary(state, glossary, config, parse_lang_pair, kg, qa_engine, _slugify_project(state)),
            ).props("flat round dense size=sm color=grey-6").tooltip("Glossary management")
            ui.button(
                icon="rate_review",
                on_click=lambda: ui.navigate.to(f"/review/{state.project_id}"),
            ).props("flat round dense size=sm color=grey-6").tooltip("Review")

        with ui.column().classes("w-44 items-center gap-0.5"):
            progress_pct_label = ui.label(f"{int(state.progress() * 100)}%").classes(
                "text-[10px] font-bold uppercase tracking-widest opacity-70"
            )
            progress_bar = ui.linear_progress(
                value=state.progress(), color="positive"
            ).props('size="6px" :show-value="false"').classes("w-full rounded-full")
            save_label = ui.label("✓ Saved").classes(
                "text-[9px] font-bold uppercase tracking-wider text-positive"
            )
        with ui.row().classes("gap-2 items-center"):
            ui.button(icon="menu_open", on_click=lambda: drawer.toggle()).props("flat round dense color=grey-6").tooltip("Toggle side panel")
            ui_settings.dark_toggle_button(dm)
            with ui.dropdown_button("Export", icon="file_download", auto_close=True).props(
                "rounded unelevated dense color=positive"
            ):
                ui.item("Translated Book (.docx)", on_click=lambda: _open_export_dialog("target_docx"))
                ui.item("Reorganized Source (.docx)", on_click=lambda: _open_export_dialog("source_docx"))
                ui.item("Translation Memory (.tmx)", on_click=lambda: _export_tmx())
                ui.separator()
                _style_indicator = ui.label("").classes("text-xs opacity-60 px-2 py-1")
                ui.item("Change house style…", on_click=lambda: _open_change_style_dialog(state, _style_indicator))
                ui.item("Manage publisher styles…", on_click=lambda: _open_style_manager(state, _style_indicator))
                ui.item("Reconfigure language direction…", on_click=lambda: _open_relang())
            from translate_core.publisher_styles import get_style_label
            _style_indicator.set_text(f"Style: {get_style_label(state.house_style)}")

        def _open_relang():
            # Construct the client store lazily so opening the dialog (rare)
            # pays the decryption cost, not every page load.
            try:
                from translate_core.client_store import ClientStore
                cs = ClientStore()
            except Exception:
                cs = None
            _open_relang_dialog(state, config, tm, PROJECTS_DIR, client_store=cs)

    def _update_progress():
        p = state.progress()
        progress_value["value"] = p
        try:
            progress_bar.set_value(p)
            progress_pct_label.set_text(f"{int(p * 100)}%")
        except Exception:
            pass

    def _update_save_status():
        status = state.save_status
        if status == "saved":
            text, color = "✓ Saved", "text-positive"
        elif status == "saving":
            text, color = "Saving…", "text-amber-500"
        else:
            text, color = "● Unsaved", "text-grey-500"
        try:
            with state.client:
                save_label.set_text(text)
                save_label.classes(
                    remove="text-positive text-amber-500 text-grey-500",
                    add=color,
                )
        except Exception:
            pass

    state.subscribe("segments", _update_progress)
    state.subscribe("save_status", _update_save_status)
    # Fire once so the indicator reflects the initial state (usually "saved").
    _update_save_status()
    # ------------------------------------------------------------------
    # Right drawer: segment navigator + KG search
    # ------------------------------------------------------------------
    with (
        ui.right_drawer(value=True, fixed=True)
        .props('width=380 bordered :breakpoint="1280"')) as drawer:
        with ui.column().classes("w-full p-4 gap-2"):
            segment_navigator.build(state)
            kg_search.build(state, deps)
            # ---- Markdown formatting reference (expandable, same pattern as the
            # reviewer pane's 'How to use this review pane' expansion).
            with ui.expansion("Markdown formatting marks", icon="help_outline").classes("w-full").props("dense"):
                with ui.column().classes("w-full").style("gap: 0.75rem; padding: 0.5rem 0;"):
                    ui.label(
                        "These marks can be typed in the TARGET field and render in the "
                        "exported document on both pipelines (match-original-layout "
                        "and restyle-academic). Footnote references only apply "
                        "to book/academic projects."
                    ).classes("text-xs opacity-70").style("line-height: 1.5;")
                    ui.markdown(
                        "| Mark | Renders as |\n"
                        "|---|---|\n"
                        "| `*italic*` | *italic* |\n"
                        "| `**bold**` | **bold** |\n"
                        "| `***bold italic***` | ***bold italic*** |\n"
                        "| `^superscript^` | superscript (e.g. 1, 2, ordinals) |\n"
                        "| `[display text](https://url)` | clickable hyperlink |\n"
                        "| `[^1]` | footnote reference (book projects) |\n"
                        "| `[^1]: footnote text` | footnote definition (own segment) |\n"
                        "| `\\n` | soft line break |\n"
                        "| `# Heading 1` / `## Heading 2` / `### Heading 3` | headings (book projects) |\n"
                    ).classes("text-sm")


    with ui.column().classes("w-full items-center gap-0"):
        with ui.column().classes("w-full max-w-4xl px-4 pt-2 pb-2 gap-2"):
            def _trigger_confirm() -> None:
                background_tasks.create(_confirm_segment(), name="confirm_btn")

            # TM + Glossary band — fixed height above the editor so the
            # target field anchors at ~2/3 viewport on portrait screens.
            tm_gl_zone = ui.column().classes("w-full")

            segment_editor.build(state, deps, on_confirm=_trigger_confirm)

            # KG zone — fills all remaining viewport below the editor.
            kg_zone = ui.column().classes("w-full")

            intel_panel.build(state, deps, tm_gl_slot=tm_gl_zone, kg_slot=kg_zone)

            # Find & Replace in target segments — below KG.
            target_search.build(state, deps)


    # ------------------------------------------------------------------
    # Confirm + batch + KG/TM promotion
    # ------------------------------------------------------------------
    # _CONCEPT_SKIP_TYPES is defined at module level so consumers (tests,
    # import helpers) can reference it without entering the page function.

    async def _confirm_segment():
        if not state.segments:
            return
        idx = state.active_index
        seg = state.segments[idx]
        # The editor textarea binds to state.current["target"]; sync the latest
        # edited text onto the segment before validating / promoting.
        seg["target"] = state.current.get("target", seg.get("target", ""))
        if not seg["target"].strip():
            return
        state.mark_done(idx)
        next_idx = idx + 1
        if next_idx < len(state.segments):
            state.set_active(next_idx)
        else:
            with state.client:
                ui.notify("Document complete! 🎉", type="positive")
        background_tasks.create(_promote_pair(seg, state.lang_pair, idx), name="kg_promote")

    async def _promote_pair(seg: dict, lang_pair: str, seg_index: int = -1):
        src, tgt = parse_lang_pair(lang_pair)
        loop = asyncio.get_running_loop()

        seg_meta = None
        meta_list = state._segments_meta
        if 0 <= seg_index < len(meta_list):
            seg_meta = meta_list[seg_index]

        seg_type = seg_meta.get("type") if seg_meta else None

        # Save to TM for every confirmed segment.
        try:
            await loop.run_in_executor(
                None,
                lambda: save_pair_to_tm(seg["source"], seg["target"], lang_pair),
            )
        except Exception as e:
            log.warning(f"promote_pair TM save: {e}")

        # Concept promotion is gated to prose segments only. Apparatus types
        # (footnote, bibliography, metadata) produce noisy noun chunks; they are
        # still handled by the citation extraction path below.
        _proj_slug = _slugify_project(state)
        should_promote = kg is not None and seg_type not in _CONCEPT_SKIP_TYPES
        # reload_if_changed is only useful on the first confirm after page load
        # (to pick up maintenance-script edits). After that, the only writer to
        # knowledge.db is this process via the debounced kg.save, whose mtime
        # we track — so subsequent stat checks are wasted work.
        if not getattr(state, "_kg_reloaded", False):
            await loop.run_in_executor(None, kg.reload_if_changed)
            state._kg_reloaded = True
        _needs_kg_save = False
        try:
            if should_promote:
                # Ensure the project container exists with correct project_type
                # and translated_by edge (O-20).
                await loop.run_in_executor(
                    None,
                    lambda: _ensure_project_container(
                        kg, _proj_slug, state.filename or _proj_slug, state.project_type
                    ),
                )
                _needs_kg_save = True
            # Live smol entity extraction runs for every segment. Apparatus
            # segments now have a correct ``type`` in ``segments_meta`` so
            # collect_from_editor_segment formats them as citation snippets.
            live_on = getattr(config, "SMOL_LIVE_EXTRACTION", False)
            if kg is not None:
                # Build the snippet once for both the live and deferred paths.
                from translate_core.citation_collector import (
                    collect_from_editor_segment,
                    extract_and_ingest,
                )
                from translate_core.entity_extraction.extracted_cache import (
                    lookup as _extracted_lookup,
                    record as _extracted_record,
                )
                snippet = collect_from_editor_segment(
                    segment_text=seg["source"],
                    segments_meta_entry=seg_meta or {},
                    project_id=state.project_id,
                    container_work_id=_proj_slug,
                    target_text=seg["target"],
                    lang_pair=f"{src}-{tgt}",
                )
                if snippet is None:
                    # By-design drop (empty or short reference like "Ibid., p. 3").
                    # Not a failure — do not queue for replay.
                    log.warning("CONFIRM_DEBUG snippet=None src=%r", seg["source"][:60])
                elif _extracted_lookup(
                    snippet.origin, snippet.segment_idx,
                    seg["source"], seg["target"],
                ):
                    # Already extracted with unchanged text — skip the LLM call
                    # entirely. Editing the segment changes the content_hash, so
                    # a re-edit + re-confirm re-extracts (desired).
                    log.warning(
                        "CONFIRM_DEBUG already-extracted skip origin=%s seg=%s",
                        snippet.origin, snippet.segment_idx,
                    )
                elif live_on:
                    try:
                        report = await loop.run_in_executor(
                            None,
                            lambda: extract_and_ingest([snippet], kg),
                        )
                        log.warning(
                            "CONFIRM_DEBUG type=%s fmt=%s written=%s queued=%s errors=%s dropped=%s",
                            seg_type, snippet.format, report.written,
                            report.queued, report.errors, report.dropped,
                        )
                        if report.written or report.queued:
                            with state.client:
                                ui.notify(
                                    f"Entities: {report.written} written, "
                                    f"{report.queued} queued for review",
                                    type="positive",
                                )
                            _needs_kg_save = True
                        # Reachable = extractor did not return None (errors == 0),
                        # including the legitimate "ran, found 0 entities" case.
                        # Record so we never re-call the LLM for this unchanged segment.
                        if report.errors == 0:
                            _extracted_record(
                                snippet.origin, snippet.segment_idx,
                                seg["source"], seg["target"],
                                written=report.written, queued=report.queued,
                            )
                        else:
                            # Model unavailable — queue for replay instead of dropping.
                            append_pending(
                                origin=snippet.origin,
                                seg_idx=snippet.segment_idx,
                                container_work_id=snippet.container_work_id or _proj_slug,
                                src=seg["source"],
                                tgt=seg["target"],
                                fmt=snippet.format,
                                lang_pair=f"{src}-{tgt}",
                                reason="smol_unavailable",
                            )
                            with state.client:
                                ui.notify(
                                    "Entity extraction deferred — model unavailable. "
                                    "Run `run_entity_extraction.py --replay-pending` to fill in later.",
                                    type="warning",
                                )
                    except Exception as e:
                        log.warning(f"promote_pair entity extraction: {e}")
                else:
                    # Live extraction disabled AND not yet in the cache — queue for
                    # replay (the cache skip above did not fire for unextracted text).
                    append_pending(
                        origin=snippet.origin,
                        seg_idx=snippet.segment_idx,
                        container_work_id=snippet.container_work_id or _proj_slug,
                        src=seg["source"],
                        tgt=seg["target"],
                        fmt=snippet.format,
                        lang_pair=f"{src}-{tgt}",
                        reason="live_extraction_disabled",
                    )
                    log.warning(
                        "CONFIRM_DEBUG skipped (live=False) — queued for replay",
                    )
            # Single coalesced save with a generous debounce so the 50MB
            # serialize-and-write doesn't fire while the user is mid-keystroke
            # on the next segment. Multiple confirms within the window collapse
            # into one disk write.
            if _needs_kg_save:
                request_kg_save(kg.save, delay=5.0)
        except Exception as e:
            log.error(f"promote_pair: {e}")

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------
    def _compile_md(use_target: bool, comments_mode: str = cm.EXPORT_NONE) -> str:
        """Build the markdown stream for DOCX export.

        Footnote definitions that span multiple segments are joined with a
        space into one line so compile_to_designed_docx's line-based
        [^N]: parser sees the full footnote text. Without this, continuation
        segments (no [^N]: prefix) fall through to body_lines and render as
        orphan body paragraphs.

        When *comments_mode* is not ``EXPORT_NONE``, segment comments are
        injected into the markdown stream:
        - footnote-definition segments: comments are appended to the
          footnote text (rendered at the bottom of the page next to their
          footnote number);
        - body segments: comments are appended as a blockquote paragraph
          immediately after the segment text.
        """
        import re as _re
        fn_def_re = _re.compile(r"^\[\^(\w+)\]:")
        _FN_DEF_LINE_RE = _re.compile(r"^\[\^(\w+)\]:")
        lines: list[str] = []
        i = 0
        segs = state.segments
        while i < len(segs):
            s = segs[i]
            src = s.get("source", "").lstrip()
            if fn_def_re.match(src):
                # Collect this footnote's def + continuation segments.
                j = i + 1
                while j < len(segs):
                    nxt = segs[j].get("source", "").lstrip()
                    if fn_def_re.match(nxt):
                        break
                    j += 1
                parts = []
                for k in range(i, j):
                    seg = segs[k]
                    txt = seg.get("target", "").strip() if use_target else ""
                    # A footnote-def segment whose target is not itself a
                    # footnote def (no [^N]: prefix) is a malformed
                    # translation — fall back to the source def so the
                    # footnote is not lost in export.
                    if use_target and txt and not _FN_DEF_LINE_RE.match(txt):
                        txt = seg.get("source", "").strip()
                    if not txt:
                        txt = seg.get("source", "").strip()
                    if txt:
                        parts.append(txt)
                # Inject comments into footnote definition text.
                fn_text = " ".join(parts)
                if comments_mode != cm.EXPORT_NONE:
                    for k in range(i, j):
                        seg = segs[k]
                        c_text = cm.format_comments_for_export(seg, comments_mode)
                        if c_text:
                            fn_text += c_text
                lines.append(fn_text)
                i = j
            else:
                txt = s.get("target", "").strip() if use_target else ""
                if not txt:
                    txt = s.get("source", "").strip()
                if txt:
                    lines.append(txt)
                # Inject body-segment comments as a blockquote paragraph.
                if comments_mode != cm.EXPORT_NONE:
                    c_text = cm.format_comments_for_export(s, comments_mode)
                    if c_text:
                        lines.append(c_text)
                i += 1
        return "\n\n".join(lines)

    from translate_core.publisher_styles import resolve_typography
    _house_typo = resolve_typography(state.house_style)


    def _open_export_dialog(export_type: str) -> None:
        """Dialog with comments-in-export options before running the export."""
        with ui.dialog() as dialog, ui.card().classes("min-w-[420px]"):
            ui.label("Export options").classes("text-h6")
            ui.label(
                "Comments can be embedded in the exported document:"
            ).classes("text-xs opacity-70 mt-1")
            mode = ui.toggle(
                {
                    cm.EXPORT_NONE: "No comments (clean)",
                    cm.EXPORT_TRANSLATOR_ONLY: "Translator only",
                    cm.EXPORT_ALL: "All comments",
                },
                value=cm.EXPORT_NONE,
            ).classes("w-full mt-2")
            with ui.row().classes("w-full justify-end gap-2 mt-3"):
                ui.button("Cancel", on_click=lambda: dialog.close()).props("flat")
                ui.button(
                    "Export",
                    icon="file_download",
                    on_click=lambda: (_run_export(export_type, mode.value), dialog.close()),
                ).props("unelevated color=positive")
        dialog.open()

    def _run_export(export_type: str, comments_mode: str) -> None:
        if export_type == "target_docx":
            _export_target_docx(comments_mode)
        elif export_type == "source_docx":
            _export_source_docx(comments_mode)
        elif export_type == "txt":
            _export_txt(comments_mode)

    def _ensure_para_unit_idx():
        """Ensure every body segment carries ``para_unit_idx`` (the source
        paragraph it belongs to) so the export groups split-apart segments
        back into one DOCX paragraph per source paragraph — exactly
        matching the source layout, with no text splitting.

        New imports already store it. Existing projects (imported before
        this) lack it; re-derive it once from the stored source file and
        persist via autosave so later exports are instant. The source file
        lives at ``data/projects/<id>.<ext>``."""
        if any(s.get("para_unit_idx") is not None for s in state.segments):
            return  # already present
        import os as _os
        suffix = _os.path.splitext(state.filename or "")[1].lower()
        src_path = PROJECTS_DIR / f"{state.project_id}{suffix}"
        if not src_path.exists():
            return  # cannot re-derive; export falls back to per-segment paragraphs
        try:
            from collections import OrderedDict
            from translate_core.book_outline import split_paragraphs_with_unit_ids
            from translate_core.pdf_format_capture import attach_unit_ids_to_segments
            if suffix == ".docx":
                md = doc_parser.docx_to_markdown(src_path)
            else:
                md, _ = doc_parser.to_markdown_with_meta(src_path, preprocess=True)
            # Rebuild the source-paragraph units (pre-split_long), in order.
            units: OrderedDict[int, list[str]] = OrderedDict()
            for txt, uid in split_paragraphs_with_unit_ids(md, max_chars=config.SEGMENT_MAX_CHARS):
                units.setdefault(uid, []).append(txt)
            unit_texts = [" ".join(units[i]) for i in sorted(units)]
            attach_unit_ids_to_segments(state.segments, unit_texts)
            state.request_autosave()
        except Exception as ex:
            log.warning("para_unit_idx re-derive failed (non-fatal): %s", ex)


    def _export_target_docx(comments_mode: str = cm.EXPORT_NONE):
        if state.pipeline == "simple":
            # Simple pipeline: preserve original formatting via template
            template = PROJECTS_DIR / f"{state.project_id}.docx"
            if template.exists():
                # Re-link paragraph indices if autosave stripped them
                if not any("docx_para_idx" in s for s in state.segments):
                    n_linked = doc_parser.relink_docx_para_idx(
                        template, state.segments
                    )
                    n_translated = sum(
                        1 for s in state.segments if s.get("target", "").strip()
                    )
                    msg = f"Re-linked {n_linked}/{n_translated} segments to original layout"
                    if n_linked < n_translated:
                        ui.notify(msg, type="warning")
                    else:
                        ui.notify(msg)
                    state.request_autosave()
                out = PROJECTS_DIR / f"compiled_target_{state.project_id}.docx"
                try:
                    doc_parser.compile_from_template(
                        template, out, state.segments,
                        comments_mode=comments_mode,
                    )
                    if out.exists():
                        ui.download(out.read_bytes(), f"translated_{state.filename}")
                        out.unlink(missing_ok=True)
                        return
                except Exception as e:
                    log.error(f"template export: {e}")
            else:
                ui.notify(
                    "No original DOCX — exporting with generic styling",
                    type="warning",
                )
            # Fallback: academic-style DOCX compilation
            md = _compile_md(use_target=True, comments_mode=comments_mode)
            path = PROJECTS_DIR / f"compiled_target_{state.project_id}.docx"
            try:
                doc_parser.compile_to_designed_docx(md, path, house_typography=_house_typo)
                if path.exists():
                    ui.download(path.read_bytes(), f"translated_{state.filename}")
                    path.unlink(missing_ok=True)
                    return
            except Exception as e:
                log.error(f"export target: {e}")
            ui.notify("Export failed", type="negative")
        elif state.pipeline == "academic":
            # Academic pipeline: always restyled DOCX with real footnotes
            from translate_core.doc_parser import footnote_alignment_report
            report = footnote_alignment_report(state.segments)
            if not report["aligned"]:
                ui.notify(
                    f"{report['refs']} footnote refs vs {report['defs']} definitions — "
                    "misnumbered footnotes will be wrong in the DOCX; "
                    "run scripts/repair_book_footnotes.py",
                    type="warning",
                )
            md = _compile_md(use_target=True, comments_mode=comments_mode)
            path = PROJECTS_DIR / f"compiled_target_{state.project_id}.docx"
            try:
                _ensure_para_unit_idx()
                doc_parser.compile_to_designed_docx(
                    md, path, segments=state.segments,
                    house_typography=_house_typo,
                )
                if path.exists():
                    ui.download(path.read_bytes(), f"translated_{state.filename}")
                    path.unlink(missing_ok=True)
                    return
            except Exception as e:
                log.error(f"export target: {e}")
            ui.notify("Export failed", type="negative")
        else:
            # Unknown pipeline — same as simple fallback
            md = _compile_md(use_target=True, comments_mode=comments_mode)
            path = PROJECTS_DIR / f"compiled_target_{state.project_id}.docx"
            try:
                doc_parser.compile_to_designed_docx(md, path, house_typography=_house_typo)
                if path.exists():
                    ui.download(path.read_bytes(), f"translated_{state.filename}")
                    path.unlink(missing_ok=True)
                    return
            except Exception as e:
                log.error(f"export target: {e}")
            ui.notify("Export failed", type="negative")

    def _export_source_docx(comments_mode: str = cm.EXPORT_NONE):
        md = _compile_md(use_target=False, comments_mode=comments_mode)
        path = PROJECTS_DIR / f"compiled_source_{state.project_id}.docx"
        try:
            doc_parser.compile_to_designed_docx(md, path, house_typography=_house_typo)
            if path.exists():
                ui.download(path.read_bytes(), f"reorganized_source_{state.filename}")
                path.unlink(missing_ok=True)
                return
        except Exception as e:
            log.error(f"export source: {e}")
        ui.notify("Export failed", type="negative")

    def _export_txt(comments_mode: str = cm.EXPORT_NONE):
        content = _compile_md(use_target=True, comments_mode=comments_mode)
        ui.download(content.encode("utf-8"), f"translated_{state.filename}.txt")

    def _export_tmx() -> None:
        """Export all translated segments from this project as a TMX file."""
        src_lang, tgt_lang = parse_lang_pair(state.lang_pair)

        def _esc(s: str) -> str:
            return (
                s.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace('"', "&quot;")
            )

        tus: list[str] = []
        for s in state.segments:
            src = (s.get("source") or "").strip()
            tgt = (s.get("target") or "").strip()
            if not src or not tgt:
                continue
            tus.append(
                "    <tu>\n"
                f'      <tuv xml:lang="{src_lang}"><seg>{_esc(src)}</seg></tuv>\n'
                f'      <tuv xml:lang="{tgt_lang}"><seg>{_esc(tgt)}</seg></tuv>\n'
                "    </tu>"
            )

        if not tus:
            ui.notify("No translated segments to export.", type="warning")
            return

        tmx = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<tmx version="1.4">\n'
            f'  <header creationtool="Bel Translation Suite" srclang="{src_lang}"/>\n'
            "  <body>\n"
            + "\n".join(tus)
            + "\n  </body>\n"
            "</tmx>\n"
        )
        ui.download(
            tmx.encode("utf-8"),
            f"{state.filename}.tmx",
        )
        ui.notify(f"Exported {len(tus)} segment pairs to TMX.", type="positive")

    # ------------------------------------------------------------------
    # Keyboard chords
    # ------------------------------------------------------------------
    def _on_key(e):
        try:
            key = (e.key.name or "").lower()
        except Exception:
            return
        mod = e.modifiers.meta or e.modifiers.ctrl
        if not e.action.keydown:
            return
        if mod and key == "enter":
            background_tasks.create(_confirm_segment(), name="confirm_chord")
        elif mod and key == "arrowup":
            state.set_active(state.active_index - 1)
        elif mod and key == "arrowdown":
            state.set_active(state.active_index + 1)

    ui.keyboard(on_key=_on_key, ignore=["input", "select", "button"])


def _slugify_project(state) -> str:
    """Derive a project slug from filename or project_id — used by both
    glossary dialog and promote_pair to form source:<slug> container ids."""
    import re as _re
    base = (state.filename or state.project_id or "project").lower()
    return (_re.sub(r"[^a-z0-9]+", "-", base).strip("-")[:80]) or "project"

def _ensure_project_container(kg, slug: str, title: str, project_type: str) -> None:
    """Create the source-text container node and translated_by edge if absent."""
    if not kg.G.has_node(f"source:{slug}"):
        kg.add_source_text_node(slug, title=title, project_type=project_type)
    ensure_agent(kg, "Urban Belina", role="translator")
    kg.link_translated_by(slug, "urban-belina")

# ---------------------------------------------------------------------------
# Reconfigure language direction dialog (module-level; called from top bar)
# ---------------------------------------------------------------------------
def _open_relang_dialog(state, config, tm, projects_dir, client_store=None):
    """Dialog to fix a project that was loaded under the wrong language pair.

    Lets the translator pick the correct ``src->tgt`` direction, then rewrites
    the project JSON, retags this project's TUs in the working TMX so the
    ``xml:lang`` markings match the actual text languages, recomputes the
    cached billing rate for the new direction, and reloads the in-memory TM.
    A page reload then picks up the corrected ``state.lang_pair`` and rate.
    """
    from translate_core.project_relang import reconfigure_project_direction

    pair_options = [
        f"{p['source']}->{p['target']}" for p in getattr(config, "LANG_PAIRS", [])
    ]
    current = state.lang_pair
    # Pre-select the opposite direction — the common mistake is a swapped pair.
    default = next((p for p in pair_options if p != current), current)

    with ui.dialog() as dialog, ui.card().classes("min-w-[520px]"):
        ui.label("Reconfigure language direction").classes("text-lg font-bold mb-1")
        ui.label(
            "Use this when the project was loaded with the wrong source/target "
            "direction. It rewrites the project's language pair, retags this "
            "project's segments in the working Translation Memory so the "
            "xml:lang markings match the actual text languages, and recomputes "
            "the billing rate for the new direction. The Knowledge Graph needs "
            "no change — its nodes carry no per-segment language tags."
        ).classes("text-caption opacity-70 mb-3")

        with ui.row().classes("w-full items-center mb-2").style("gap: 0.75rem"):
            ui.label("Current:").classes("text-sm opacity-70")
            ui.label(current).classes("text-sm font-bold")
        ui.label("Correct direction:").classes("text-sm")
        pair_select = ui.select(
            pair_options, value=default
        ).props("outlined dense").classes("w-full mb-3")

        warn = ui.label("").classes("text-caption text-amber-500 mb-2")

        def _update_warn(_=None):
            new = pair_select.value
            if new == current:
                warn.set_text("The selected direction is the same as the current one — nothing to change.")
            else:
                warn.set_text(
                    f"Will change {current} → {new} and retag this project's "
                    "segments in the working TM. This cannot be undone from the UI."
                )

        pair_select.on("update:model-value", _update_warn)
        _update_warn()

        def _apply():
            new = pair_select.value
            if not new or new == current:
                ui.notify("Select a different direction to apply.", type="warning")
                return
            try:
                report = reconfigure_project_direction(
                    state.project_id,
                    new,
                    projects_dir,
                    config.TM_DIR / "working.tmx",
                    client_store=client_store,
                )
            except Exception as e:
                log.exception("reconfigure_project_direction failed")
                ui.notify(f"Reconfigure failed: {e}", type="negative")
                return
            # Reflect the change in the live workspace state immediately.
            state.lang_pair = report.new_lang_pair
            # Refresh the in-memory TM so lookups use the retagged pairs.
            if tm is not None:
                try:
                    tm.reload()
                except Exception as e:
                    log.warning(f"TM reload after relang: {e}")
            msg = (
                f"Direction set to {report.new_lang_pair}; "
                f"{report.tm_tus_retaged} TM segment(s) retagged"
            )
            if report.billing_rate is not None:
                msg += f"; rate {report.billing_rate:g} EUR/{report.new_lang_pair.split('->')[1].upper()}"
            ui.notify(msg, type="positive")
            dialog.close()
            # Reload the page so the top-bar label, rate, and TM band refresh.
            ui.navigate.to(f"/translate/{state.project_id}")

        with ui.row().classes("w-full justify-end mt-2").style("gap: 0.5rem"):
            ui.button("Cancel", on_click=dialog.close).props("flat")
            ui.button("Apply", on_click=lambda: _apply()).props("color=positive unelevated")
    dialog.open()


# ---------------------------------------------------------------------------
# Glossary dialog (module-level for cleanliness; called from top bar)
# ---------------------------------------------------------------------------
def _open_glossary(state, glossary, config, parse_lang_pair, kg=None, qa_engine=None, proj_slug=""):
    """Glossary dialog with two tabs: Add new term and Edit existing terms.

    The Edit tab lists all glossary entries for the current language pair,
    lets the translator modify the target term / note / lineage, and
    syncs changes to both the TSV file and the KG — closing the gap
    where raw-file edits never propagated to the KG.
    """
    with ui.dialog() as dialog, ui.card().style(
        "height: 85vh; width: 900px; max-width: 95vw; "
        "display: flex; flex-direction: column; overflow: hidden;"
    ):
        dialog.props("full-width")
        src_lang, tgt_lang = parse_lang_pair(state.lang_pair)

        with ui.tabs() as tabs:
            add_tab = ui.tab("Add Term")
            edit_tab = ui.tab("Edit Existing")
        with ui.tab_panels(tabs, value=add_tab).classes("w-full").style(
            "flex: 1; display: flex; flex-direction: column; overflow: hidden;"
        ):

            # ─── Tab 1: Add new term ───────────────────────────────
            with ui.tab_panel(add_tab).classes("w-full").style(
                "flex: 1; overflow-y: auto; padding: 1rem;"
            ):
                ui.label("Glossary Management").classes("text-lg font-bold")
                ui.label("").style("height: 0.75rem")
                src_input = ui.input(f"Source Term ({src_lang})").classes("w-full")
                tgt_input = ui.input(f"Target Term ({tgt_lang})").classes("w-full")
                note_input = ui.input("Note (optional)").classes("w-full")
                try:
                    _existing_lineages = kg.get_all_lineages() if kg is not None else []
                except Exception:
                    _existing_lineages = []
                lineage_input = ui.select(
                    options=_existing_lineages,
                    label="Theoretical lineage (pick existing or type to add)",
                    with_input=True,
                    new_value_mode="add-unique",
                ).classes("w-full")

                def _do_save() -> bool:
                    s = (src_input.value or "").strip()
                    t = (tgt_input.value or "").strip()
                    if not (s and t):
                        ui.notify("Both terms are required", type="negative")
                        return False
                    config.GLOSSARY_DIR.mkdir(parents=True, exist_ok=True)
                    custom_path = config.GLOSSARY_DIR / "custom.tsv"
                    line = f"{s}\t{t}\t{note_input.value or ''}\n"
                    with open(custom_path, "a", encoding="utf-8") as f:
                        f.write(line)
                    if glossary is not None:
                        glossary.add_entry(s, t, src_lang, tgt_lang, note=note_input.value or "")
                    if kg is not None:
                        note_val = note_input.value or ""
                        lineage_val = (lineage_input.value or "").strip() or "general"
                        slug = proj_slug or _slugify_project(state)

                        async def _kg_add():
                            loop = asyncio.get_running_loop()
                            try:
                                def _do():
                                    kg.reload_if_changed()
                                    _ensure_project_container(kg, slug, state.filename or "current project", state.project_type)
                                    sid = kg.add_term_node(s, src_lang, is_phrase=" " in s)
                                    tid = kg.add_term_node(t, tgt_lang, is_phrase=" " in t)
                                    kg.link_translations_with_context(
                                        src_term_id=sid, tgt_term_id=tid, confidence=1.0,
                                        lineage=lineage_val, gloss=note_val, verified=True,
                                        source_text_id=slug,
                                    )
                                await loop.run_in_executor(None, _do)
                                request_kg_save(kg.save, delay=5.0)
                                if qa_engine is not None and glossary is not None:
                                    await loop.run_in_executor(None, lambda: qa_engine.build_lemma_index(glossary.entries))
                                with state.client:
                                    ui.notify(f"'{s} → {t}' synced to KG", type="positive")
                            except Exception as e:
                                log.warning(f"glossary KG sync: {e}")
                                with state.client:
                                    ui.notify("KG sync failed — term kept in glossary file", type="warning")

                        background_tasks.create(_kg_add(), name="glossary_kg")
                    return True

                def _save():
                    if _do_save():
                        ui.notify("Term added to glossary", type="positive")
                        dialog.close()

                def _save_and_add():
                    if _do_save():
                        src_input.set_value("")
                        tgt_input.set_value("")
                        note_input.set_value("")

            # ─── Tab 2: Edit / delete existing entries ─────────────
            # Lazy-loaded: don't render all entries on dialog open
            # (816 ui.expansion elements took ~60s). Instead show a
            # prompt, render only on filter or explicit "show all".
            with ui.tab_panel(edit_tab).classes("w-full").style(
                "flex: 1; display: flex; flex-direction: column; overflow: hidden;"
            ):
                entries_list = glossary.get_entries_for_pair(src_lang, tgt_lang, origin="custom.tsv") if glossary else []
                _BATCH = 50
                _visible_count = {"n": 0}

                with ui.row().classes("w-full items-center").style("gap: 0.5rem; padding: 0.5rem 0;"):
                    search_input = ui.input(
                        "Filter by source, target, or note…",
                    ).classes("w-full").props("outlined dense clearable")
                    ui.label(f"{len(entries_list)} entries").classes(
                        "text-xs opacity-50"
                    ).style("white-space: nowrap;")

                entries_scroll = ui.scroll_area().classes("w-full").style(
                    "flex: 1; overflow-y: auto;"
                )

                def _render_entries(filter_text: str = "", increment: int = 0):
                    ft = filter_text.lower().strip()
                    filtered = [
                        e for e in entries_list
                        if not ft
                        or ft in e["source_term"].lower()
                        or ft in e["target_term"].lower()
                        or ft in (e.get("note") or "").lower()
                    ]
                    if increment:
                        _visible_count["n"] = min(
                            _visible_count["n"] + increment, len(filtered)
                        )
                    elif ft:
                        _visible_count["n"] = min(_BATCH, len(filtered))
                    else:
                        _visible_count["n"] = 0

                    entries_scroll.clear()
                    with entries_scroll:
                        with ui.column().classes("w-full").style("gap: 0.25rem; padding: 0.25rem;"):
                            if not filtered:
                                ui.label("No matching entries.").classes(
                                    "text-sm italic opacity-60"
                                ).style("padding: 1rem 0;")
                                return
                            if _visible_count["n"] == 0:
                                ui.label(
                                    f"{len(filtered)} entries match. "
                                    "Type to filter or click below to browse."
                                ).classes("text-sm opacity-60").style("padding: 0.5rem 0;")
                                ui.button(
                                    f"Show first {_BATCH}",
                                    on_click=lambda _: _render_entries(ft, increment=_BATCH),
                                ).props("outline dense color=primary").classes("text-xs normal-case")
                                return
                            batch = filtered[:_visible_count["n"]]
                            for e in batch:
                                _render_editable_row(
                                    e, glossary, kg, qa_engine,
                                    src_lang, tgt_lang, config, proj_slug, state,
                                )
                            if _visible_count["n"] < len(filtered):
                                remaining = len(filtered) - _visible_count["n"]
                                ui.button(
                                    f"Show {min(_BATCH, remaining)} more ({remaining} remaining)",
                                    on_click=lambda _: _render_entries(ft, increment=_BATCH),
                                ).props("outline dense color=primary").classes(
                                    "text-xs normal-case"
                                ).style("margin: 0.5rem 0;")

                search_input.on_value_change(lambda e: _render_entries(e.value or ""))
                _render_entries()

            # ─── Docked bottom action bar (OUTSIDE tab_panels so it's
            # always visible — Quasar hides non-tab-panel children
            # inside q-tab-panels) ──────────────────────────────────
        docked = ui.element("div").style(
            "flex-shrink: 0; padding: 0.75rem; "
            "border-top: 1px solid rgba(128,128,128,0.2);"
        )

        def _update_docked(_=None):
            docked.clear()
            with docked:
                with ui.row().classes("w-full justify-end").style("gap: 0.5rem;"):
                    if tabs.value == add_tab:
                        ui.button("Cancel", on_click=dialog.close).props("flat")
                        ui.button("Save & add another", on_click=_save_and_add).props("outline")
                        ui.button("Save", on_click=_save).props("color=positive")
                    else:
                        ui.button("Close", on_click=dialog.close).props("flat color=positive")

        _update_docked()
        tabs.on_value_change(_update_docked)
    dialog.open()


def _render_editable_row(e, glossary, kg, qa_engine, src_lang, tgt_lang, config, proj_slug, state):
    """Render one glossary entry as a NiceGUI ui.expansion with full-width
    stacked edit inputs inside. Uses ui.expansion for proper expand/collapse
    behaviour — no custom toggle logic."""
    orig_src = e["source_term"]
    orig_tgt = e["target_term"]
    orig_note = e.get("note") or ""

    label_text = f"{orig_src}  →  {orig_tgt}"
    if orig_note:
        label_text += f"  ·  {orig_note[:30]}"

    with ui.expansion(label_text, icon="edit").classes("w-full").props("dense") as exp:
        with ui.column().classes("w-full").style("gap: 0.75rem; padding: 0.5rem 0;"):
            src_f = ui.input(
                f"Source ({src_lang})", value=orig_src,
            ).classes("w-full").props("outlined dense")
            tgt_f = ui.input(
                f"Target ({tgt_lang})", value=orig_tgt,
            ).classes("w-full").props("outlined dense")
            note_f = ui.input(
                "Note", value=orig_note,
            ).classes("w-full").props("outlined dense")
            with ui.row().classes("w-full justify-end").style("gap: 0.5rem;"):
                def _on_delete(_, _exp=exp, _os=orig_src, _ot=orig_tgt,
                               _g=glossary, _k=kg, _q=qa_engine,
                               _sl=src_lang, _tl=tgt_lang, _st=state):
                    _do_edit_delete(_os, _ot, _g, _k, _q, _sl, _tl, _st)
                    try:
                        _exp.delete()
                    except Exception:
                        pass
                ui.button(
                    "Delete",
                    icon="delete",
                    on_click=_on_delete,
                ).props("flat dense color=negative")
                ui.button(
                    "Save",
                    icon="save",
                    on_click=lambda _: _do_edit_save(
                        orig_src, orig_tgt, orig_note,
                        src_f, tgt_f, note_f,
                        glossary, kg, qa_engine, src_lang, tgt_lang,
                        config, proj_slug, state,
                    ),
                ).props("unelevated dense color=positive")


def _do_edit_save(orig_src, orig_tgt, orig_note, src_f, tgt_f, note_f,
                   glossary, kg, qa_engine, src_lang, tgt_lang, config, proj_slug, state):
    """Persist an edited glossary entry to TSV + in-memory + KG."""
    new_src = (src_f.value or "").strip()
    new_tgt = (tgt_f.value or "").strip()
    new_note = (note_f.value or "").strip()
    if not (new_src and new_tgt):
        ui.notify("Both terms are required", type="negative")
        return
    if glossary is not None:
        ok = glossary.update_entry(
            old_src=orig_src, old_tgt=orig_tgt,
            new_src=new_src, new_tgt=new_tgt,
            src_lang=src_lang, tgt_lang=tgt_lang,
            note=new_note,
        )
        if not ok:
            ui.notify("Entry not found — may have been edited elsewhere", type="warning")
            return
    if kg is not None:
        slug = proj_slug or _slugify_project(state)

        async def _kg_sync():
            loop = asyncio.get_running_loop()
            try:
                def _do():
                    _ensure_project_container(kg, slug, state.filename or "current project", state.project_type)
                    sid = kg.add_term_node(new_src, src_lang, is_phrase=" " in new_src)
                    tid = kg.add_term_node(new_tgt, tgt_lang, is_phrase=" " in new_tgt)
                    kg.link_translations_with_context(
                        src_term_id=sid, tgt_term_id=tid, confidence=1.0,
                        lineage="general", gloss=new_note, verified=True,
                        source_text_id=slug,
                    )
                await loop.run_in_executor(None, _do)
                request_kg_save(kg.save, delay=5.0)
                if qa_engine is not None and glossary is not None:
                    await loop.run_in_executor(None, lambda: qa_engine.build_lemma_index(glossary.entries))
                with state.client:
                    ui.notify(f"'{new_src} → {new_tgt}' updated + synced to KG", type="positive")
            except Exception as ex:
                log.warning(f"glossary edit KG sync: {ex}")
                with state.client:
                    ui.notify("KG sync failed — glossary file updated; re-sync manually", type="warning")

        background_tasks.create(_kg_sync(), name="glossary_edit_kg")
    else:
        ui.notify("Glossary entry updated", type="positive")


def _do_edit_delete(orig_src, orig_tgt, glossary, kg, qa_engine, src_lang, tgt_lang, state):
    """Delete a glossary entry from TSV + in-memory. KG term nodes are
    left in place (they may be referenced by other mappings); only the
    glossary file is pruned."""
    if glossary is not None:
        ok = glossary.delete_entry(
            src=orig_src, tgt=orig_tgt,
            src_lang=src_lang, tgt_lang=tgt_lang,
        )
        if not ok:
            ui.notify("Entry not found", type="warning")
            return
    if qa_engine is not None and glossary is not None:
        try:
            qa_engine.build_lemma_index(glossary.entries)
        except Exception:
            pass
    ui.notify(f"Deleted '{orig_src} → {orig_tgt}'", type="positive")


def _open_style_manager(state, style_indicator):
    """Dialog to create, edit, and delete publisher style profiles.

    CRUD over data/publisher_styles.json. The 'maska' seed profile is
    protected — it can be edited but not deleted.
    """
    from translate_core.publisher_styles import load_styles, save_styles

    with ui.dialog() as dialog, ui.card().classes("min-w-[520px]"):
        ui.label("Manage publisher styles").classes("text-lg font-bold mb-2")
        ui.label(
            "Create, edit, or delete typography profiles for different publishers. "
            "The Maska seed profile can be edited but not deleted."
        ).classes("text-caption opacity-70 mb-3")

        list_column = ui.column().classes("w-full gap-1")

        def _refresh_list():
            list_column.clear()
            styles_local = load_styles()
            with list_column:
                for key, prof in styles_local.items():
                    with ui.row().classes("w-full items-center justify-between"):
                        with ui.column().classes("flex-1"):
                            ui.label(prof.get("label", key)).classes("text-sm font-bold")
                            ui.label(
                                f"{prof.get('body_font', '?')} {prof.get('body_size_pt', '?')}pt · "
                                f"{prof.get('page_size', '?')} · {prof.get('margins_in', '?')}″"
                            ).classes("text-[10px] opacity-60")
                        with ui.row().classes("gap-1"):
                            ui.button(
                                "Edit",
                                on_click=lambda k=key: _open_edit_form(k),
                            ).props("flat dense size=sm")
                            if key != "maska":
                                ui.button(
                                    "Delete",
                                    on_click=lambda k=key: _delete_style(k),
                                    color="negative",
                                ).props("flat dense size=sm")
                            else:
                                ui.button("Delete").props("flat dense size=sm disable")
            ui.button(
                "+ Add new style",
                on_click=lambda: _open_edit_form(None),
            ).props("flat dense color=primary").classes("mt-2")

        def _delete_style(key: str):
            styles_local = load_styles()
            if key in styles_local and key != "maska":
                del styles_local[key]
                save_styles(styles_local)
                ui.notify(f"Style '{key}' deleted", type="info")
                _refresh_list()

        edit_form_column = ui.column().classes("w-full")

        def _open_edit_form(key):
            """Open an inline edit form for a profile (key=None for new)."""
            edit_form_column.clear()
            styles_local = load_styles()
            prof = styles_local.get(key, {}) if key else {}
            with edit_form_column:
                ui.separator().classes("my-2")
                ui.label("Edit style" if key else "New style").classes("text-sm font-bold mb-1")
                key_input = ui.input(
                    "Style key (slug, e.g. studia_humanitatis)",
                    value=key or "",
                ).props("outlined dense").classes("w-full")
                key_input.set_enabled(key is None)  # can't rename existing
                label_input = ui.input("Label", value=prof.get("label", "")).props("outlined dense").classes("w-full")
                font_input = ui.input("Body font", value=prof.get("body_font", "Times New Roman")).props("outlined dense").classes("w-full")
                with ui.row().classes("w-full gap-2"):
                    body_size = ui.number("Body size (pt)", value=prof.get("body_size_pt", 12)).props("outlined dense").classes("w-full")
                    line_spacing = ui.number("Line spacing", value=prof.get("line_spacing", 1.5)).props("outlined dense").classes("w-full")
                with ui.row().classes("w-full gap-2"):
                    page_size = ui.select(["A4", "Letter"], value=prof.get("page_size", "A4")).props("outlined dense").classes("w-full")
                    margins = ui.number("Margins (inch)", value=prof.get("margins_in", 1.0)).props("outlined dense").classes("w-full")
                space_after = ui.number("Space after (pt)", value=prof.get("space_after_pt", 0)).props("outlined dense").classes("w-full")
                with ui.row().classes("w-full gap-2"):
                    fn_size = ui.number("Footnote size (pt)", value=prof.get("footnote_size_pt", 10)).props("outlined dense").classes("w-full")
                    fn_spacing = ui.number("Footnote line spacing", value=prof.get("footnote_line_spacing", 1.0)).props("outlined dense").classes("w-full")
                with ui.row().classes("w-full gap-2"):
                    bq_size = ui.number("Blockquote size (pt)", value=prof.get("blockquote_size_pt", 11)).props("outlined dense").classes("w-full")
                    bq_indent = ui.number("Blockquote indent (inch)", value=prof.get("blockquote_indent_in", 0.5)).props("outlined dense").classes("w-full")
                with ui.row().classes("w-full gap-2"):
                    h1_size = ui.number("H1 size (pt)", value=prof.get("h1_size_pt", 18)).props("outlined dense").classes("w-full")
                    h2_size = ui.number("H2 size (pt)", value=prof.get("h2_size_pt", 13)).props("outlined dense").classes("w-full")

                def _save_form():
                    slug = (key_input.value or "").strip()
                    if not slug:
                        ui.notify("Style key is required", type="negative")
                        return
                    if not (label_input.value or "").strip():
                        ui.notify("Label is required", type="negative")
                        return
                    new_prof = {
                        "label": label_input.value.strip(),
                        "body_font": font_input.value or "Times New Roman",
                        "body_size_pt": float(body_size.value or 12),
                        "line_spacing": float(line_spacing.value or 1.5),
                        "page_size": page_size.value or "A4",
                        "margins_in": float(margins.value or 1.0),
                        "space_after_pt": float(space_after.value or 0),
                        "para_first_line_indent_in": 0.0,
                        "footnote_size_pt": float(fn_size.value or 10),
                        "footnote_line_spacing": float(fn_spacing.value or 1.0),
                        "blockquote_size_pt": float(bq_size.value or 11),
                        "blockquote_line_spacing": 1.0,
                        "blockquote_indent_in": float(bq_indent.value or 0.5),
                        "h1_size_pt": float(h1_size.value or 18),
                        "h2_size_pt": float(h2_size.value or 13),
                    }
                    all_styles = load_styles()
                    all_styles[slug] = new_prof
                    save_styles(all_styles)
                    ui.notify(f"Style '{slug}' saved", type="positive")
                    edit_form_column.clear()
                    _refresh_list()

                with ui.row().classes("w-full justify-end mt-2 gap-2"):
                    ui.button("Cancel", on_click=lambda: edit_form_column.clear()).props("flat")
                    ui.button("Save", on_click=_save_form).props("color=positive")

        _refresh_list()

        with ui.row().classes("w-full justify-end mt-4"):
            ui.button("Close", on_click=dialog.close).props("flat")
    dialog.open()
