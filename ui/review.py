"""Review feature — three NiceGUI pages.

1. ``/review/{project_id}``      — translator-side review management.
2. ``/review/ext/{review_id}``    — external reviewer bilingual pane.
3. ``/review/merge/{review_id}``  — side-by-side merge view.

All pages use the same high-level NiceGUI API patterns as ``ui/workspace.py``
and ``ui/segment_editor.py``: ``ui.card``, ``ui.row``, ``ui.column``,
``ui.scroll_area``, ``ui.dialog``, ``background_tasks.create``,
``state.client`` context, and the shared CSS / dark-mode helpers from
``ui.settings``.
"""
from __future__ import annotations

import asyncio
import difflib
import html as html_lib
import json
import logging
from datetime import datetime
from typing import Any

from nicegui import background_tasks, ui

from translate_core import review_manager as rm
from translate_core import comments as cm
from ui.comments_panel import build as build_comments_panel
from ui.components import busy_overlay
from ui.segment_editor import _highlight_source

log = logging.getLogger(__name__)


# ======================================================================
# Shared helpers
# ======================================================================
def _fmt_remaining(expires_at: str) -> str:
    """Human-readable countdown to the funnel expiry."""
    if not expires_at:
        return "no expiry set"
    try:
        exp = datetime.fromisoformat(expires_at)
        delta = exp - datetime.now()
        if delta.total_seconds() <= 0:
            return "expired"
        hours = int(delta.total_seconds() // 3600)
        if hours >= 24:
            days = hours // 24
            return f"{days} day{'s' if days != 1 else ''} remaining"
        return f"{hours}h remaining"
    except Exception:
        return expires_at


def _is_expired(expires_at: str) -> bool:
    if not expires_at:
        return False
    try:
        return datetime.fromisoformat(expires_at) <= datetime.now()
    except Exception:
        return True


def _resources() -> dict[str, Any] | None:
    """Load shared app_state resources, mirroring ui/workspace.py:44-77."""
    import app_state

    tm = app_state.tm
    glossary = app_state.glossary
    kg = app_state.kg
    qa_engine = app_state.qa_engine
    parse_lang_pair = app_state.parse_lang_pair
    config = app_state.config
    load_project = app_state.load_project
    save_project = app_state.save_project
    save_pair_to_tm = app_state.save_pair_to_tm

    needed = (tm, glossary, kg, qa_engine, parse_lang_pair, config, load_project, save_project, save_pair_to_tm)
    if any(x is None for x in needed):
        return None
    return {
        "tm": tm,
        "glossary": glossary,
        "kg": kg,
        "qa_engine": qa_engine,
        "parse_lang_pair": parse_lang_pair,
        "config": config,
        "load_project": load_project,
        "save_project": save_project,
        "save_pair_to_tm": save_pair_to_tm,
    }


def _install_chrome() -> tuple | None:
    """Install shared CSS, dark mode, and predictions runtime.

    Returns ``(dm, page_client)`` or ``None`` if backend is not ready.
    """
    from ui import settings as ui_settings
    from ui import predictions

    res = _resources()
    if res is None:
        with ui.column().classes("w-full h-screen items-center justify-center"):
            ui.icon("hourglass_empty", size="48px").props("color=primary")
            ui.label("Backend still initializing — please reload in a moment.").classes(
                "text-lg mt-2"
            )
        return None

    import app_state as _ast
    if _ast.apply_colors is not None:
        _ast.apply_colors()
    ui.add_head_html(f"<style>{ui_settings.SHARED_CSS}</style>")
    predictions.inject_runtime()
    dm = ui_settings.install_dark_mode()
    page_client = ui.context.client
    return dm, page_client, res


def _logo_banner() -> None:
    """Compact Bel Translation Suite branding banner — same gradient + icon
    as the projects page (main.py page_home) so reviewers know which
    software they are working in."""
    with ui.row().classes(
        "w-full px-6 py-3 items-center gap-4 text-white shrink-0"
    ).style(
        "background: linear-gradient(135deg, #0f172a 0%, #1e293b 100%);"
    ):
        ui.icon("blur_on", size="28px").props("color=primary")
        with ui.column().classes("gap-0"):
            ui.label("Bel Translation Suite").classes(
                "text-lg font-black tracking-tighter"
            )
            ui.label("Professional Translation Workspace").classes(
                "text-[9px] font-bold uppercase tracking-[0.2em] opacity-60"
            )


# ======================================================================
# Page 1 — Translator-side review management
# ======================================================================
@ui.page("/review/{project_id}")
def page_review(project_id: str):
    """List reviews for a project, create new reviews, manage funnel."""

    chrome = _install_chrome()
    if chrome is None:
        return
    dm, page_client, res = chrome

    data = res["load_project"](project_id)
    if data is None:
        with ui.column().classes("w-full h-screen items-center justify-center"):
            ui.label("Project not found.").classes("text-red-500 text-lg")
            ui.button("← Back to projects", on_click=lambda: ui.navigate.to("/")).classes("mt-4")
        return

    filename = data.get("filename", project_id)
    _logo_banner()


    # ------------------------------------------------------------------
    # Top bar
    # ------------------------------------------------------------------
    with ui.card().classes(
        "w-full flex-row items-center justify-between rounded-none px-5 py-3 shrink-0"
    ).props("flat bordered"):
        with ui.row().classes("items-center gap-3"):
            ui.button(icon="arrow_back", on_click=lambda: ui.navigate.to("/")).props(
                "flat round dense"
            ).tooltip("Back to projects")
            with ui.column().classes("gap-0"):
                ui.label(filename).classes("text-sm font-bold leading-none")
                ui.label("Review management").classes("text-[10px] opacity-60")
            from ui import settings as _st
            _st.dark_toggle_button(dm)

        with ui.row().classes("gap-2 items-center"):
            ui.button(
                icon="translate",
                on_click=lambda: ui.navigate.to(f"/translate/{project_id}"),
            ).props("flat round dense color=grey-6").tooltip("Open in editor")
            ui.button(
                "New Review",
                icon="rate_review",
                on_click=lambda: _open_new_review_dialog(data, reviews_container, page_client),
            ).props("unelevated rounded color=positive").classes("text-[11px] font-bold")

    # ------------------------------------------------------------------
    # Reviews list
    # ------------------------------------------------------------------
    with ui.column().classes("w-full max-w-4xl mx-auto px-4 py-4 gap-4"):
        ui.label("ACTIVE REVIEWS").classes(
            "text-[10px] font-black uppercase tracking-[0.3em] opacity-60 px-2 mb-1"
        )
        reviews_container = ui.column().classes("w-full gap-3")
        _render_reviews(reviews_container, project_id, page_client, res)


def _render_reviews(container: ui.column, project_id: str, client, res: dict | None = None) -> None:
    """Render the list of review cards."""
    container.clear()
    reviews = rm.list_reviews(original_project_id=project_id)
    if not reviews:
        with container:
            with ui.column().classes("w-full items-center py-12 opacity-30"):
                ui.icon("inbox", size="48px")
                ui.label("No reviews yet").classes("text-base font-bold")
                ui.label("Click 'New Review' to create one").classes("text-xs")
        return

    glossary = res.get("glossary") if res else None
    with container:
        for r in reviews:
            _render_review_card(r, container, project_id, client, glossary)


def _render_review_card(
    r: dict, container: ui.column, project_id: str, client, glossary=None
) -> None:
    """Render a single review card with context-appropriate buttons."""
    review_id = r["review_id"]
    n_segs = len(r.get("segments", []))
    status = r.get("status", "open")
    funnel_active = r.get("funnel_active", False)
    expires = r.get("funnel_expires_at", "")
    expired = _is_expired(expires) if expires else False
    round_trip = r.get("round_trip_count", 0)

    # Determine card state
    if status == rm.STATUS_CLOSED:
        status_color = "grey-6"
        status_text = "closed"
    elif status == rm.STATUS_MERGED:
        status_color = "positive"
        status_text = f"merged (round {round_trip + 1})"
    elif expired or not funnel_active:
        status_color = "amber-8"
        status_text = "expired"
    else:
        status_color = "info"
        status_text = status

    with ui.card().props("flat bordered").classes(
        "w-full p-4 rounded-2xl flex flex-col gap-3"
    ):
        # Header row
        with ui.row().classes("w-full justify-between items-center"):
            with ui.row().classes("items-center gap-3"):
                ui.icon("rate_review", size="20px").props(f"color={status_color}")
                with ui.column().classes("gap-0"):
                    ui.label(f"{review_id} · {n_segs} segments").classes(
                        "text-sm font-bold"
                    )
                    ui.label(status_text).classes(
                        f"text-[10px] font-black uppercase tracking-widest text-{status_color}"
                    )
            if round_trip > 0:
                ui.badge(f"round {round_trip + 1}", color="primary").classes(
                    "text-[9px]"
                )

        # Funnel info
        if r.get("funnel_url"):
            with ui.row().classes("w-full items-center gap-2"):
                ui.icon("link", size="14px").props("color=grey-6")
                url_text = r["funnel_url"] + f"/review/ext/{review_id}"
                ui.label(url_text).classes(
                    "text-xs font-mono opacity-70 flex-1 min-w-0 truncate"
                )
                def _do_copy(_, t=url_text):
                    ui.run_javascript(
                        f"""(function() {{
                            var text = {json.dumps(t)};
                            if (navigator.clipboard && navigator.clipboard.writeText) {{
                                navigator.clipboard.writeText(text).catch(function() {{
                                    _fallbackCopy(text);
                                }});
                            }} else {{
                                _fallbackCopy(text);
                            }}
                            function _fallbackCopy(text) {{
                                var ta = document.createElement('textarea');
                                ta.value = text;
                                ta.style.position = 'fixed';
                                ta.style.opacity = '0';
                                document.body.appendChild(ta);
                                ta.select();
                                try {{ document.execCommand('copy'); }} catch(e) {{}}
                                document.body.removeChild(ta);
                            }}
                        }})()"""
                    )
                    ui.notify("Link copied to clipboard", type="positive", timeout=2000)

                ui.button(
                    icon="content_copy",
                    on_click=_do_copy,
                ).props("flat round dense size=sm color=grey-6").tooltip("Copy link")
            if funnel_active and not expired:
                ui.label(f"Valid until: {expires[:16].replace('T', ' ')} ({_fmt_remaining(expires)})").classes(
                    "text-[10px] font-medium opacity-60 pl-6"
                )
            elif expired:
                ui.label(f"Expired: {expires[:16].replace('T', ' ')}").classes(
                    "text-[10px] font-medium text-amber-500 pl-6"
                )

        # Action buttons row
        with ui.row().classes("w-full items-center gap-2 pt-1"):
            # Merge view — always available when there are segments
            ui.button(
                "Merge view",
                icon="difference",
                on_click=lambda _, rid=review_id: ui.navigate.to(f"/review/merge/{rid}"),
            ).props("flat dense color=primary").classes("text-[11px]")

            ui.button(
                "Export table",
                icon="grid_on",
                on_click=lambda _, r=r, gl=glossary: _export_review_table(r, glossary=gl),
            ).props("flat dense color=teal").classes("text-[11px]").tooltip(
                "Download bilingual review table (DOCX)"
            )

            if funnel_active and not expired:
                # Active funnel: prolong + stop
                ui.button(
                    "Prolong",
                    icon="schedule",
                    on_click=lambda _, r=r, c=container: _prolong_dialog(r, c, project_id, client),
                ).props("flat dense color=warning").classes("text-[11px]")
                ui.button(
                    "Stop funnel",
                    icon="close",
                    on_click=lambda _, r=r, c=container: _stop_funnel(r, c, project_id, client),
                ).props("flat dense color=negative").classes("text-[11px]")
            elif expired and status not in (rm.STATUS_MERGED, rm.STATUS_CLOSED):
                # Expired but not merged: prolong & restart
                ui.button(
                    "Prolong & restart",
                    icon="restart_alt",
                    on_click=lambda _, r=r, c=container: _restart_funnel(r, c, project_id, client),
                ).props("flat dense color=warning").classes("text-[11px]")

            if status == rm.STATUS_MERGED:
                # Merged: allow reopening for another reviewer round
                ui.button(
                    "Reopen for reviewer",
                    icon="replay",
                    on_click=lambda _, r=r, c=container: _reopen_review(r, c, project_id, client),
                ).props("flat dense color=primary").classes("text-[11px]")

            ui.button(
                icon="delete",
                on_click=lambda _, rid=review_id, c=container: _delete_review(rid, c, project_id, client),
            ).props("flat round dense size=sm color=grey-5").classes("ml-auto").tooltip("Delete review")


# --- Dialog actions --------------------------------------------------

def _open_new_review_dialog(data: dict, container: ui.column, client) -> None:
    """New Review dialog with segment selection + funnel validity."""
    segs = data.get("segments", [])
    done_segs = [s for s in segs if s.get("status") == "done"]

    with ui.dialog() as dialog, ui.card().classes("min-w-[520px] max-w-[90vw]"):
        ui.label("New Review").classes("text-h6 mb-2")

        # Segment selection mode
        ui.label("Segment selection").classes("text-caption font-bold mt-2")
        mode = ui.toggle(
            {
                "all_done": f"All completed ({len(done_segs)})",
                "range": "Range",
                "commented": "Only with comments",
            },
            value="all_done",
        ).classes("w-full")

        # Range inputs
        range_row = ui.row().classes("w-full items-center gap-2")
        with range_row:
            ui.label("From #").classes("text-xs")
            range_from = ui.number(value=0, min=0, max=len(segs) - 1).props("outlined dense").classes("w-20")
            ui.label("to #").classes("text-xs")
            range_to = ui.number(value=len(segs) - 1, min=0, max=len(segs) - 1).props("outlined dense").classes("w-20")
        range_row.set_visibility(False)

        # Commented-only info
        commented_segs = [s for s in segs if s.get("comments")]
        commented_info = ui.label(
            f"{len(commented_segs)} segment{'s' if len(commented_segs) != 1 else ''} with comments"
        ).classes("text-xs opacity-70")
        commented_info.set_visibility(False)

        selected_count_label = ui.label(f"{len(done_segs)} segments selected").classes(
            "text-xs font-medium opacity-70"
        )

        def _on_mode_change(e):
            range_row.set_visibility(e.value == "range")
            commented_info.set_visibility(e.value == "commented")
            if e.value == "all_done":
                selected_count_label.set_text(f"{len(done_segs)} segments selected")
            elif e.value == "range":
                _update_range_count()
            elif e.value == "commented":
                selected_count_label.set_text(
                    f"{len(commented_segs)} segments selected"
                )

        def _update_range_count():
            f = int(range_from.value or 0)
            t = int(range_to.value or 0)
            count = max(0, t - f + 1)
            selected_count_label.set_text(f"{count} segments selected")

        mode.on_value_change(_on_mode_change)
        range_from.on_value_change(lambda _: _update_range_count())
        range_to.on_value_change(lambda _: _update_range_count())

        # Reviewer name
        reviewer_name = ui.input("Reviewer name (optional)").props("outlined dense").classes("w-full mt-2")

        # Funnel validity
        with ui.row().classes("w-full items-center gap-2 mt-2"):
            ui.label("Funnel validity:").classes("text-xs font-bold")
            validity = ui.number(value=rm.DEFAULT_VALIDITY_DAYS, min=1, max=30).props(
                "outlined dense"
            ).classes("w-20")
            ui.label("days").classes("text-xs opacity-60")

        # Action buttons
        with ui.row().classes("w-full justify-end gap-2 mt-3"):
            ui.button("Cancel", on_click=lambda: dialog.close()).props("flat")

            async def _create():
                # Gather selected segment IDs
                if mode.value == "all_done":
                    selected_ids = [s["id"] for s in done_segs]
                elif mode.value == "range":
                    f = int(range_from.value or 0)
                    t = int(range_to.value or 0)
                    selected_ids = list(range(f, t + 1))
                elif mode.value == "commented":
                    selected_ids = [s["id"] for s in segs if s.get("comments")]
                else:
                    selected_ids = [s["id"] for s in done_segs]

                if not selected_ids:
                    ui.notify("Select at least one segment", type="warning")
                    return

                validity_days = int(validity.value or rm.DEFAULT_VALIDITY_DAYS)

                ui.notify("Creating review clone…")
                clone = rm.create_review_clone(
                    data,
                    segment_ids=selected_ids,
                    reviewer_name=reviewer_name.value or "",
                    validity_days=validity_days,
                )
                rm.save_review(clone)

                # Start funnel
                try:
                    async with busy_overlay("Starting Tailscale funnel…"):
                        url, expires = await asyncio.get_running_loop().run_in_executor(
                            None,
                            lambda: rm.start_funnel(8080, validity_days),
                        )
                    clone["funnel_url"] = url
                    clone["funnel_expires_at"] = expires
                    clone["funnel_active"] = True
                    rm.save_review(clone)
                    full_url = f"{url}/review/ext/{clone['review_id']}"
                    ui.notify(f"Review created. Funnel: {full_url}", type="positive", timeout=5000)
                except Exception as e:
                    log.warning("funnel start: %s", e)
                    ui.notify(
                        f"Clone created but funnel failed: {e}",
                        type="warning",
                        timeout=5000,
                    )

                dialog.close()
                pid = data.get("project_id") or data.get("id") or ""
                _render_reviews(container, pid, client)

            ui.button("Create & Start Funnel", icon="rate_review", on_click=_create).props(
                "unelevated color=positive"
            )

    dialog.open()




def _prolong_dialog(r: dict, container: ui.column, project_id: str, client) -> None:
    with ui.dialog() as dialog, ui.card().classes("min-w-[320px]"):
        ui.label("Prolong funnel").classes("text-h6")
        ui.label(f"Current expiry: {r.get('funnel_expires_at', '?')[:16].replace('T', ' ')}").classes(
            "text-xs opacity-70"
        )
        with ui.row().classes("items-center gap-2 mt-2"):
            ui.label("Extend by")
            extra = ui.number(value=3, min=1, max=30).props("outlined dense").classes("w-20")
            ui.label("days")

        with ui.row().classes("w-full justify-end gap-2 mt-3"):
            ui.button("Cancel", on_click=lambda: dialog.close()).props("flat")
            ui.button("Prolong", on_click=lambda: _do_prolong(r, int(extra.value or 1), dialog, container, project_id, client)).props(
                "unelevated color=warning"
            )
    dialog.open()


def _do_prolong(r: dict, extra_days: int, dialog, container, project_id, client) -> None:
    new_expiry = rm.prolong_funnel(r, extra_days)
    rm.save_review(r)
    dialog.close()
    ui.notify(f"Funnel prolonged until {new_expiry[:16]}", type="positive")
    _render_reviews(container, project_id, client)


def _stop_funnel(r: dict, container, project_id, client) -> None:
    r["funnel_active"] = False
    rm.save_review(r)
    rm.stop_funnel()
    ui.notify("Funnel stopped", type="warning")
    _render_reviews(container, project_id, client)


async def _restart_funnel(r: dict, container, project_id, client) -> None:
    validity = r.get("funnel_validity_days", rm.DEFAULT_VALIDITY_DAYS)
    try:
        async with busy_overlay("Restarting funnel…"):
            url, expires = await asyncio.get_running_loop().run_in_executor(
                None, lambda: rm.start_funnel(8080, validity)
            )
        r["funnel_url"] = url
        r["funnel_expires_at"] = expires
        r["funnel_active"] = True
        rm.save_review(r)
        ui.notify("Funnel restarted", type="positive")
    except Exception as e:
        ui.notify(f"Failed: {e}", type="negative")
    _render_reviews(container, project_id, client)


async def _reopen_review(r: dict, container, project_id, client) -> None:
    validity = r.get("funnel_validity_days", rm.DEFAULT_VALIDITY_DAYS)
    try:
        async with busy_overlay("Reopening review…"):
            url = await asyncio.get_running_loop().run_in_executor(
                None, lambda: rm.reopen_review(r, validity)
            )
        ui.notify(f"Review reopened. Funnel: {url}", type="positive", timeout=5000)
    except Exception as e:
        ui.notify(f"Failed: {e}", type="negative")
    _render_reviews(container, project_id, client)


def _export_review_table(r: dict, glossary=None) -> None:
    """Export a review clone as a bilingual table DOCX and trigger download."""
    from translate_core.doc_parser import DocumentParser

    clone = rm.load_review(r["review_id"]) if "review_id" in r else r
    if clone is None:
        ui.notify("Review data not found", type="negative")
        return
    out = rm.REVIEWS_DIR / f"review_table_{clone.get('review_id', 'table')}.docx"
    try:
        DocumentParser().compile_review_table_docx(clone, out, glossary=glossary)
        if out.exists():
            filename = f"review_{clone.get('original_filename', 'table')}.docx"
            ui.download(out.read_bytes(), filename)
            out.unlink(missing_ok=True)
            return
    except Exception as e:
        log.error("review table export: %s", e)
    ui.notify("Export failed", type="negative")


def _ensure_review_para_unit_idx(
    segs: list[dict], project_id: str, filename: str, proj_dir,
) -> None:
    """Ensure every body segment in *segs* carries ``para_unit_idx`` (the
    source paragraph it belongs to) so the academic review export groups
    split-apart segments back into one DOCX paragraph per source
    paragraph — exactly matching the source layout, with no text splitting.

    Review segments are an in-memory merged list (reviewer suggestions
    overlaid on the original project), so para_unit_idx is re-derived
    on each export from the original project's stored source file."""
    if any(s.get("para_unit_idx") is not None for s in segs):
        return  # already present
    import os as _os
    suffix = _os.path.splitext(filename or "")[1].lower()
    src_path = proj_dir / f"{project_id}{suffix}" if proj_dir is not None else None
    if src_path is None or not src_path.exists():
        return  # cannot re-derive; export falls back to per-segment paragraphs
    try:
        from collections import OrderedDict
        from translate_core.book_outline import split_paragraphs_with_unit_ids
        from translate_core.pdf_format_capture import attach_unit_ids_to_segments
        from translate_core.doc_parser import DocumentParser
        import config as _config
        parser = DocumentParser()
        if suffix == ".docx":
            md = parser.docx_to_markdown(src_path)
        else:
            md, _ = parser.to_markdown_with_meta(src_path, preprocess=True)
        units: OrderedDict[int, list[str]] = OrderedDict()
        for txt, uid in split_paragraphs_with_unit_ids(md, max_chars=_config.SEGMENT_MAX_CHARS):
            units.setdefault(uid, []).append(txt)
        unit_texts = [" ".join(units[i]) for i in sorted(units)]
        attach_unit_ids_to_segments(segs, unit_texts)
    except Exception as ex:
        log.warning("review para_unit_idx re-derive failed (non-fatal): %s", ex)


def _compile_review_md(
    segments: list[dict],
    use_target: bool = True,
    comments_mode: str = cm.EXPORT_NONE,
) -> str:
    """Build markdown for DOCX/TXT export from review segments.

    Mirrors workspace._compile_md.  When *use_target* is True the
    reviewer's suggestion (``reviewer_target``) is preferred, falling
    back to ``target`` then ``source``.  When False only ``source`` is
    used (reorganized-source export).  *comments_mode* injects segment
    comments into the markdown stream (none / translator / all).
    """
    import re as _re
    fn_def_re = _re.compile(r"^\[\^(\w+)\]:")
    _FN_DEF_LINE_RE = _re.compile(r"^\[\^(\w+)\]:")
    lines: list[str] = []
    i = 0
    while i < len(segments):
        s = segments[i]
        src = s.get("source", "").lstrip()
        if fn_def_re.match(src):
            j = i + 1
            while j < len(segments):
                nxt = segments[j].get("source", "").lstrip()
                if fn_def_re.match(nxt):
                    break
                j += 1
            parts: list[str] = []
            for k in range(i, j):
                seg = segments[k]
                if use_target:
                    txt = seg.get("reviewer_target", "").strip() or seg.get("target", "").strip()
                    # A footnote-def segment whose target is not itself a
                    # footnote def (no [^N]: prefix) is a malformed
                    # translation — fall back to the source def so the
                    # footnote is not lost in export.
                    if txt and not _FN_DEF_LINE_RE.match(txt):
                        txt = seg.get("source", "").strip()
                    if not txt:
                        txt = seg.get("source", "").strip()
                else:
                    txt = seg.get("source", "").strip()
                if txt:
                    parts.append(txt)
            fn_text = " ".join(parts)
            if comments_mode != cm.EXPORT_NONE:
                for k in range(i, j):
                    seg = segments[k]
                    c_text = cm.format_comments_for_export(seg, comments_mode)
                    if c_text:
                        fn_text += c_text
            lines.append(fn_text)
            i = j
        else:
            if use_target:
                txt = s.get("reviewer_target", "").strip() or s.get("target", "").strip()
                if not txt:
                    txt = s.get("source", "").strip()
            else:
                txt = s.get("source", "").strip()
            if txt:
                lines.append(txt)
            if comments_mode != cm.EXPORT_NONE:
                c_text = cm.format_comments_for_export(s, comments_mode)
                if c_text:
                    lines.append(c_text)
            i += 1
    return "\n\n".join(lines)


def _build_merged_segments(clone: dict, original_project: dict) -> list[dict]:
    """Overlay reviewer suggestions and clone comments onto the full
    original project segment list.

    For each original segment whose ID matches a clone segment with a
    non-empty ``reviewer_target``, the suggestion replaces ``target`` and
    the clone's comments are carried over (so comments-in-export works).
    All other segments keep their original data.
    """
    reviewer_map: dict[int, dict] = {}
    for cseg in clone.get("segments", []):
        rt = (cseg.get("reviewer_target") or "").strip()
        if cseg.get("original_id") is not None:
            reviewer_map[cseg["original_id"]] = cseg
    full_segs: list[dict] = []
    for s in original_project.get("segments", []):
        sid = s.get("id")
        cseg = reviewer_map.get(sid) if sid is not None else None
        if cseg and (cseg.get("reviewer_target") or "").strip():
            merged = dict(s)
            merged["target"] = cseg["reviewer_target"]
            # Carry clone comments so comments-in-export sees them.
            merged["comments"] = cm.ensure_comments(cseg)
            full_segs.append(merged)
        elif cseg:
            # Segment was reviewed but no suggestion — still carry comments.
            merged = dict(s)
            merged["comments"] = cm.ensure_comments(cseg)
            full_segs.append(merged)
        else:
            full_segs.append(s)
    return full_segs


async def _delete_review(review_id: str, container, project_id, client) -> None:
    from ui.components import confirm_dialog
    if await confirm_dialog(
        f"Delete review {review_id}? This cannot be undone.",
        confirm_label="Delete",
    ):
        rm.delete_review(review_id)
        ui.notify("Review deleted", type="warning")
        _render_reviews(container, project_id, client)


# ======================================================================
# Page 2 — External reviewer pane
# ======================================================================
@ui.page("/review/ext/{review_id}")
def page_review_ext(review_id: str):
    """External reviewer bilingual pane — 20+ segments, readable flow."""
    chrome = _install_chrome()
    if chrome is None:
        return
    dm, page_client, res = chrome

    clone = rm.load_review(review_id)
    if clone is None:
        with ui.column().classes("w-full h-screen items-center justify-center"):
            ui.icon("link_off", size="48px").props("color=negative")
            ui.label("Review not found or link is invalid.").classes("text-lg text-red-500 mt-2")
        return

    # Check funnel status
    if not clone.get("funnel_active", False) or _is_expired(clone.get("funnel_expires_at", "")):
        with ui.column().classes("w-full h-screen items-center justify-center gap-4"):
            ui.icon("schedule", size="48px").props("color=warning")
            ui.label("This review link has expired.").classes("text-lg text-amber-500")
            ui.label("Please ask the translator to prolong the link.").classes("text-sm opacity-60")
        return
    _logo_banner()


    # Load the clone into a WorkspaceState-compatible dict.
    ws_dict = dict(clone)
    ws_dict["project_id"] = review_id  # so WorkspaceState is happy
    ws_dict["filename"] = clone.get("original_filename", "Review")

    # Custom save callback — WorkspaceState autosaves its segment list
    # (with "target" as the edited field). In the reviewer page, "target"
    # is read-only — the reviewer edits "reviewer_target" via the
    # suggestion textarea. So we must NOT replace clone["segments"] with
    # WorkspaceState's copy, which would clobber the original translations
    # via set_active's current["target"] writeback. Only sync active_index.
    def _save_review_ws(ws: dict) -> None:
        clone["active_index"] = ws.get("active_index", 0)
        rm.save_review(clone)

    from ui.state import WorkspaceState

    state = WorkspaceState(ws_dict, save_callback=_save_review_ws, client=page_client)

    deps = {
        "tm": res["tm"],
        "glossary": res["glossary"],
        "kg": res["kg"],
        "qa_engine": res["qa_engine"],
        "parse_lang_pair": res["parse_lang_pair"],
    }

    # ------------------------------------------------------------------
    # Top bar — compact, reviewer-focused
    # ------------------------------------------------------------------
    with ui.card().classes(
        "w-full flex-row items-center justify-between rounded-none px-5 py-2 shrink-0 sticky top-0 z-50 bg-white/95 dark:bg-slate-900/95 backdrop-blur-sm"
    ).props("flat bordered"):
        with ui.row().classes("items-center gap-3"):
            ui.icon("rate_review", size="20px").props("color=primary")
            with ui.column().classes("gap-0"):
                ui.label(clone.get("original_filename", "Review")).classes(
                    "text-sm font-bold leading-none"
                )
                ui.label(f"Review · {len(clone['segments'])} segments").classes(
                    "text-[10px] opacity-60"
                )

        with ui.row().classes("gap-2 items-center"):
            # Save indicator — same pattern as workspace.py:174-194
            # but driven by the reviewer's own save calls (rm.save_review)
            # rather than WorkspaceState's autosave, since the reviewer
            # page doesn't use WorkspaceState for segment persistence.
            save_label = ui.label("✓ Saved").classes(
                "text-[9px] font-bold uppercase tracking-wider text-positive"
            )

            def _set_save_status(status: str):
                try:
                    with page_client:
                        if status == "saved":
                            text, color = "✓ Saved", "text-positive"
                        elif status == "saving":
                            text, color = "Saving…", "text-amber-500"
                        else:
                            text, color = "● Unsaved", "text-grey-500"
                        save_label.set_text(text)
                        save_label.classes(
                            remove="text-positive text-amber-500 text-grey-500",
                            add=color,
                        )
                except Exception:
                    pass

            # Reviewer name input
            reviewer_input = ui.input(
                placeholder="Your name",
                value=clone.get("reviewer_name", ""),
            ).props("outlined dense").classes("w-40 text-xs")
            ui.button(icon="save", on_click=lambda: _save_reviewer_name(clone, reviewer_input, _set_save_status)).props(
                "flat round dense color=positive"
            ).tooltip("Save your name")
            # ── Export dropdown — mirrors the workspace Export menu ──
            import app_state as _ast
            _proj_dir = _ast.PROJECTS_DIR
            _doc_parser = _ast.doc_parser

            def _open_review_export_dialog(export_type: str) -> None:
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
                            on_click=lambda: (
                                _run_review_export(export_type, mode.value),
                                dialog.close(),
                            ),
                        ).props("unelevated color=positive")
                dialog.open()

            def _run_review_export(export_type: str, comments_mode: str) -> None:
                rm.save_review(clone)
                orig = res["load_project"](clone.get("original_project_id", ""))
                if orig is not None:
                    segs = _build_merged_segments(clone, orig)
                    filename = orig.get("filename", clone.get("original_filename", "review"))
                    pipeline = orig.get("pipeline", "academic")
                    house_style = orig.get("house_style", clone.get("house_style", ""))
                else:
                    segs = clone.get("segments", [])
                    filename = clone.get("original_filename", "review")
                    pipeline = clone.get("pipeline", "academic")
                    house_style = clone.get("house_style", "")
                from translate_core.publisher_styles import resolve_typography
                _house_typo = resolve_typography(house_style)
                review_id = clone.get("review_id", "doc")

                if export_type == "target_docx":
                    _do_export_target(segs, filename, pipeline, comments_mode,
                                      _house_typo, review_id, _proj_dir, _doc_parser)
                elif export_type == "source_docx":
                    _do_export_source(segs, filename, comments_mode,
                                      _house_typo, review_id, _proj_dir, _doc_parser)
                elif export_type == "txt":
                    _do_export_txt(segs, filename, comments_mode)

                ui.notify(
                    "Formatting check of the final document has not yet been "
                    "performed. The exported DOCX may differ from the final layout.",
                    type="warning",
                    timeout=8000,
                )

            def _do_export_target(segs, filename, pipeline, comments_mode,
                                  house_typo, review_id, proj_dir, parser):
                md = _compile_review_md(segs, use_target=True, comments_mode=comments_mode)
                out = rm.REVIEWS_DIR / f"compiled_target_{review_id}.docx"
                from translate_core.doc_parser import DocumentParser

                if pipeline == "simple":
                    # Simple pipeline: preserve original formatting via template
                    if proj_dir is not None:
                        template = proj_dir / f"{clone.get('original_project_id', '')}.docx"
                        if template.exists() and parser is not None:
                            # Re-link paragraph indices if the project's
                            # autosave stripped them — mirrors workspace's
                            # _export_target_docx simple branch. Without this,
                            # compile_from_template can't map translated text
                            # onto the original DOCX layout. The merged review
                            # segs are in-memory, so we mutate in place and do
                            # NOT persist (no autosave).
                            if not any("docx_para_idx" in s for s in segs):
                                n_linked = parser.relink_docx_para_idx(template, segs)
                                n_translated = sum(
                                    1 for s in segs
                                    if (s.get("reviewer_target") or s.get("target") or "").strip()
                                )
                                msg = f"Re-linked {n_linked}/{n_translated} segments to original layout"
                                ui.notify(msg, type="warning" if n_linked < n_translated else "positive")
                            try:
                                parser.compile_from_template(
                                    template, out, segs, comments_mode=comments_mode,
                                )
                                if out.exists():
                                    ui.download(out.read_bytes(), f"translated_{filename}")
                                    out.unlink(missing_ok=True)
                                    return
                            except Exception as e:
                                log.error("review template export: %s", e)
                        else:
                            ui.notify(
                                "No original DOCX — exporting with generic styling",
                                type="warning",
                            )
                    # Simple fallback: no segments= (markdown-driven only)
                    try:
                        DocumentParser().compile_to_designed_docx(
                            md, out, house_typography=house_typo,
                        )
                        if out.exists():
                            ui.download(out.read_bytes(), f"translated_{filename}")
                            out.unlink(missing_ok=True)
                            return
                    except Exception as e:
                        log.error("review target export: %s", e)
                    ui.notify("Export failed", type="negative")

                elif pipeline == "academic":
                    # Academic pipeline: restyled DOCX with real footnotes
                    from translate_core.doc_parser import footnote_alignment_report
                    report = footnote_alignment_report(segs)
                    if not report["aligned"]:
                        ui.notify(
                            f"{report['refs']} footnote refs vs {report['defs']} definitions — "
                            "misnumbered footnotes will be wrong in the DOCX; "
                            "run scripts/repair_book_footnotes.py",
                            type="warning",
                        )
                    try:
                        _ensure_review_para_unit_idx(
                            segs, clone.get("original_project_id", ""), filename, proj_dir,
                        )
                        DocumentParser().compile_to_designed_docx(
                            md, out, segments=segs, house_typography=house_typo,
                        )
                        if out.exists():
                            ui.download(out.read_bytes(), f"translated_{filename}")
                            out.unlink(missing_ok=True)
                            return
                    except Exception as e:
                        log.error("review target export: %s", e)
                    ui.notify("Export failed", type="negative")

                else:
                    # Unknown pipeline — same as simple fallback
                    try:
                        DocumentParser().compile_to_designed_docx(
                            md, out, house_typography=house_typo,
                        )
                        if out.exists():
                            ui.download(out.read_bytes(), f"translated_{filename}")
                            out.unlink(missing_ok=True)
                            return
                    except Exception as e:
                        log.error("review target export: %s", e)
                    ui.notify("Export failed", type="negative")

            def _do_export_source(segs, filename, comments_mode,
                                  house_typo, review_id, proj_dir, parser):
                md = _compile_review_md(segs, use_target=False, comments_mode=comments_mode)
                out = rm.REVIEWS_DIR / f"compiled_source_{review_id}.docx"
                try:
                    from translate_core.doc_parser import DocumentParser
                    DocumentParser().compile_to_designed_docx(
                        md, out, house_typography=house_typo,
                    )
                    if out.exists():
                        ui.download(out.read_bytes(), f"reorganized_source_{filename}")
                        out.unlink(missing_ok=True)
                        return
                except Exception as e:
                    log.error("review source export: %s", e)
                ui.notify("Export failed", type="negative")

            def _do_export_txt(segs, filename, comments_mode):
                content = _compile_review_md(segs, use_target=True, comments_mode=comments_mode)
                ui.download(content.encode("utf-8"), f"translated_{filename}.txt")

            def _open_review_change_style():
                from translate_core.publisher_styles import get_style_options, get_style_label
                with ui.dialog() as dialog, ui.card().classes("min-w-[360px]"):
                    ui.label("Change house style").classes("text-lg font-bold mb-2")
                    options = get_style_options()
                    style_select = ui.select(
                        options,
                        label="Publisher",
                        value=clone.get("house_style", ""),
                    ).classes("w-full")

                    def _apply():
                        chosen = style_select.value
                        if chosen:
                            clone["house_style"] = chosen
                            rm.save_review(clone)
                            ui.notify(f"House style set to {get_style_label(chosen)}", type="positive")
                        dialog.close()

                    with ui.row().classes("w-full justify-end mt-4"):
                        ui.button("Cancel", on_click=dialog.close).props("flat")
                        ui.button("Apply", on_click=_apply).props("color=positive")
                dialog.open()

            with ui.dropdown_button("Export translated document", icon="file_download", auto_close=True).props(
                "rounded unelevated dense color=positive"
            ):
                ui.item("Translated document (.docx)", on_click=lambda: _open_review_export_dialog("target_docx"))
                ui.separator()
                ui.item("Change house style…", on_click=_open_review_change_style)


            from ui import settings as ui_settings
            ui_settings.dark_toggle_button(dm)
            # Source highlight toggle — on by default for reviewers.
            hl_state: dict = {"enabled": True, "labels": []}
            hl_btn = ui.button(
                icon="format_underlined",
                on_click=lambda _: _toggle_reviewer_hl(),
            ).props("flat round dense size=sm color=positive").tooltip(
                "Toggle source highlights: glossary / concepts / agents"
            )

            def _toggle_reviewer_hl():
                hl_state["enabled"] = not hl_state["enabled"]
                if hl_state["enabled"]:
                    hl_btn.props("color=positive")
                    _apply_reviewer_highlights(
                        hl_state["labels"], deps, state, page_client,
                    )
                else:
                    hl_btn.props("color=grey-6")
                    for lbl, src_text in hl_state["labels"]:
                        if not lbl.is_deleted:
                            lbl.set_content(
                                html_lib.escape(src_text).replace("\n", "<br/>")
                            )

    # ------------------------------------------------------------------
    # Layout: right drawer for intel panels (always visible alongside
    # segments), main area for segments + download/complete in a single
    # page scroll. No nested scroll_areas.
    # ------------------------------------------------------------------
    from ui.intel_panel import _truncate, _kg_query, _render_hit_fn
    from ui.kg_search import highlight_query
    from nicegui import run
    import re

    glossary = deps["glossary"]
    kg = deps["kg"]
    parse_lang_pair = deps["parse_lang_pair"]

    # ── Right drawer: intel panels ──────────────────────────────
    with (
        ui.right_drawer(value=True, fixed=True)
        .props('width=380 bordered :breakpoint="1280"')
    ) as drawer:
        with ui.column().classes("w-full p-4").style("gap: 0.5rem;"):

            # ---- Glossary
            with ui.card().props("flat bordered").classes("w-full p-3 rounded-2xl"):
                with ui.row().classes("w-full items-center").style("gap: 0.5rem; margin-bottom: 0.5rem;"):
                    ui.icon("menu_book", size="16px").props("color=primary")
                    ui.label("GLOSSARY").classes(
                        "text-[10px] font-black tracking-[.3em] opacity-70"
                    )
                gl_container = ui.column().classes("w-full").style("gap: 0.5rem;")

            # ---- KG hits
            with ui.card().props("flat bordered").classes("w-full p-3 rounded-2xl"):
                with ui.row().classes("w-full items-center").style("gap: 0.5rem; margin-bottom: 0.5rem;"):
                    ui.icon("account_tree", size="16px").props("color=primary")
                    ui.label("KNOWLEDGE GRAPH").classes(
                        "text-[10px] font-black tracking-[.3em] opacity-70"
                    )
                kg_container = ui.column().classes("w-full").style("gap: 0.5rem;")

            # ---- Find & Replace
            with ui.card().props("flat bordered").classes("w-full p-3 rounded-2xl"):
                with ui.row().classes("w-full items-center").style("gap: 0.5rem; margin-bottom: 0.5rem;"):
                    ui.icon("find_replace", size="16px").props("color=primary")
                    ui.label("FIND & REPLACE").classes(
                        "text-[10px] font-black tracking-[.3em] opacity-70"
                    )
                fr_find_input = (
                    ui.input(placeholder="Find in your suggested edits")
                    .props("dense outlined clearable")
                    .classes("w-full")
                )
                fr_replace_input = (
                    ui.input(placeholder="Replace with")
                    .props("dense outlined clearable")
                    .classes("w-full")
                )
                with ui.row().classes("w-full items-center").style("gap: 0.5rem; margin-top: 0.25rem;"):
                    fr_match_case = ui.checkbox("Match case", value=False).classes("text-xs")
                    fr_search_btn = ui.button("Search", icon="search").props(
                        "flat dense color=primary"
                    ).classes("text-xs")
                    fr_replace_btn = ui.button(
                        "Replace All", icon="find_replace"
                    ).props("flat dense color=warning").classes("text-xs")
                fr_results = ui.column().classes("w-full").style("gap: 0.25rem; margin-top: 0.5rem;")

            # ---- Colour legend
            with ui.row().classes("w-full items-center").style("gap: 1rem; padding: 0.25rem 0;"):
                with ui.row().style("gap: 0.25rem;").classes("items-center"):
                    ui.label("").style("width: 1.5rem; height: 0; border-bottom: 2px solid #4caf50;")
                    ui.label("Glossary").classes("text-[10px] opacity-70")
                with ui.row().style("gap: 0.25rem;").classes("items-center"):
                    ui.label("").style("width: 1.5rem; height: 0; border-bottom: 2px solid #2196f3;")
                    ui.label("Concepts").classes("text-[10px] opacity-70")
                with ui.row().style("gap: 0.25rem;").classes("items-center"):
                    ui.label("").style("width: 1.5rem; height: 0; border-bottom: 2px solid #ff9800;")
                    ui.label("Agents / Institutions").classes("text-[10px] opacity-70")

            # ---- Help (expandable, at bottom of drawer)
            with ui.expansion("How to use this review pane", icon="help_outline").classes("w-full").props("dense"):
                with ui.column().classes("w-full").style("gap: 0.75rem; padding: 0.5rem 0;"):
                    ui.label("Overview").classes("text-xs font-bold")
                    ui.label(
                        "This pane shows the translator's draft translation for each segment. "
                        "Your job is to review it and suggest improvements."
                    ).classes("text-xs opacity-70").style("line-height: 1.5;")
                    ui.label("Suggesting changes").classes("text-xs font-bold mt-2")
                    ui.label(
                        "• Type your suggested translation in the 'SUGGESTED EDIT' field under each segment.\n"
                        "• Click 'Copy translation' to start from the current draft, then modify.\n"
                        "• Your edits are saved automatically as you type."
                    ).classes("text-xs opacity-70").style("line-height: 1.5; white-space: pre-wrap;")
                    ui.label("Comments").classes("text-xs font-bold mt-2")
                    ui.label(
                        "• Leave a comment on any segment to explain your suggestion or flag an issue.\n"
                        "• Comments are visible to the translator in the merge view."
                    ).classes("text-xs opacity-70").style("line-height: 1.5; white-space: pre-wrap;")
                    ui.label("Source highlights").classes("text-xs font-bold mt-2")
                    ui.label(
                        "When the underline toggle (top-right) is on, the source text shows coloured underlines:\n"
                        "• Green = glossary term  • Blue = concept  • Orange = agent / institution (person or org name)"
                    ).classes("text-xs opacity-70").style("line-height: 1.5; white-space: pre-wrap;")
                    ui.label("Glossary, KG hits, and Find & Replace").classes("text-xs font-bold mt-2")
                    ui.label(
                        "• GLOSSARY shows terms from the current segment — click to insert.\n"
                        "• KNOWLEDGE GRAPH shows concept translations, agent names, institutions,\n"
                        "  and works authored by people mentioned in the segment — click to insert.\n"
                        "• FIND & REPLACE lets you bulk-replace text across all suggested edits."
                    ).classes("text-xs opacity-70").style("line-height: 1.5; white-space: pre-wrap;")
                    ui.label("Exporting your work").classes("text-xs font-bold mt-2")
                    ui.label(
                        "• Use 'Export finished work as bilingual table' to download a DOCX "
                        "with the source, current translation, and your suggestions.\n"
                        "• You MUST download BEFORE clicking 'Review completed' — "
                        "the download button disappears after completion."
                    ).classes("text-xs opacity-70").style("line-height: 1.5; white-space: pre-wrap;")
                    ui.label("Finishing the review").classes("text-xs font-bold mt-2")
                    ui.label(
                        "When you click 'Review completed':\n"
                        "• Your suggestions and comments are finalised and saved.\n"
                        "• The translator is notified that the review is ready.\n"
                        "• This page switches to a read-only view — you can no longer edit or download.\n"
                        "• The translator opens the merge view to accept or reject each suggestion.\n"
                        "• The review link remains valid until the funnel expires or is stopped."
                    ).classes("text-xs opacity-70").style("line-height: 1.5; white-space: pre-wrap;")

    # ── Main content: segments + download/complete (single page scroll) ──
    with ui.column().classes("w-full items-center gap-0"):
        with ui.column().classes("w-full max-w-4xl px-4 pt-2 pb-2 gap-0"):
            ui.label("Review segments — suggest changes in the edit field, leave comments if needed. Use 'Copy' to start from the current translation.").classes(
                "text-[10px] opacity-50 px-2 pb-2"
            )
            _build_review_segment_list(clone, state, deps, page_client, _set_save_status, hl_state)

        # Download & complete — right after the segments, same scroll
        _completed = clone.get("reviewer_completed", False)
        with ui.column().classes("w-full max-w-4xl px-4 pb-6 gap-2"):
            if _completed:
                with ui.row().classes("w-full items-center justify-center gap-2 py-4"):
                    ui.icon("check_circle", size="24px").props("color=positive")
                    ui.label("Review completed — the translator has been notified.").classes(
                        "text-sm font-bold text-positive"
                    )
            else:
                ui.label(
                    "⚠ Download your exports below BEFORE clicking \u201cReview completed\u201d — "
                    "the download buttons disappear once the review is marked complete."
                ).classes(
                    "text-[11px] font-bold text-amber-600 dark:text-amber-400 "
                    "px-4 py-2 bg-amber-50 dark:bg-amber-900/20 rounded-lg text-center"
                )
                with ui.row().classes("w-full items-center justify-center gap-3 py-2"):
                    ui.button(
                        "Export finished work as bilingual table",
                        icon="grid_on",
                        on_click=lambda: (rm.save_review(clone), _export_review_table(clone, glossary=res.get("glossary"))),
                    ).props("unelevated rounded color=teal size=lg").classes(
                        "px-8 py-3 font-black tracking-[.2em] text-[12px]"
                    ).tooltip("Download your review as a bilingual table (DOCX)")

                def _on_complete(_=None, c=clone):
                    c["reviewer_completed"] = True
                    c["reviewer_completed_at"] = datetime.now().isoformat(timespec="seconds")
                    rm.save_review(c)
                    ui.notify("Review completed — translator notified.", type="positive")
                    ui.navigate.to(f"/review/ext/{c['review_id']}")

                with ui.row().classes("w-full items-center justify-center gap-3 py-2"):
                    ui.button(
                        "Review completed",
                        icon="task_alt",
                        on_click=_on_complete,
                    ).props("unelevated rounded color=positive size=lg").classes(
                        "px-8 py-3 font-black tracking-[.2em] text-[12px]"
                    ).tooltip("Click when you are done reviewing all segments and have downloaded your exports")

    # ── Intel panel logic (defined after containers exist) ─────
    # Insert helper
    def _insert(text: str) -> None:
        if not text:
            return
        try:
            (page_client or ui).run_javascript(
                f"window.__sl_predictor && window.__sl_predictor.insertAtCursor({json.dumps(text)});"
            )
        except Exception as ex:
            print(f"[review insert] {ex}")

    # Glossary refresh
    async def _refresh_gl():
        if not state.segments or glossary is None:
            return
        idx = state.active_index
        seg = state.segments[idx]
        src, tgt = parse_lang_pair(state.lang_pair)
        try:
            hits = await run.io_bound(
                glossary.lookup_all_terms, seg["source"], src, tgt,
            ) or []
        except Exception as e:
            print(f"[review glossary] {e}")
            return
        if state.active_index != idx or gl_container.is_deleted:
            return
        gl_container.clear()
        with gl_container:
            if not hits:
                ui.label("No glossary terms in this segment.").classes(
                    "text-xs italic opacity-60"
                )
                return
            by_src: dict[str, list[dict]] = {}
            order: list[str] = []
            for g in hits:
                s = g.get("source_term", "")
                if s not in by_src:
                    by_src[s] = []
                    order.append(s)
                by_src[s].append(g)
            for s_term in order:
                variants = by_src[s_term]
                with ui.row().classes("w-full items-center flex-wrap").style("gap: 0.375rem;"):
                    ui.label(_truncate(s_term, 30)).classes("text-[11px] opacity-50 shrink-0")
                    ui.label("→").classes("text-[10px] opacity-30 shrink-0")
                    for v in variants:
                        t_term = v.get("target_term", "")
                        if not t_term:
                            continue
                        note = v.get("note") or ""
                        chip = ui.button(
                            _truncate(t_term, 30),
                            on_click=lambda _e, t=t_term: _insert(t),
                        ).props("unelevated rounded dense color=positive").classes(
                            "text-[11px] font-bold px-3 h-8 normal-case"
                        )
                        chip.tooltip(note or "Click to insert")

    # KG refresh
    async def _refresh_kg():
        if not state.segments or kg is None:
            return
        idx = state.active_index
        seg = state.segments[idx]
        src, tgt = parse_lang_pair(state.lang_pair)
        try:
            hits = await run.io_bound(
                _kg_query, seg["source"], src, tgt, kg,
            ) or []
        except Exception as e:
            print(f"[review KG] {e}")
            return
        if state.active_index != idx or kg_container.is_deleted:
            return
        kg_container.clear()
        with kg_container:
            by_concept: dict[str, list[dict]] = {}
            order: list[str] = []
            concept_by_id: dict[str, dict] = {}
            orphans: list[dict] = []
            for h in hits:
                c = h.get("concept")
                if c and c.get("id"):
                    cid = c["id"]
                    if cid not in by_concept:
                        by_concept[cid] = []
                        order.append(cid)
                        concept_by_id[cid] = c
                    by_concept[cid].append(h)
                else:
                    orphans.append(h)
            groups: list[tuple[dict | None, list[dict]]] = [
                (concept_by_id[cid], by_concept[cid]) for cid in order
            ]
            if orphans:
                groups.append((None, orphans))
            for concept, group_hits in groups:
                with ui.card().props("flat bordered").classes("w-full p-3 rounded-2xl"):
                    with ui.row().classes("w-full items-center flex-wrap").style("gap: 0.5rem; margin-bottom: 0.25rem;"):
                        ui.icon("hub", size="13px").props("color=primary")
                        if concept is None:
                            ui.label("TERMS").classes("text-[10px] font-black tracking-[.3em] opacity-90")
                        else:
                            label = str(concept.get("label") or "").upper()
                            label_tr = concept.get("label_translation") or ""
                            if label_tr:
                                ui.label(f"{label} · {label_tr}").classes("text-[10px] font-black tracking-[.2em] opacity-90")
                            else:
                                ui.label(label).classes("text-[10px] font-black tracking-[.3em] opacity-90")
                            if concept.get("domain"):
                                ui.badge(concept["domain"], color="grey-5").classes("text-[9px] px-1")
                    with ui.column().classes("w-full").style("gap: 0.25rem;"):
                        for h in group_hits:
                            _render_hit_fn(h, _insert)
            # Standalone concepts
            seen_cids = set(concept_by_id.keys())
            extra_concepts: list[dict] = []
            try:
                if hasattr(kg, "find_concepts_in_text"):
                    for c in kg.find_concepts_in_text(seg["source"]):
                        if c["id"] not in seen_cids:
                            seen_cids.add(c["id"])
                            extra_concepts.append(c)
            except Exception:
                pass
            if extra_concepts:
                with ui.card().props("flat bordered").classes("w-full p-3 rounded-2xl"):
                    with ui.row().classes("w-full items-center flex-wrap").style("gap: 0.5rem; margin-bottom: 0.25rem;"):
                        ui.icon("lightbulb", size="13px").props("color=primary")
                        ui.label("CONCEPTS").classes("text-[10px] font-black tracking-[.3em] opacity-90")
                    with ui.column().classes("w-full").style("gap: 0.25rem;"):
                        for c in extra_concepts:
                            label = c.get("label") or ""
                            lt = (c.get("label_translation") or "").strip()
                            with ui.row().classes("w-full items-center flex-wrap").style("gap: 0.375rem;"):
                                with ui.row().classes("items-center no-wrap cursor-pointer hover:bg-primary/5 rounded").style("gap: 0.5rem;").on("click", lambda _e, t=(lt or label): _insert(t)):
                                    ui.label(label).classes("text-sm opacity-70")
                                    ui.label("→").classes("text-xs opacity-30")
                                    if lt:
                                        ui.label(lt).classes("font-bold text-sm").style("color: var(--q-positive)")
                                    else:
                                        ui.label("(no translation)").classes("text-xs italic opacity-40")
                                if c.get("domain"):
                                    ui.badge(c["domain"], color="grey-5").classes("text-[8px] px-1")
            # Agents
            extra_agents: list[dict] = []
            try:
                if hasattr(kg, "find_agents_in_text"):
                    for a in kg.find_agents_in_text(seg["source"]):
                        extra_agents.append(a)
            except Exception:
                pass
            if extra_agents:
                with ui.card().props("flat bordered").classes("w-full p-3 rounded-2xl"):
                    with ui.row().classes("w-full items-center flex-wrap").style("gap: 0.5rem; margin-bottom: 0.25rem;"):
                        ui.icon("person", size="13px").props("color=primary")
                        ui.label("AGENTS").classes("text-[10px] font-black tracking-[.3em] opacity-90")
                    with ui.column().classes("w-full").style("gap: 0.25rem;"):
                        for a in extra_agents:
                            name = a.get("name") or ""
                            role = a.get("role") or "agent"
                            with ui.row().classes("w-full items-center flex-wrap").style("gap: 0.375rem;"):
                                with ui.row().classes("items-center no-wrap cursor-pointer hover:bg-primary/5 rounded").style("gap: 0.5rem;").on("click", lambda _e, t=name: _insert(t)):
                                    ui.label(name).classes("font-bold text-sm").style("color: var(--q-positive)")
                                ui.badge(role, color="purple-4").props("outline").classes("text-[8px] px-1 normal-case")
                                for alt in (a.get("alt_spellings") or [])[:2]:
                                    if alt and alt != name:
                                        ui.button(alt, on_click=lambda _e, t=alt: _insert(t)).props("flat dense rounded color=positive").classes("text-[10px] normal-case h-5 px-1.5").tooltip("alternative spelling — click to insert")
            # Institutions
            extra_institutions: list[dict] = []
            try:
                if hasattr(kg, "find_institutions_in_text"):
                    for inst in kg.find_institutions_in_text(seg["source"]):
                        extra_institutions.append(inst)
            except Exception:
                pass
            if extra_institutions:
                with ui.card().props("flat bordered").classes("w-full p-3 rounded-2xl"):
                    with ui.row().classes("w-full items-center flex-wrap").style("gap: 0.5rem; margin-bottom: 0.25rem;"):
                        ui.icon("apartment", size="13px").props("color=primary")
                        ui.label("INSTITUTIONS").classes("text-[10px] font-black tracking-[.3em] opacity-90")
                    with ui.column().classes("w-full").style("gap: 0.25rem;"):
                        for inst in extra_institutions:
                            name = inst.get("name") or ""
                            name_tr = (inst.get("name_translation") or "").strip()
                            kind = inst.get("kind") or "other"
                            with ui.row().classes("w-full items-center flex-wrap").style("gap: 0.375rem;"):
                                with ui.row().classes("items-center no-wrap cursor-pointer hover:bg-primary/5 rounded").style("gap: 0.5rem;").on("click", lambda _e, t=name: _insert(t)):
                                    ui.label(name).classes("font-bold text-sm").style("color: var(--q-positive)")
                                    if name_tr and name_tr.lower() != name.lower():
                                        ui.label("→").classes("text-xs opacity-30")
                                        with ui.row().classes("items-center no-wrap cursor-pointer").on("click", lambda _e, t=name_tr: _insert(t)):
                                            ui.label(name_tr).classes("font-bold text-sm").style("color: var(--q-positive)")
                                ui.badge(kind, color="orange-4").props("outline").classes("text-[8px] px-1 normal-case")
            # Works by authors mentioned in this segment
            if extra_agents and hasattr(kg, "find_agent_works"):
                agent_ids = [a["id"] for a in extra_agents if a.get("id")]
                agent_works: list[dict] = []
                try:
                    agent_works = kg.find_agent_works(agent_ids)
                except Exception:
                    pass
                if agent_works:
                    with ui.card().props("flat bordered").classes("w-full p-3 rounded-2xl"):
                        with ui.row().classes("w-full items-center flex-wrap").style("gap: 0.5rem; margin-bottom: 0.25rem;"):
                            ui.icon("menu_book", size="13px").props("color=primary")
                            ui.label("WORKS BY THESE AUTHORS").classes("text-[10px] font-black tracking-[.3em] opacity-90")
                        with ui.column().classes("w-full").style("gap: 0.25rem;"):
                            for w in agent_works:
                                title = w.get("title") or ""
                                title_tr = (w.get("title_translation") or "").strip()
                                author = w.get("author") or ""
                                year = w.get("year")
                                container = w.get("container") or ""
                                container_tr = (w.get("container_title_translation") or "").strip()
                                with ui.row().classes("w-full items-center flex-wrap").style("gap: 0.375rem;"):
                                    with ui.row().classes("items-center no-wrap cursor-pointer hover:bg-primary/5 rounded").style("gap: 0.5rem;").on("click", lambda _e, t=title: _insert(t)):
                                        ui.label(title).classes("text-sm font-semibold").style("color: var(--q-positive)")
                                        if title_tr and title_tr.lower() != title.lower():
                                            ui.label("→").classes("text-xs opacity-30")
                                            with ui.row().classes("items-center no-wrap cursor-pointer").on("click", lambda _e, t=title_tr: _insert(t)):
                                                ui.label(title_tr).classes("text-sm font-semibold").style("color: var(--q-positive)")
                                    ui.label(f"by {author}").classes("text-[10px] opacity-50")
                                    if year:
                                        ui.badge(str(year), color="grey-5").classes("text-[8px] px-1")
                                if container:
                                    ct_display = container
                                    if container_tr and container_tr.lower() != container.lower():
                                        ct_display = f"{container} → {container_tr}"
                                    ui.label(f"in: {ct_display}").classes("text-[10px] opacity-40 italic").style("margin-left: 0.5rem;")
            if not hits and not extra_concepts and not extra_agents and not extra_institutions:
                ui.label("No KG matches for this segment.").classes("text-xs italic opacity-90")

    # Find & Replace logic
    def _fr_matches(text: str, q: str) -> bool:
        if not q:
            return False
        if fr_match_case.value:
            return q in (text or "")
        return q.lower() in (text or "").lower()

    def _fr_count(text: str, q: str) -> int:
        if not q:
            return 0
        flags = 0 if fr_match_case.value else re.IGNORECASE
        return len(re.findall(re.escape(q), text or "", flags))

    def _fr_replace(text: str, q: str, repl: str) -> str:
        if not q:
            return text
        flags = 0 if fr_match_case.value else re.IGNORECASE
        return re.sub(re.escape(q), lambda m: repl, text or "", flags=flags)

    def _fr_run_search() -> None:
        q = (fr_find_input.value or "").strip()
        fr_results.clear()
        if not q:
            return
        hits: list[tuple[int, dict, int]] = []
        for i, s in enumerate(clone["segments"]):
            t = s.get("reviewer_target", "")
            if _fr_matches(t, q):
                hits.append((i, s, _fr_count(t, q)))
        with fr_results:
            if not hits:
                ui.label("No suggested edits match.").classes("text-xs italic opacity-60")
                return
            total_occ = sum(n for _, _, n in hits)
            ui.label(
                f"{total_occ} match{'es' if total_occ != 1 else ''} "
                f"in {len(hits)} segment{'s' if len(hits) != 1 else ''}"
            ).classes("text-[10px] font-bold opacity-70 mb-1")
            for idx, s, n_occ in hits:
                with ui.card().props("flat bordered").classes(
                    "w-full rounded-lg p-2 cursor-pointer hover:bg-primary/5"
                ).on("click", lambda _e, i=idx: state.set_active(i)):
                    with ui.row().classes("w-full items-center gap-2 mb-0.5"):
                        _oid = s.get("original_id")
                        orig_id: int = _oid if _oid is not None else s.get("id", idx)
                        ui.label(f"#{orig_id + 1}").classes("text-[10px] font-black tabular-nums opacity-50")
                        ui.label(f"{n_occ}×").classes("text-[9px] opacity-50")
                    ui.html(highlight_query(s.get("reviewer_target", ""), q)).classes("text-xs leading-snug").style(
                        "white-space:normal;word-break:break-word"
                    )

    def _fr_run_replace() -> None:
        q = (fr_find_input.value or "").strip()
        repl = fr_replace_input.value or ""
        if not q:
            ui.notify("Enter a search term first.", type="warning")
            return
        matched: list[tuple[int, dict, int]] = []
        for i, s in enumerate(clone["segments"]):
            t = s.get("reviewer_target", "")
            if _fr_matches(t, q):
                matched.append((i, s, _fr_count(t, q)))
        if not matched:
            ui.notify("No matches to replace.", type="info")
            return
        total_occ = sum(n for _, _, n in matched)
        with ui.dialog() as dialog, ui.card().classes("min-w-[420px] p-4 gap-3"):
            ui.label("Confirm Replace All").classes("text-base font-bold")
            ui.label(
                f"Replace {total_occ} occurrence"
                f"{'s' if total_occ != 1 else ''} of \u201c{q}\u201d with \u201c{repl}\u201d "
                f"in {len(matched)} suggested edit{'s' if len(matched) != 1 else ''}?"
            ).classes("text-sm opacity-80").style("white-space:normal;word-break:break-word")
            ui.label("Preview:").classes("text-[10px] font-bold opacity-60 mt-1")
            with ui.column().classes("w-full gap-1"):
                for idx, s, _n in matched[:3]:
                    old_t = s.get("reviewer_target", "")
                    new_t = _fr_replace(old_t, q, repl)
                    with ui.row().classes("w-full gap-1 items-start"):
                        _oid = s.get("original_id")
                        orig_id: int = _oid if _oid is not None else s.get("id", idx)
                        ui.label(f"#{orig_id + 1}").classes("text-[9px] opacity-50 shrink-0 w-8")
                        with ui.column().classes("flex-1 min-w-0 gap-0"):
                            ui.html(highlight_query(old_t, q)).classes("text-[10px] opacity-60 line-through").style(
                                "white-space:normal;word-break:break-word"
                            )
                            ui.label(new_t).classes("text-[10px] font-semibold").style(
                                "white-space:normal;word-break:break-word"
                            )
                if len(matched) > 3:
                    ui.label(f"… and {len(matched) - 3} more").classes("text-[9px] italic opacity-50")
            with ui.row().classes("w-full justify-end gap-2 mt-2"):
                ui.button("Cancel", on_click=dialog.close).props("flat dense color=grey-6")
                def _confirm() -> None:
                    dialog.close()
                    for i, s, _n in matched:
                        old_t = s.get("reviewer_target", "")
                        s["reviewer_target"] = _fr_replace(old_t, q, repl)
                        if s["reviewer_target"].strip():
                            s["reviewer_status"] = "suggested"
                    rm.save_review(clone)
                    ui.notify(
                        f"Replaced {total_occ} occurrence{'s' if total_occ != 1 else ''} "
                        f"in {len(matched)} edit{'s' if len(matched) != 1 else ''}.",
                        type="positive",
                    )
                    if _set_save_status:
                        _set_save_status("saved")
                    _fr_run_search()
                ui.button("Replace", on_click=_confirm).props("unelevated dense color=warning")
            dialog.open()

    fr_search_btn.on("click", lambda _e: _fr_run_search())
    fr_find_input.on("keydown.enter", lambda _e: _fr_run_search())
    fr_replace_btn.on("click", lambda _e: _fr_run_replace())

    def _refresh_all():
        sid = id(state)
        background_tasks.create_lazy(_refresh_gl(), name=f"review_gl_refresh_{sid}")
        background_tasks.create_lazy(_refresh_kg(), name=f"review_kg_refresh_{sid}")
    state.subscribe("active_index", _refresh_all)
    _refresh_all()


def _save_reviewer_name(clone: dict, input_el, set_save_status=None) -> None:
    clone["reviewer_name"] = input_el.value or ""
    if set_save_status:
        set_save_status("saving")
    rm.save_review(clone)
    if set_save_status:
        set_save_status("saved")
    ui.notify("Name saved", type="positive", timeout=1000)


def _on_comments_change(seg, clone, set_save_status):
    """Persist the review after the comments panel mutates a segment.

    The shared panel re-renders itself on add/delete; this callback
    re-derives reviewer_status (a comment-only change can flip the
    status between 'commented' and 'pending') and saves the clone.
    """
    has_target = bool(seg.get("reviewer_target", "").strip())
    has_comment = any(
        c.get("author") == cm.AUTHOR_REVIEWER
        and c.get("round") == seg.get("_clone_round", 1)
        for c in cm.ensure_comments(seg)
    )
    if has_target:
        seg["reviewer_status"] = "suggested"
    elif has_comment:
        seg["reviewer_status"] = "commented"
    else:
        seg["reviewer_status"] = "pending"
    if set_save_status:
        set_save_status("saving")
    rm.save_review(clone)
    if set_save_status:
        set_save_status("saved")


def _build_review_segment_list(
    clone: dict, state, deps: dict, page_client, set_save_status=None,
    hl_state: dict | None = None,
) -> None:
    """Build the list of fully-expanded review segment cards.

    Segments flow in the page's natural scroll — no nested scroll_area
    (the double-scroll was confusing and hid intel panels out of view).
    When the reviewer focuses a suggestion textarea, state.set_active(idx)
    fires so the glossary/KG panels in the right drawer populate for
    that segment, and predictions.push_bundle seeds the ghost-text
    predictor for that textarea.

    If *hl_state* is provided with ``enabled: True``, source texts are
    rendered with coloured underlines (glossary/concept/agent).
    """
    source_labels: list[tuple[Any, str]] = []
    with ui.column().classes("w-full").style("gap: 0.25rem;"):
        for i, seg in enumerate(clone["segments"]):
            src_lbl = _build_segment_card(
                seg, i, clone, state, deps, page_client, set_save_status,
            )
            if src_lbl is not None:
                source_labels.append((src_lbl, seg.get("source", "")))

    # Store labels for toggle access and apply highlights if enabled.
    if hl_state is not None:
        hl_state["labels"] = source_labels
    if hl_state and hl_state.get("enabled"):
        _apply_reviewer_highlights(source_labels, deps, state, page_client)

def _apply_reviewer_highlights(
    source_labels: list[tuple[Any, str]], deps: dict, state, page_client,
) -> None:
    """Compute glossary/concept/agent highlights for each source text
    and update the html elements. Runs off the UI thread."""
    glossary = deps["glossary"]
    kg = deps["kg"]
    parse_lang_pair = deps["parse_lang_pair"]
    src, tgt = parse_lang_pair(state.lang_pair)

    async def _run():
        loop = asyncio.get_running_loop()

        def _compute_all() -> list[tuple[Any, str]]:
            """Compute highlighted HTML for all segments."""
            results: list[tuple[Any, str]] = []
            for lbl, src_text in source_labels:
                if lbl.is_deleted:
                    continue
                g_terms: list[str] = []
                c_terms: list[str] = []
                a_terms: list[str] = []
                inst_terms: list[str] = []
                try:
                    if glossary:
                        for h in glossary.lookup_all_terms(src_text, src, tgt) or []:
                            s = h.get("source_term") or ""
                            if s:
                                g_terms.append(s)
                except Exception:
                    pass
                try:
                    if kg and hasattr(kg, "find_concepts_in_text"):
                        for c in kg.find_concepts_in_text(src_text):
                            label = c.get("label") or ""
                            if label:
                                c_terms.append(label)
                except Exception:
                    pass
                try:
                    if kg and hasattr(kg, "find_agents_in_text"):
                        for a in kg.find_agents_in_text(src_text):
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
                        for inst in kg.find_institutions_in_text(src_text):
                            name = inst.get("name") or ""
                            if name:
                                inst_terms.append(name)
                except Exception:
                    pass
                html_content = _highlight_source(src_text, g_terms, c_terms, a_terms, inst_terms)
                results.append((lbl, html_content))
            return results

        try:
            computed = await loop.run_in_executor(None, _compute_all)
        except Exception as e:
            print(f"[reviewer highlights] {e}")
            return
        with page_client:
            for lbl, html_content in computed:
                if not lbl.is_deleted:
                    lbl.set_content(html_content)

    background_tasks.create(_run(), name="reviewer_hl")
def _build_segment_card(
    seg: dict, idx: int, clone: dict, state, deps: dict, page_client,
    set_save_status=None,
) -> Any:
    """Build one fully-expanded review segment card.

    Returns the source html element so callers can apply highlights.

    No collapse/expand toggle — every segment is shown in full:
    source, current translation, suggested edit textarea (with Copy
    button), and comment — so the reviewer sees a continued readable
    bilingual flow.
    """
    from ui import predictions

    tm = deps["tm"]
    glossary = deps["glossary"]
    kg = deps["kg"]
    parse_lang_pair = deps["parse_lang_pair"]

    _oid = seg.get("original_id")
    orig_id: int = _oid if _oid is not None else seg.get("id", idx)
    source = seg.get("source", "")
    target = seg.get("target", "")
    reviewer_target = seg.get("reviewer_target", "")
    reviewer_status = seg.get("reviewer_status", "pending")

    # Status badge
    status_map = {
        "pending": ("grey-6", "○"),
        "suggested": ("warning", "✎"),
        "commented": ("info", "💬"),
        "approved": ("positive", "✓"),
    }
    badge_color, badge_icon = status_map.get(reviewer_status, ("grey-6", "○"))

    with ui.card().props("flat bordered").classes(
        "w-full p-0 rounded-xl overflow-hidden shrink-0"
    ):
        # Header row — segment number + status badge
        with ui.row().classes(
            "w-full px-3 py-1.5 items-center gap-2 border-b border-gray-200 dark:border-gray-700"
        ):
            ui.icon(badge_icon, size="14px").props(f"color={badge_color}")
            ui.label(f"#{orig_id + 1}").classes(
                "text-[10px] font-black tabular-nums opacity-50 shrink-0"
            )

        # Source (read-only, full text)
        with ui.column().classes("w-full px-3 pt-2 pb-1 gap-1"):
            ui.label("SOURCE").classes(
                "text-[9px] font-black tracking-[0.2em] uppercase opacity-50"
            )
            source_label = ui.html(html_lib.escape(source).replace("\n", "<br/>")).classes(
                "leading-relaxed text-sm w-full"
            ).style(
                'font-family: "Inter", -apple-system, BlinkMacSystemFont, sans-serif; '
                "font-size: 16px; line-height: 1.625;"
            )

        # Current translation (read-only, full text)
        with ui.column().classes("w-full px-3 pt-1 pb-1 gap-1"):
            ui.label("CURRENT TRANSLATION").classes(
                "text-[9px] font-black tracking-[0.2em] uppercase opacity-50"
            )
            ui.label(target).classes(
                "leading-relaxed text-sm w-full"
            ).style(
                'font-family: "Inter", -apple-system, BlinkMacSystemFont, sans-serif; '
                "font-size: 16px; line-height: 1.625;"
            )

        # Suggested edit (editable textarea, always visible) + Copy button
        with ui.column().classes("w-full px-3 pt-1 pb-1 gap-1"):
            with ui.row().classes("w-full items-center justify-between"):
                ui.label("SUGGESTED EDIT").classes(
                    "text-[9px] font-black tracking-[0.2em] uppercase opacity-50"
                )
                copy_btn = ui.button(
                    "Copy translation",
                    icon="content_copy",
                ).props("flat dense size=sm color=grey-6").classes("text-[10px]")

            suggestion_input = ui.textarea(
                value=reviewer_target,
                placeholder="Type your suggested translation here…",
            ).props("outlined dense autogrow").classes("w-full text-sm")
        # Comments — history (read-only) + reviewer's current-round input
        with ui.column().classes("w-full px-3 pt-1 pb-2 gap-1"):
            ui.label("COMMENTS").classes(
                "text-[9px] font-black tracking-[0.2em] uppercase opacity-50"
            )
            comments_handle = build_comments_panel(
                on_change=lambda: _on_comments_change(seg, clone, set_save_status)
            )
            comments_handle["rebuild"](
                seg, cm.AUTHOR_REVIEWER,
                round=seg.get("_clone_round", 1),
                review_id=clone.get("review_id", ""),
            )

    # ------------------------------------------------------------------
    # Focus tracking — when the reviewer clicks into a suggestion
    # textarea, fire state.set_active(idx) so the glossary panel
    # populates for this segment. Also push a prediction bundle so the
    # ghost-text predictor tracks this textarea (making click-to-insert
    # from glossary work).
    # ------------------------------------------------------------------
    def _on_focus(_=None, i=idx, s=seg, si=suggestion_input):
        # CRITICAL: Do NOT set state.current["target"] to the suggestion
        # textarea value. WorkspaceState.set_active writes current["target"]
        # back to the old active segment's "target" field — if we set it
        # to the suggestion value (or empty), set_active would clobber
        # the old segment's original translation. Only call set_active
        # so the glossary refreshes for this segment's source text.
        state.set_active(i)
        # Seed the predictor so insertAtCursor targets this textarea.
        src, tgt = parse_lang_pair(state.lang_pair)
        background_tasks.create_lazy(
            predictions.push_bundle(
                si.id, s.get("source", ""), src, tgt,
                tm, glossary, kg, client=page_client,
            ),
            name=f"review_push_bundle_{id(state)}",
        )
    suggestion_input.on("focus", _on_focus)

    # Wire the Copy button — copies current translation into suggestion.
    def _do_copy(_=None, t=target, si=suggestion_input):
        si.set_value(t)
        seg["reviewer_target"] = t
        if t.strip():
            seg["reviewer_status"] = "suggested"
        rm.save_review(clone)

    copy_btn.on_click(_do_copy)

    # Autosave on edit — updates the save indicator (same pattern as
    # workspace.py's WorkspaceState save_status subscriber).
    def _on_suggest_change(e):
        seg["reviewer_target"] = e.value or ""
        has_target = bool(seg["reviewer_target"].strip())
        has_comment = any(
            c.get("author") == cm.AUTHOR_REVIEWER
            and c.get("round") == seg.get("_clone_round", 1)
            for c in cm.ensure_comments(seg)
        )
        if has_target:
            seg["reviewer_status"] = "suggested"
        elif has_comment:
            seg["reviewer_status"] = "commented"
        else:
            seg["reviewer_status"] = "pending"
        if set_save_status:
            set_save_status("saving")
        rm.save_review(clone)
        if set_save_status:
            set_save_status("saved")

    suggestion_input.on_value_change(_on_suggest_change)

    return source_label

# ======================================================================
# Page 3 — Merge view (side-by-side accept/reject)
# ======================================================================
@ui.page("/review/merge/{review_id}")
def page_review_merge(review_id: str):
    """Side-by-side merge view for the translator."""
    chrome = _install_chrome()
    if chrome is None:
        return
    dm, page_client, res = chrome

    clone = rm.load_review(review_id)
    if clone is None:
        with ui.column().classes("w-full h-screen items-center justify-center"):
            ui.label("Review not found.").classes("text-red-500 text-lg")
            ui.button("← Back", on_click=lambda: ui.navigate.to("/")).classes("mt-4")
        return

    original = res["load_project"](clone["original_project_id"])
    if original is None:
        with ui.column().classes("w-full h-screen items-center justify-center"):
            ui.label("Original project not found.").classes("text-red-500 text-lg")
            ui.button("← Back", on_click=lambda: ui.navigate.to("/")).classes("mt-4")
        return

    original["project_id"] = clone["original_project_id"]
    _logo_banner()


    # ------------------------------------------------------------------
    # Top bar
    # ------------------------------------------------------------------
    with ui.card().classes(
        "w-full flex-row items-center justify-between rounded-none px-5 py-3 shrink-0"
    ).props("flat bordered"):
        with ui.row().classes("items-center gap-3"):
            ui.button(
                icon="arrow_back",
                on_click=lambda: ui.navigate.to(f"/review/{clone['original_project_id']}"),
            ).props("flat round dense").tooltip("Back to reviews")
            with ui.column().classes("gap-0"):
                ui.label(f"Merge: {review_id}").classes("text-sm font-bold leading-none")
                ui.label(clone.get("original_filename", "")).classes("text-[10px] opacity-60")
            from ui import settings as ui_settings
            ui_settings.dark_toggle_button(dm)

        with ui.row().classes("gap-2 items-center"):
            accepted_count = {"v": 0}

            def _get_accepted() -> set[int]:
                return {
                    seg.get("original_id")
                    for seg in clone["segments"]
                    if seg.get("_merge_accepted")
                }

            def _update_count():
                accepted_count["v"] = len(_get_accepted())
                count_label.set_text(
                    f"{accepted_count['v']} accepted · "
                    f"{len(clone['segments']) - accepted_count['v']} rejected"
                )

            count_label = ui.label("0 accepted · 0 rejected").classes(
                "text-xs font-bold opacity-70"
            )

            async def _merge_and_close():
                from ui.components import confirm_dialog

                accepted = _get_accepted()
                if not accepted:
                    ui.notify("No segments accepted to merge", type="warning")
                    return
                if not await confirm_dialog(
                    f"Merge {len(accepted)} accepted suggestions into the original project "
                    "and close this review? The funnel will be torn down.",
                    confirm_label="Merge & Close",
                ):
                    return
                async with busy_overlay("Merging…"):
                    rm.merge_review_into_original(original, clone, accepted)
                    res["save_project"](original)
                    # Upsert each accepted segment to TM — same as the
                    # editor's confirm button does via save_pair_to_tm.
                    lang_pair = original.get("lang_pair", "en->sl")
                    _save_pairs_to_tm = res["save_pair_to_tm"]
                    orig_map = {s["id"]: s for s in original["segments"]}
                    for cseg in clone["segments"]:
                        oid = cseg.get("original_id")
                        if oid not in accepted:
                            continue
                        orig_seg = orig_map.get(oid)
                        if orig_seg and orig_seg.get("target", "").strip() and orig_seg.get("source", "").strip():
                            _save_pairs_to_tm(orig_seg["source"], orig_seg["target"], lang_pair)
                    clone["status"] = rm.STATUS_MERGED
                    clone["funnel_active"] = False
                    rm.save_review(clone)
                    rm.stop_funnel()
                ui.notify("Merge complete. Review closed.", type="positive")
                ui.navigate.to(f"/review/{clone['original_project_id']}")

            async def _merge_and_reopen():
                from ui.components import confirm_dialog

                accepted = _get_accepted()
                if not await confirm_dialog(
                    f"Merge {len(accepted)} accepted suggestions, then reopen the review "
                    "for the reviewer with a fresh funnel?",
                    confirm_label="Merge & Reopen",
                    confirm_color="primary",
                ):
                    return
                async with busy_overlay("Merging & reopening…"):
                    rm.merge_review_into_original(original, clone, accepted)
                    res["save_project"](original)
                    # Sync clone targets with the merged original so the
                    # reviewer sees accepted changes as the new baseline.
                    rm.sync_clone_targets(clone, original)
                    # Upsert each accepted segment to TM — same as the
                    # editor's confirm button does via save_pair_to_tm.
                    lang_pair = original.get("lang_pair", "en->sl")
                    _save_pairs_to_tm = res["save_pair_to_tm"]
                    orig_map = {s["id"]: s for s in original["segments"]}
                    for cseg in clone["segments"]:
                        oid = cseg.get("original_id")
                        if oid not in accepted:
                            continue
                        orig_seg = orig_map.get(oid)
                        if orig_seg and orig_seg.get("target", "").strip() and orig_seg.get("source", "").strip():
                            _save_pairs_to_tm(orig_seg["source"], orig_seg["target"], lang_pair)
                    validity = clone.get("funnel_validity_days", rm.DEFAULT_VALIDITY_DAYS)
                    url = await asyncio.get_running_loop().run_in_executor(
                        None, lambda: rm.reopen_review(clone, validity)
                    )
                ui.notify(f"Reopened. Funnel: {url}", type="positive", timeout=5000)
                ui.navigate.to(f"/review/{clone['original_project_id']}")

            ui.button("Merge & Reopen", icon="replay", on_click=_merge_and_reopen).props(
                "outline color=primary"
            ).classes("text-[11px]")
            ui.button("Merge & Close", icon="check_circle", on_click=_merge_and_close).props(
                "unelevated color=positive"
            ).classes("text-[11px]")

    # ------------------------------------------------------------------
    # Segment comparison list
    # ------------------------------------------------------------------
    with ui.column().classes("w-full max-w-4xl mx-auto px-4 py-2 gap-2"):
        ui.label(
            "Review each suggestion. Click Accept or Reject for each segment, "
            "then merge at the top. You can leave comments to explain your "
            "decision (visible to the reviewer if reopened)."
        ).classes("text-[10px] opacity-50 pb-2")

        def _on_comment_change():
            rm.save_review(clone)

        scroll = ui.scroll_area().classes("w-full h-[78vh]")
        with scroll:
            with ui.column().classes("w-full gap-2"):
                for seg in clone["segments"]:
                    _build_merge_row(seg, clone, _update_count, _on_comment_change)

def _build_merge_row(seg: dict, clone: dict, update_count, on_comment_change) -> None:
    """Build one comparison row in the merge view."""
    _oid = seg.get("original_id")
    orig_id: int = _oid if _oid is not None else seg.get("id", 0)
    target = seg.get("target", "")
    reviewer_target = seg.get("reviewer_target", "")

    # Skip segments with no suggestion and no comment
    has_suggestion = bool(reviewer_target.strip())
    has_comment = bool(cm.ensure_comments(seg))

    if not has_suggestion and not has_comment:
        # Still show it, but greyed out — no changes suggested.
        with ui.card().props("flat bordered").classes(
            "w-full p-3 rounded-xl opacity-40"
        ):
            with ui.row().classes("w-full items-center gap-3"):
                ui.label(f"#{orig_id + 1}").classes(
                    "text-[10px] font-black opacity-50 w-10 shrink-0"
                )
                ui.label("No changes suggested").classes("text-xs italic opacity-50 flex-1")
        return

    # Init the per-segment accepted flag
    seg["_merge_accepted"] = False

    with ui.card().props("flat bordered").classes("w-full p-3 rounded-xl"):
        with ui.row().classes("w-full items-center gap-3 mb-2"):
            ui.label(f"#{orig_id + 1}").classes(
                "text-[10px] font-black opacity-50 w-10 shrink-0"
            )
            if has_suggestion:
                ui.badge("SUGGESTED", color="warning").classes("text-[9px]")
            if has_comment:
                ui.badge("COMMENT", color="info").classes("text-[9px]")

            # Accept/Reject toggle buttons
            def _accept(_=None, s=seg, u=update_count):
                s["_merge_accepted"] = True
                accept_btn.props("unelevated color=positive")
                reject_btn.props("flat color=grey-6")
                u()

            def _reject(_=None, s=seg, u=update_count):
                s["_merge_accepted"] = False
                accept_btn.props("flat color=grey-6")
                reject_btn.props("unelevated color=negative")
                u()

            accept_btn = ui.button("Accept", icon="check", on_click=_accept).props(
                "flat color=grey-6"
            ).classes("text-[10px] ml-auto")
            reject_btn = ui.button("Reject", icon="close", on_click=_reject).props(
                "flat color=grey-6"
            ).classes("text-[10px]")

        # Original target
        ui.label("ORIGINAL").classes("text-[9px] font-black opacity-50")
        ui.label(target).classes("text-sm leading-relaxed w-full mb-2").style(
            'font-family: "Inter", sans-serif; line-height: 1.625;'
        )

        # Suggested (with diff if available)
        if has_suggestion:
            ui.label("SUGGESTED").classes("text-[9px] font-black opacity-50")
            diff_html = _render_diff(target, reviewer_target)
            ui.html(diff_html).classes("text-sm leading-relaxed w-full mb-2").style(
                'font-family: "Inter", sans-serif; line-height: 1.625;'
            )

        # Comments — reviewer history (read-only) + translator input.
        # The translator can add comments to explain accept/reject
        # decisions; these are visible to the reviewer if the review
        # is reopened.
        with ui.column().classes("w-full mt-1 gap-1"):
            ui.label("COMMENTS").classes(
                "text-[9px] font-black tracking-[0.2em] uppercase opacity-50"
            )
            panel = build_comments_panel(editable=True, on_change=on_comment_change)
            panel["rebuild"](
                seg, cm.AUTHOR_TRANSLATOR,
                round=0,
                review_id=clone.get("review_id", ""),
            )


def _render_diff(original: str, suggested: str) -> str:
    """Render a word-level diff as styled HTML.

    Uses ``difflib.ndiff`` and wraps removed/added spans with color classes.
    This follows the same ``ui.html`` pattern as the ghost-text overlay —
    a single styled span, not a full template.
    """
    if not original or not suggested:
        return html_lib.escape(suggested)

    orig_words = original.split()
    sugg_words = suggested.split()
    matcher = difflib.SequenceMatcher(None, orig_words, sugg_words)

    parts: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            parts.append(html_lib.escape(" ".join(orig_words[i1:i2])))
        elif tag == "delete":
            text = html_lib.escape(" ".join(orig_words[i1:i2]))
            parts.append(
                f'<span style="color: #ef4444; text-decoration: line-through;">{text}</span>'
            )
        elif tag == "insert":
            text = html_lib.escape(" ".join(sugg_words[j1:j2]))
            parts.append(
                f'<span style="color: #22c55e; font-weight: 600;">{text}</span>'
            )
        elif tag == "replace":
            del_text = html_lib.escape(" ".join(orig_words[i1:i2]))
            ins_text = html_lib.escape(" ".join(sugg_words[j1:j2]))
            parts.append(
                f'<span style="color: #ef4444; text-decoration: line-through;">{del_text}</span>'
                f' <span style="color: #22c55e; font-weight: 600;">{ins_text}</span>'
            )
    return " ".join(parts)


# ======================================================================
# Page registration helper
# ======================================================================
__all__ = ["page_review", "page_review_ext", "page_review_merge"]