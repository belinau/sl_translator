"""WorkspaceState — single source of truth for the translation page.

Subscriber pattern: components register callbacks for specific fields; mutations
call notify(field) to fire them. Replaces the ad-hoc `ws` dict + scattered
refresh() calls from the legacy implementation.

state.current is a dict that is created ONCE and never replaced. It is the
binding target for the editor textarea (`bind_value(state.current, "target")`).
When active_index changes, the dict's contents are mutated in place so the
binding stays alive across segment switches — this is the persistent-DOM
mechanism that fixes the freeze.
"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any

import config
from nicegui import context, ui


def infer_pipeline(ws: dict) -> str:
    """Explicit field wins; legacy projects: footnote defs or book-scale count → academic."""
    if ws.get("pipeline") in ("academic", "simple"):
        return ws["pipeline"]
    segs = ws.get("segments", [])
    if any(re.match(r"^\[\^\w+\]:", s.get("source", "")) for s in segs) or len(segs) >= 200:
        return "academic"
    return "simple"


class WorkspaceState:
    def __init__(self, ws: dict, save_callback: Callable[[dict], None], client: Any = None) -> None:
        self.project_id: str = ws["project_id"]
        self.filename: str = ws.get("filename", "")
        self.lang_pair: str = ws.get("lang_pair", "en->sl")
        self.pipeline: str = infer_pipeline(ws)
        self._segments_meta: list = ws.get("segments_meta", [])
        self.house_style: str = ws.get("house_style") or config.DEFAULT_HOUSE_STYLE
        self.project_type: str = ws.get("project_type") or ("book_translation" if self.pipeline == "academic" else "article_translation")
        self.segments: list[dict] = ws["segments"]
        self.active_index: int = max(0, min(ws.get("active_index", 0), len(self.segments) - 1)) if self.segments else 0

        seg0 = self.segments[self.active_index] if self.segments else {"source": "", "target": ""}
        self.current: dict[str, str] = {"source": seg0["source"], "target": seg0["target"]}

        self.is_dirty: bool = False
        self.save_status: str = "saved"  # saved | saving | unsaved
        # True once a segment's text or status changed since the last save.
        # A switch that only moves the cursor saves on a much longer delay.
        self._content_changed: bool = False
        # NiceGUI Client tied to the current page render. Stored so background
        # tasks can enter the client context (`with state.client:`) before
        # touching UI APIs — without this, the WebSocket may receive payloads
        # for a non-existent slot and drop the connection.
        self.client: Any = client

        self._save_callback = save_callback
        self._subscribers: dict[str, list[Callable[[], None]]] = {}
        self._save_task: asyncio.Task | None = None

    def subscribe(self, field: str, cb: Callable[[], None]) -> None:
        self._subscribers.setdefault(field, []).append(cb)

    def notify(self, field: str) -> None:
        for cb in list(self._subscribers.get(field, [])):
            try:
                cb()
            except Exception as e:
                print(f"[State.notify {field}] {e}")

    def set_active(self, idx: int) -> None:
        if not self.segments:
            return
        if not (0 <= idx < len(self.segments)):
            return
        if idx == self.active_index:
            return
        self.segments[self.active_index]["target"] = self.current["target"]
        self.active_index = idx
        new_seg = self.segments[idx]
        self.current["source"] = new_seg["source"]
        self.current["target"] = new_seg["target"]
        self.notify("active_index")
        # Only the cursor moved: defer the save (see _save_after_delay).
        self.request_autosave()

    def set_target(self, value: str) -> None:
        if not self.segments:
            return
        if self.segments[self.active_index]["target"] != value:
            self.segments[self.active_index]["target"] = value
            # Keep the bind_value target in sync so the textarea reflects
            # external mutations (intel-panel click-to-insert, AI draft
            # completion, etc.). When the user is typing, bind_value already
            # set state.current["target"] before this method ran, so the
            # write is a harmless no-op.
            if self.current.get("target") != value:
                self.current["target"] = value
            self.is_dirty = True
            self._content_changed = True
            self.notify("target")
            self.request_autosave()

    def mark_done(self, idx: int) -> None:
        if not (0 <= idx < len(self.segments)):
            return
        if self.segments[idx]["status"] != "done":
            self.segments[idx]["status"] = "done"
            self._content_changed = True
            self.notify("segments")
            self.request_autosave()

    def progress(self) -> float:
        if not self.segments:
            return 0.0
        done = sum(1 for s in self.segments if s["status"] == "done")
        return done / len(self.segments)

    def request_autosave(self) -> None:
        if self._save_task and not self._save_task.done():
            self._save_task.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self.save_status = "unsaved"
        self.notify("save_status")
        self._save_task = loop.create_task(self._save_after_delay())

    async def _save_after_delay(self, delay: float | None = None) -> None:
        # Edited or confirmed segments save soon. A position-only change
        # rewrites the whole project file just to persist active_index, so
        # it waits longer and is pushed back by every further switch.
        if delay is None:
            delay = 2.0 if self._content_changed else 30.0
        try:
            await asyncio.sleep(delay)
            self.save_status = "saving"
            self.notify("save_status")
            payload = {
                "project_id": self.project_id,
                "filename": self.filename,
                "lang_pair": self.lang_pair,
                "pipeline": self.pipeline,
                "project_type": self.project_type,
                "active_index": self.active_index,
                "segments": [dict(s) for s in self.segments],
            }
            # Persist segments_meta + house_style unconditionally so the
            # round-trip doesn't drop them. save_project keys on `k in ws`.
            payload["segments_meta"] = self._segments_meta
            payload["house_style"] = self.house_style
            await asyncio.get_running_loop().run_in_executor(None, self._save_callback, payload)
            self.is_dirty = False
            self._content_changed = False
            self.save_status = "saved"
            self.notify("save_status")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"[State autosave] {e}")
            self.save_status = "unsaved"
            self.notify("save_status")
            if self.client:
                with self.client:
                    ui.notify(f"Save failed — your changes are not yet saved. ({e})", type="negative")

_kg_save_task: asyncio.Task | None = None


def request_kg_save(save_callable: Callable[[], Any], delay: float = 3.0) -> None:
    """Debounced kg.save() — coalesce many promotions into one disk write."""
    global _kg_save_task
    if _kg_save_task and not _kg_save_task.done():
        _kg_save_task.cancel()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _kg_save_task = loop.create_task(_kg_save_loop(save_callable, delay))


async def _kg_save_loop(save_callable: Callable[[], Any], delay: float) -> None:
    try:
        await asyncio.sleep(delay)
        await asyncio.get_running_loop().run_in_executor(None, save_callable)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"[KG save] {e}")
        # The task inherits the caller's page slot stack, so the notify
        # reaches the page that requested the save. Off-page: nothing to show.
        try:
            client = context.client
        except RuntimeError:
            return
        with client:
            ui.notify(f"Knowledge graph save failed — changes are not yet saved. ({e})", type="negative")