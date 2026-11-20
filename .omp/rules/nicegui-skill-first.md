# BEFORE any interface/UI work — load the NiceGUI Pythonista skill FIRST

Any task touching the NiceGUI interface (`ui/*.py`, `main.py` page builders, dialogs,
expansions, drawers, buttons, `on_click` handlers, element props, etc.)
must start by loading the NiceGUI Pythonista skill before writing or editing UI code.

## Why

This repo's UI is NiceGUI 3.12.x. Guessing at the API (dialog vs expansion, `on_click`
signature, which kwargs `ui.button` accepts, whether `ui.markdown` renders tables,
how dialogs attach in event handlers) has repeatedly produced bugs:
- `on_click=_open_markdown_help` passed the function directly → NiceGUI calls it
  with the event object → `TypeError` → dialog never opened. Every `on_click`
  in this codebase wraps in `lambda:` to absorb the event (`on_click=lambda _: on_confirm()`).
- `ui.button(..., marker="md-help")` → `TypeError: unexpected keyword argument
  'marker'` — `marker` is not a valid kwarg in this NiceGUI version. Not used
  anywhere else in the codebase.
- A popup `ui.dialog` was invented when the user wanted the side-panel
  `ui.expansion` pattern already used in `ui/review.py` ("How to use this review pane").

## Rule

- **First**, attempt to load the NiceGUI Pythonista skill:
  `read skill://nicegui-pythonista` (and `skill://nicegui`). Load it
  before writing any UI code and follow its API guidance verbatim.
- **If the skill is unavailable** (the loader returns "Unknown skill"),
  do NOT invent NiceGUI patterns. Instead copy an existing **working** pattern
  from this codebase verbatim and adapt only the data:
  - Side-panel help/cheatsheet → `ui.expansion("Title", icon="help_outline").classes("w-full").props("dense")`
    with `ui.column` + `ui.label`/`ui.markdown` inside — see `ui/review.py:1162`
    ("How to use this review pane").
  - Dialog opened from a button → wrap the handler in a lambda:
    `on_click=lambda: _open_dialog()` (NEVER pass the function directly).
  - Before using a NiceGUI kwarg (`marker=`, `icon=`, etc.), grep the codebase
    for an existing call site that uses it — if no call site uses it, it is not
    supported in this version. Do not assume newer NiceGUI features.
- **Verify** any UI change with the NiceGUI test harness
  (`nicegui.testing.User` + `user.find`/`should_see`/`click`), the way
  `inline_test/test_workspace_integration.py` does — do not assert unverified.

## Reference: working on_click patterns in this repo

- `on_click=lambda _: on_confirm()` — lambda absorbs the event arg.
- `on_click=lambda: (_run_export(...), dialog.close()) — multi-statement lambda.
- `ui.dropdown_button` + `ui.item("…", on_click=lambda: _open_style_manager(...))`.
- `ui.expansion("…", icon="help_outline").props("dense")` — collapsible help in a pane/drawer.
