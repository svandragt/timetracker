# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running

```bash
python3 timetracker.py
# or
make run
```

GTK4 bindings (`python3-gi`) are system packages — do not use `uv` or pip to install them. Use `python3` directly.

## Architecture

Single-file app (`timetracker.py`) built on GTK4 + GLib.

**State** lives entirely in the `TimeTracker(Gtk.Application)` instance:
- `activities` — list of `{name, seconds}` dicts
- `active_index` / `active_start` — which activity is running and when it started
- `config` — work hours + activities, persisted to `~/.config/timetracker/config.json`

**Key flows:**
- `_tick()` runs every second via `GLib.timeout_add_seconds`; it only updates the active row's label (elapsed = `now - active_start + stored seconds`)
- `_pause()` commits elapsed time into `activities[i]["seconds"]` before clearing active state
- `_rebuild_list()` tears down and recreates all activity rows; called on structural changes (add/remove/archive)
- `_schedule_work_events()` computes seconds until work-start/end and arms one-shot `GLib.timeout_add_seconds` callbacks; called on startup and after prefs save

**Persistence:**
- Config + activity state: `~/.config/timetracker/config.json` (written on every change)
- Archive log: `~/.local/share/timetracker/archive.jsonl` (one JSON object per line, appended on archive)

**Dialogs** use `Gtk.Window` (modal, transient) for custom forms and `Gtk.AlertDialog` for confirmations — not the deprecated `Gtk.Dialog` / `Gtk.MessageDialog`.
