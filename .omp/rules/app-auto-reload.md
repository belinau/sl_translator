# App auto-reloads — do NOT restart after edits

The translation editor (`main.py`) is run by launchd (`com.bel.translator`,
plist `~/Library/LaunchAgents/com.bel.translator.plist`) **with uvicorn
watchfiles auto-reload enabled**. Editing any watched source file
(`main.py`, `ui/*.py`, `translate_core/*.py`, `config.py`, `tests/*.py`, …)
triggers an automatic worker reload — no restart needed.

## Rules

- After editing source files, **DO NOT** `launchctl kickstart -k` the app.
  The reload is automatic; a manual restart just kills the user's active
  editor session for no reason.
- Only restart via `launchctl kickstart -k gui/$(id -u)/com.bel.translator`
  when the process is actually **dead/crashed/not listening on :8080**, or
  when an edit touched something watchfiles doesn't pick up (rare).
- After an edit, wait for the reload to settle (watch the log for the next
  `NiceGUI ready to go on http://localhost:8080` line in
  `logs/launchd.err.log` / `launchd.out.log`) before asking the user to test.
- Data-file writes (`data/knowledge.db`, `data/projects/*.json`) do **not**
  trigger reloads — only source files do. So debounced `kg.save` is safe.

## Verifying a code change took effect
- Check the log tail for the `WatchFiles detected changes in '<file>'`
  + subsequent `NiceGUI ready to go` line.
- Ask the user to **reload their browser tab** (the WebSocket reconnects to
  the new worker) — do not assume the old tab is live.

## Homebrew Python upgrades (`com.bel.translator.python-watch`)

The app runs on Homebrew's Python (`.venv/bin/python3.14` links into
`/opt/homebrew/Cellar/python@3.14/<version>`). `brew upgrade python@3.14`
replaces that install on disk while the running app still points at the
deleted copy: its auto-reload then fails (`ModuleNotFoundError: No module
named 'pkgutil'` in `logs/launchd.err.log`) and the app hangs on :8080
while launchd still reports it running.

A second agent, `~/Library/LaunchAgents/com.bel.translator.python-watch.plist`,
watches `/opt/homebrew/Cellar/python@3.14` and runs
`scripts/python_watch_restart.sh` when it changes. The script restarts the app
(`launchctl kickstart -k gui/501/com.bel.translator`) only if the Python build
on disk differs from the one the app is running on; each run is logged in
`logs/launchd.watch.out.log`.
Startup takes 1–2 minutes; a fresh `NiceGUI ready to go` line in
`logs/launchd.out.log` confirms the app is back.