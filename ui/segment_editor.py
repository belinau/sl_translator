"""Persistent editor card — pure NiceGUI high-level API.

Built once per page render. Content mutates in place when state.active_index
changes (via `bind_value` on state.current, `set_text` on labels, and
`element.clear()` + repopulate for the small QA / suggestion sub-trees).
No raw HTML, no JS injection, no custom CSS.
"""
from __future__ import annotations

import asyncio
import re
from typing import Callable

import html as html_lib

from nicegui import background_tasks, ui

from . import predictions
from .comments_panel import build as build_comments_panel
from .state import WorkspaceState
from translate_core import comments as cm


# ── Source-text highlight colours ─────────────────────────────────────
# Glossary terms: green, Concepts: blue, Agents/persons: orange.
# Applied as text-decoration underline so multi-word phrases underline
# including the spaces between words.
_HL_STYLES = {
    "glossary": "text-decoration: underline; text-decoration-color: #4caf50; "
                "text-decoration-thickness: 2px; text-underline-offset: 3px;",
    "concept":  "text-decoration: underline; text-decoration-color: #2196f3; "
                "text-decoration-thickness: 2px; text-underline-offset: 3px;",
    "agent":    "text-decoration: underline; text-decoration-color: #ff9800; "
                "text-decoration-thickness: 2px; text-underline-offset: 3px;",
    "institution": "text-decoration: underline; text-decoration-color: #ff9800; "
                   "text-decoration-thickness: 2px; text-underline-offset: 3px;",
}
def _highlight_source(
    source_text: str,
    glossary_terms: list[str],
    concept_terms: list[str],
    agent_terms: list[str],
    institution_terms: list[str] | None = None,
) -> str:
    """Render *source_text* as escaped HTML with coloured underlines for
    glossary terms (green), concept labels (blue), and agent /
    institution names (orange). Overlapping matches are resolved
    greedily — longest match wins, ties broken by category priority
    (glossary > concept > agent/institution)."""
    if not source_text:
        return ""

    # Collect all matches as (start, end, category_priority).
    matches: list[tuple[int, int, int]] = []

    def _find_all(term: str, cat: int) -> None:
        if not term or not term.strip():
            return
        for m in re.finditer(re.escape(term), source_text, re.IGNORECASE):
            matches.append((m.start(), m.end(), cat))

    for t in glossary_terms:
        _find_all(t, 0)
    for t in concept_terms:
        _find_all(t, 1)
    for t in agent_terms:
        _find_all(t, 2)
    for t in (institution_terms or []):
        _find_all(t, 2)  # same priority + colour as agents

    if not matches:
        return html_lib.escape(source_text).replace("\n", "<br/>")

    # Sort by start, then by length (longer first), then by priority.
    matches.sort(key=lambda x: (x[0], -(x[1] - x[0]), x[2]))

    # Greedy non-overlapping selection: pick the first (earliest, longest,
    # highest-priority) match, skip any that overlaps with a chosen one.
    chosen: list[tuple[int, int, int]] = []
    for start, end, cat in matches:
        if not any(start < ce and end > cs for cs, ce, _ in chosen):
            chosen.append((start, end, cat))

    chosen.sort(key=lambda x: x[0])
    cat_name = {0: "glossary", 1: "concept", 2: "agent"}
    parts: list[str] = []
    pos = 0
    for start, end, cat in chosen:
        parts.append(html_lib.escape(source_text[pos:start]).replace("\n", "<br/>"))
        matched = html_lib.escape(source_text[start:end])
        parts.append(f'<span style="{_HL_STYLES[cat_name[cat]]}">{matched}</span>')
        pos = end
    parts.append(html_lib.escape(source_text[pos:]).replace("\n", "<br/>"))
    return "".join(parts)


def _open_markdown_help() -> None:
    """Cheatsheet of the markdown marks a translator can type in the
    TARGET field and that render in the exported DOCX (both pipelines)."""
    with ui.dialog() as dialog, ui.card().classes("min-w-[440px] max-w-[640px]"):
        ui.label("Markdown in the target field").classes("text-lg font-bold mb-1")
        ui.label(
            "These marks render in the exported document on both pipelines "
            "(match-original-layout and restyle-academic). Footnote references "
            "are only meaningful in book/academic projects."
        ).classes("text-caption opacity-70 mb-2")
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
        with ui.row().classes("w-full justify-end mt-3"):
            ui.button("Close", on_click=dialog.close).props("flat")

def build(state: WorkspaceState, deps: dict, on_confirm: Callable[[], None]) -> dict:
    tm = deps["tm"]
    glossary = deps["glossary"]
    kg = deps["kg"]
    qa_engine = deps["qa_engine"]
    parse_lang_pair = deps["parse_lang_pair"]

    seg = state.segments[state.active_index] if state.segments else {
        "id": 0, "source": "", "target": "", "status": "pending",
    }

    card = ui.card().classes("w-full p-0 gap-0 rounded-2xl overflow-hidden flex flex-col shrink-0 no-wrap").props(
        "bordered id=sl-editor-card"
    )

    with card:
        # --- Prev rail (single-line context, click = navigate) ---
        prev_strip = ui.row().classes(
            "w-full px-4 py-2 shrink-0 items-center gap-3 no-wrap cursor-pointer "
            "bg-gray-50 dark:bg-gray-800/60 hover:bg-primary/10 transition-colors "
            "border-b border-gray-200 dark:border-gray-700"
        ).on("click", lambda: state.set_active(state.active_index - 1))
        prev_strip.tooltip("Go to previous segment (⌘↑)")
        with prev_strip:
            ui.icon("keyboard_arrow_up", size="14px").classes("opacity-40 shrink-0")
            prev_caption = ui.label("").classes(
                "text-[10px] font-bold tabular-nums opacity-40 shrink-0 w-8 text-right"
            )
            prev_label = ui.label("").classes("flex-1 min-w-0 text-xs opacity-60 truncate")
        # --- Header row ---
        with ui.row().classes("w-full px-4 py-2 justify-between items-center shrink-0 border-b border-gray-200 dark:border-gray-700"):
            with ui.row().classes("items-center gap-2"):
                ui.icon("tag", size="14px").props("color=grey-6")
                header_index_label = ui.label(f"SEGMENT {seg['id'] + 1}").classes(
                    "text-[10px] font-black tracking-[.2em] opacity-60"
                )
            status_badge = ui.badge(
                "CONFIRMED" if seg["status"] == "done" else "DRAFTING",
                color="positive" if seg["status"] == "done" else "info",
            ).classes("text-[9px] font-bold px-2 py-0.5 rounded-full")

        # --- Source zone (content-sized with cap; scrolls internally) ---
        # Highlight toggle state (mutable closure — persists across
        # segment switches but is per-editor-instance).
        hl_state: dict = {"enabled": False}

        with ui.column().classes("w-full px-4 pt-3 pb-1 gap-1 shrink-0 no-wrap"):
            with ui.row().classes("w-full items-center justify-between"):
                ui.label("SOURCE").classes(
                    "text-[9px] font-black tracking-[0.2em] uppercase opacity-50"
                )
                # Toggle button for source-text highlights: glossary
                # terms (green), concepts (blue), agents/institutions (orange).
                hl_btn = ui.button(icon="format_underlined", on_click=lambda _: _toggle_hl()).props(
                    "flat round dense size=sm color=grey-6"
                ).tooltip("Toggle source highlights: glossary / concepts / agents / institutions")

            with ui.card().props("flat bordered").classes(
                "w-full rounded-xl p-4"
            ):
                source_label = ui.html(html_lib.escape(seg["source"]).replace("\n", "<br/>")).classes(
                    "leading-relaxed"
                ).style(
                    'font-family: "Inter", -apple-system, BlinkMacSystemFont, '
                    '"Segoe UI", Roboto, sans-serif; font-size: 16px; line-height: 1.625;'
                )

        # --- Target zone (flexes between min/max; scrolls internally) ---
        with ui.column().classes("w-full px-4 pt-2 pb-1 gap-1 shrink-0 no-wrap"):
            with ui.row().classes("w-full items-center justify-between"):
                ui.label("TARGET").classes("text-[9px] font-black tracking-[0.2em] uppercase opacity-50")
                ui.button(icon="help_outline", on_click=_open_markdown_help).props(
                    "flat round dense size=sm color=grey-6"
                ).tooltip("Markdown formatting marks")
            with ui.card().props("flat bordered").classes(
                "target-zone w-full rounded-xl p-0"
            ):
                with ui.element("div").classes("relative w-full"):
                    ghost_overlay = (
                        ui.html(f"<span>{html_lib.escape(seg['target'])}</span>")
                        .classes("absolute inset-0 pointer-events-none overflow-hidden z-10 ghost-prediction-overlay")
                        .props("id=sl-ghost-overlay")
                    )
                    # NiceGUI ui.textarea emits <textarea id="c{int}"> directly,
                    # so passing target_textarea.id to predictions.push_bundle is
                    # enough for the JS runtime to locate it via getElementById.
                    target_textarea = (
                        ui.textarea(value=seg["target"])
                        .bind_value(state.current, "target")
                        .props('borderless dense autogrow rows="5"')
                        .classes("w-full z-20 prediction-textarea")
                    )

        # --- QA zone (below target so warnings don't shift the focal field) ---
        qa_row = ui.column().classes("w-full px-4 gap-1 shrink-0")


        # --- Comments zone (translator notes + reviewer history) ---
        comments_zone = ui.column().classes("w-full px-4 pb-1 gap-1 shrink-0")
        with comments_zone:
            comments_handle = build_comments_panel(on_change=lambda: (state.notify("segments"), state.request_autosave()))
        # --- Footer (confirm bar) ---
        with ui.row().classes("w-full px-4 py-2 justify-between items-center shrink-0"):
            with ui.row().classes("items-center gap-4"):
                ui.label("⌘↵ confirm").classes(
                    "text-[10px] font-bold uppercase tracking-wider opacity-50"
                )
                ui.label("⌘↑ previous  ·  ⌘↓ next").classes(
                    "text-[10px] opacity-50"
                )
                confirm_btn = ui.button("CONFIRM", on_click=lambda _: on_confirm()).props(
                    "unelevated rounded color=positive"
                ).classes("px-8 py-2 font-black tracking-[.2em] text-[11px]")

        # --- Next rail (single-line context, click = navigate) ---
        next_strip = ui.row().classes(
            "w-full px-4 py-2 shrink-0 items-center gap-3 no-wrap cursor-pointer "
            "bg-gray-50 dark:bg-gray-800/60 hover:bg-primary/10 transition-colors "
            "border-t border-gray-200 dark:border-gray-700"
        ).on("click", lambda: state.set_active(state.active_index + 1))
        next_strip.tooltip("Go to next segment (⌘↓)")
        with next_strip:
            ui.icon("keyboard_arrow_down", size="14px").classes("opacity-40 shrink-0")
            next_caption = ui.label("").classes(
                "text-[10px] font-bold tabular-nums opacity-40 shrink-0 w-8 text-right"
            )
            next_label = ui.label("").classes("flex-1 min-w-0 text-xs opacity-60 truncate")

    refs = {
        "card": card,
        "header_index_label": header_index_label,
        "status_badge": status_badge,
        "source_label": source_label,
        "qa_row": qa_row,
        "comments_zone": comments_zone,
        "target_textarea": target_textarea,
        "ghost_overlay": ghost_overlay,
        "confirm_btn": confirm_btn,
        "prev_strip": prev_strip,
        "prev_label": prev_label,
        "prev_caption": prev_caption,
        "next_strip": next_strip,
        "next_label": next_label,
        "next_caption": next_caption,
    }

    def _rebuild_comments() -> None:
        if not state.segments:
            return
        seg = state.segments[state.active_index]
        comments_handle["rebuild"](seg, cm.AUTHOR_TRANSLATOR, round=0, review_id="")

    def _refresh_strips() -> None:
        """Update prev/next context strip text and visibility."""
        if not state.segments:
            prev_strip.set_visibility(False)
            next_strip.set_visibility(False)
            return
        idx = state.active_index
        if idx > 0:
            prev = state.segments[idx - 1]
            prev_label.set_text((prev.get("target") or prev.get("source", ""))[:200])
            prev_caption.set_text(f"#{prev['id'] + 1}")
            prev_strip.set_visibility(True)
        else:
            prev_strip.set_visibility(False)
        if idx < len(state.segments) - 1:
            nxt = state.segments[idx + 1]
            next_label.set_text(nxt.get("source", "")[:200])
            next_caption.set_text(f"#{nxt['id'] + 1}")
            next_strip.set_visibility(True)
        else:
            next_strip.set_visibility(False)
    def _paint_overlay_full(value: str) -> None:
        """Mirror a full textarea value into the ghost overlay. Used ONLY
        on segment-switch / external mutation (AI draft completion, intel
        click-to-insert). NOT called on every keystroke — that path is
        owned by the JS runtime's `P._paint`, which keeps the ghost
        fragment alive between server roundtrips."""
        if ghost_overlay.is_deleted:
            return
        ghost_overlay.set_content(f"<span>{html_lib.escape(value or '')}</span>")

    def _on_target_change(e):
        # Keep state.segments in sync with the bound textarea value.
        # Crucially: DO NOT repaint the overlay here. The JS runtime
        # repaints on every keystroke and any Python-side overlay write
        # races against it and wipes the ghost fragment.
        state.set_target(e.value or "")

    target_textarea.on_value_change(_on_target_change)

    def _src_tgt():
        return parse_lang_pair(state.lang_pair)

    async def _refresh_qa():
        if not state.segments:
            return
        idx = state.active_index
        seg_now = state.segments[idx]
        if not seg_now["target"].strip():
            if not qa_row.is_deleted:
                qa_row.clear()
            return
        src, tgt = _src_tgt()
        loop = asyncio.get_running_loop()

        def _run():
            g_hits = glossary.lookup_terms(seg_now["source"], src, tgt) if glossary else []
            return qa_engine.check_segment(seg_now["source"], seg_now["target"], g_hits, src_lang=src, tgt_lang=tgt, pipeline=state.pipeline) if qa_engine else []

        try:
            warnings = await loop.run_in_executor(None, _run)
        except Exception as e:
            print(f"[editor QA] {e}")
            return
        if state.active_index != idx or qa_row.is_deleted:
            return
        qa_row.clear()
        with qa_row:
            for w in warnings:
                is_err = w.get("type") == "error"
                with ui.row().classes(
                    "w-full items-center gap-2 px-2 py-1 rounded "
                    + ("bg-red-500/10" if is_err else "bg-amber-500/10")
                ):
                    ui.icon("error" if is_err else "warning", size="14px").props(
                        f"color={'negative' if is_err else 'warning'}")
                    ui.label(w.get("message", "")).classes("text-xs font-medium flex-1 min-w-0")
                    if w.get("action") == "fix_double_space":
                        def _fix(_e):
                            # High-level NiceGUI path: mutate the bound
                            # textarea element. set_value fires
                            # on_value_change -> _on_target_change ->
                            # state.set_target, which syncs segments and
                            # notifies "target" so QA re-runs and the
                            # warning clears. The ghost overlay is repainted
                            # via the documented external-mutation painter
                            # (the JS runtime does not repaint on a
                            # server-side set_value).
                            fixed = re.sub(r' {2,}', ' ', target_textarea.value or "")
                            if fixed == (target_textarea.value or ""):
                                return
                            target_textarea.set_value(fixed)
                            _paint_overlay_full(fixed)
                        ui.button("Fix", icon="auto_fix_high", on_click=_fix).props(
                            "flat dense unelevated color=warning"
                        ).classes("text-xs normal-case")


    def _toggle_hl():
        hl_state["enabled"] = not hl_state["enabled"]
        if hl_state["enabled"]:
            hl_btn.props("color=positive")
            background_tasks.create(_refresh_source_hl(), name="source_hl")
        else:
            hl_btn.props("color=grey-6")
            # Immediately reset to plain text.
            if not source_label.is_deleted:
                seg = state.segments[state.active_index] if state.segments else None
                txt = seg["source"] if seg else ""
                source_label.set_content(html_lib.escape(txt).replace("\n", "<br/>"))

    async def _refresh_source_hl():
        """Compute glossary/concept/agent matches for the current source
        segment and render coloured underlines. Runs off the UI thread
        so the segment switch stays responsive."""
        if not hl_state["enabled"] or not state.segments:
            return
        idx = state.active_index
        seg_now = state.segments[idx]
        src, tgt = _src_tgt()
        loop = asyncio.get_running_loop()
        def _compute() -> str:
            g_terms: list[str] = []
            c_terms: list[str] = []
            a_terms: list[str] = []
            inst_terms: list[str] = []
            try:
                if glossary:
                    for h in glossary.lookup_all_terms(seg_now["source"], src, tgt) or []:
                        s = h.get("source_term") or ""
                        if s:
                            g_terms.append(s)
            except Exception:
                pass
            try:
                if kg and hasattr(kg, "find_concepts_in_text"):
                    for c in kg.find_concepts_in_text(seg_now["source"]):
                        label = c.get("label") or ""
                        if label:
                            c_terms.append(label)
            except Exception:
                pass
            try:
                if kg and hasattr(kg, "find_agents_in_text"):
                    for a in kg.find_agents_in_text(seg_now["source"]):
                        name = a.get("name") or ""
                        if name:
                            a_terms.append(name)
                        for alt in a.get("alt_spellings") or []:
                            if alt:
                                a_terms.append(alt)
            except Exception:
                pass
            try:
                if kg and hasattr(kg, "find_institutions_in_text"):
                    for inst in kg.find_institutions_in_text(seg_now["source"]):
                        name = inst.get("name") or ""
                        if name:
                            inst_terms.append(name)
            except Exception:
                pass
            return _highlight_source(seg_now["source"], g_terms, c_terms, a_terms, inst_terms)

        try:
            html_content = await loop.run_in_executor(None, _compute)
        except Exception as e:
            print(f"[source highlight] {e}")
            return
        if state.active_index != idx or source_label.is_deleted:
            return
        source_label.set_content(html_content)
    def _on_active_change():
        if not state.segments:
            return
        idx = state.active_index
        seg_now = state.segments[idx]

        header_index_label.set_text(f"SEGMENT {seg_now['id'] + 1}")
        status_badge.set_text("CONFIRMED" if seg_now["status"] == "done" else "DRAFTING")
        status_badge.props(f'color={"positive" if seg_now["status"] == "done" else "info"}')
        # Source text: set plain escaped text immediately; if highlights
        # are enabled, _refresh_source_hl will replace it with coloured
        # underlines off the UI thread.
        source_label.set_content(html_lib.escape(seg_now["source"]).replace("\n", "<br/>"))
        # Initial overlay paint for the newly-active segment — this is the
        # one time Python writes the overlay; from here on, the JS runtime
        # owns it.
        _paint_overlay_full(seg_now["target"])
        if not qa_row.is_deleted:
            qa_row.clear()
        target_textarea.run_method("focus")
        _refresh_strips()

        src, tgt = _src_tgt()
        sid = id(state)
        background_tasks.create_lazy(
            predictions.push_bundle(target_textarea.id, seg_now["source"], src, tgt, tm, glossary, kg, client=state.client),
            name=f"push_bundle_{sid}",
        )
        background_tasks.create(_refresh_qa(), name="qa_refresh")
        if hl_state["enabled"]:
            background_tasks.create(_refresh_source_hl(), name="source_hl")
        _rebuild_comments()

    def _on_status_change():
        if not state.segments:
            return
        seg_now = state.segments[state.active_index]
        status_badge.set_text("CONFIRMED" if seg_now["status"] == "done" else "DRAFTING")
        status_badge.props(f'color={"positive" if seg_now["status"] == "done" else "info"}')

    def _on_target_notify():
        # Fires whenever state.set_target mutates the target. Sources:
        #   1. The user typing (via _on_target_change above).
        #   2. External mutations: intel-panel click-to-insert, AI draft
        #      completion.
        # For case (1) we MUST NOT repaint — JS owns the overlay during
        # typing and our paint would wipe the ghost fragment. For case (2)
        # the JS runtime needs to be re-seeded with the new value via the
        # textarea, which bind_value handles; the JS runtime's input
        # listener then repaints on the synthetic 'input' event that
        # insertAtCursor / acceptWord dispatch.
        # → No overlay write here. QA is the only thing to refresh.
        background_tasks.create(_refresh_qa(), name="qa_refresh_typing")

    state.subscribe("active_index", _on_active_change)
    state.subscribe("segments", _on_status_change)
    state.subscribe("target", _on_target_notify)


    async def _initial():
        seg_now = state.segments[state.active_index] if state.segments else None
        if seg_now is None:
            _refresh_strips()
            return
        src, tgt = _src_tgt()
        # Send the full target vocab pool ONCE — the JS runtime stores it
        # for O(log n) binary-search prefix matching. Subsequent segment
        # switches only send ~40 source-aligned candidates via push_bundle.
        await predictions.push_vocab(kg, tgt, client=state.client)
        await predictions.push_bundle(target_textarea.id, seg_now["source"], src, tgt, tm, glossary, kg, client=state.client)
        await _refresh_qa()
        _rebuild_comments()

    background_tasks.create(_initial(), name="editor_initial")

    return refs
