"""Virtualized segment navigator built with NiceGUI's ui.table.

`ui.table` wraps Quasar's QTable; with `virtual-scroll` enabled it only renders
visible rows. No raw Vue templates, no manual JS injection — pure NiceGUI API.
Row clicks fire NiceGUI's built-in `on_row_click` (no $emit hack).
"""
from __future__ import annotations

from nicegui import ui


from .state import WorkspaceState


_COLUMNS = [
    {"name": "comments", "label": "", "field": "comments", "align": "left"},
    {"name": "n", "label": "#", "field": "n", "align": "right",
     "classes": "text-[10px] font-black opacity-50"},
    {"name": "preview", "label": "Segment", "field": "preview", "align": "left"},
    {"name": "status", "label": "", "field": "status", "align": "right"},
]


def _rows(state: WorkspaceState) -> list[dict]:
    # The active segment is NOT part of the row data: NiceGUI resends every
    # row whenever the table is updated, so marking it here costs one full
    # rows payload per segment switch. It is shown by _active_row_rule.
    out = []
    for s in state.segments:
        n_comments = len(s.get("comments") or ())
        out.append({
            "id": s["id"],
            "n": str(s["id"] + 1),
            "preview": (s["target"] or s["source"] or "")[:120],
            "status": "✓" if s["status"] == "done" else "",
            "comments": n_comments,
        })
    return out


def _active_row_rule(table_id: int, segment_id: int) -> str:
    """CSS rule that highlights the navigator row of the active segment.

    Rows carry their segment id on the first cell (``data-sl-seg``), and
    NiceGUI gives the table element the DOM id ``c<table_id>``.
    """
    return (
        f'#c{table_id} tr:has(td[data-sl-seg="{segment_id}"]) '
        "{ background-color: color-mix(in srgb, var(--q-positive) 14%, transparent); }"
    )


_COMMENTS_SLOT = """
<q-td :props="props" :data-sl-seg="props.row.id" style="width: 28px; padding-right: 2px">
  <q-icon v-if="props.row.comments > 0" name="chat" size="16px" color="amber-8">
    <q-badge v-if="props.row.comments > 0" color="amber-8" text-color="white"
             floating rounded :label="props.row.comments" />
  </q-icon>
</q-td>
"""


def build(state: WorkspaceState) -> dict:
    with ui.column().classes("w-full gap-2"):
        with ui.row().classes("w-full items-center justify-between px-1 mb-1"):
            ui.label("SEGMENTS").classes(
                "text-[10px] font-black tracking-[.3em] opacity-60"
            )
            count_label = ui.label(f"{state.active_index + 1} / {len(state.segments)}").classes(
                "text-[10px] font-medium opacity-60"
            )

        # One small style element per navigator: its text names the active row,
        # so switching segments updates a single CSS rule instead of all rows.
        active_row_rule = ui.html("", tag="style", sanitize=False)
        table = (
            ui.table(
                columns=_COLUMNS,
                rows=_rows(state),
                row_key="id",
                pagination=0,
            )
            .props("virtual-scroll dense flat bordered hide-header hide-bottom :rows-per-page-options='[0]'")
            .classes("w-full rounded-xl h-[58vh] max-h-[900px]")
        )
        table.add_slot("body-cell-comments", _COMMENTS_SLOT)
        active_row_rule.set_content(_active_row_rule(table.id, state.active_index))

    def _on_row_click(e):
        # e.args = [event_dict, row_dict, index]
        try:
            row = e.args[1]
            state.set_active(int(row["id"]))
        except Exception as ex:
            print(f"[navigator row click] {ex}")

    table.on("row-click", _on_row_click)

    def _refresh_rows():
        try:
            table.rows = _rows(state)
            table.update()
        except Exception as ex:
            print(f"[navigator refresh] {ex}")

    def _scroll_to_active():
        # ui.table exposes scrollTo on its underlying virtual-scroll. Call via the
        # method-call helper NiceGUI provides on Element. No raw run_javascript.
        try:
            table.run_method("scrollTo", state.active_index, "center-force")
        except Exception as ex:
            print(f"[navigator scroll] {ex}")

    def _on_active() -> None:
        # Only the highlight moves: rows stay as they are and are not resent.
        active_row_rule.set_content(_active_row_rule(table.id, state.active_index))
        count_label.set_text(f"{state.active_index + 1} / {len(state.segments)}")
        _scroll_to_active()

    state.subscribe("active_index", _on_active)
    state.subscribe("segments", _refresh_rows)

    return {"table": table, "count_label": count_label}
