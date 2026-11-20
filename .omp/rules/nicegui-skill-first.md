# BEFORE any interface/UI work — load the NiceGUI Pythonista skill FIRST

Any task touching the NiceGUI interface (`ui/*.py`, `main.py` page builders,
dialogs, expansions, drawers, buttons, `on_click` handlers, element props, styling)
must start by loading the NiceGUI Pythonista skill before writing or editing UI code.

## Rule

- **First**, load the skill: `read skill://pythonista-nicegui` (and its references
  `references/nicegui-styling.md`, `references/ui-architecture.md`).
  Follow its API guidance verbatim. Do NOT invent NiceGUI patterns.
- If the skill is unavailable, copy an existing **working** pattern from this
  codebase verbatim and adapt only the data — never guess at the API.

## Key API facts from the skill (NiceGUI 3.12.x)

These are NOT invented — they're from the installed skill + the codebase:

### Styling — ALWAYS inline style for gap
- **NEVER** Tailwind `gap-*` classes (NiceGUI bug #2171 — excessive vertical spacing on Ubuntu).
  Use `style("gap: 0.75rem")` etc. Conversion: `gap-2`→`0.5rem`, `gap-3`→`0.75rem`, `gap-4`→`1rem`.
- **NEVER** `height: 100%` inside a `max-height` container — collapses to 0. Use explicit
  `height: 80vh` on the parent, or `min-height: 300px`.
- **NEVER** `table-layout: fixed` with percentage widths in `ui.html()` — columns collapse to ~4px.
  Let the browser auto-layout.
- Side-by-side with charts: `ui.element("div").style("display: flex; ...; gap: 24px")` with
  `min-width: 0` on flex children (charts have large intrinsic widths).
- Safe Quasar/Tailwind classes (no inline style needed): `q-pa-md`, `q-mb-md`, `w-full`,
  `items-center`, `justify-between`, `flex-row`, `flex-col`, `bg-grey-9`, `text-positive`, `text-h5`.

### on_click handlers — wrap in a lambda
- NiceGUI calls `on_click` callbacks **with the event object**. A handler that takes
  0 args raises `TypeError` and silently does nothing.
- **ALWAYS** wrap: `on_click=lambda: _open_dialog()` (NEVER `on_click=_open_dialog`).
  Every `on_click` in this codebase uses `lambda:` to absorb the event
  (`on_click=lambda _: on_confirm()`, `on_click=lambda: (_run_export(...), dialog.close())`).

### Element kwargs — grep before using
- Before using any NiceGUI kwarg (`marker=`, `icon=`, …), grep the codebase for an existing
  call site that uses it. If no call site uses it, it is **not** supported in this version.
  Example: `ui.button(..., marker="md-help")` → `TypeError: unexpected keyword argument
  'marker'` — `marker` is not a valid `ui.button` kwarg here. Not used anywhere in the codebase.

### Help/cheatsheet in a side panel — use ui.expansion, not a dialog
- Side-panel help → `ui.expansion("Title", icon="help_outline").classes("w-full").props("dense")`
  with `ui.column` + `ui.label`/`ui.markdown` inside. See `ui/review.py:1162`
  ("How to use this review pane"). Do NOT invent a popup `ui.dialog` for inline help.

### Architecture — business logic out of UI handlers
- Three layers: Data fetching (pure async, returns Pydantic models) → Controller → Thin UI handlers.
- **NEVER** threads for UI — only asyncio (NiceGUI is single-threaded).
- **ALWAYS** log user actions at the start of event handlers; provide feedback when deferred.
- Event handler >30 lines → extract a controller.

## Verify

- Verify any UI change with the NiceGUI test harness (`nicegui.testing.User` +
  `user.find` / `should_see` / `click`), the way `inline_test/test_workspace_integration.py` does.
  `user.find` accepts `kind`, `marker`, `content` (NOT `icon`). Do not assert unverified.
