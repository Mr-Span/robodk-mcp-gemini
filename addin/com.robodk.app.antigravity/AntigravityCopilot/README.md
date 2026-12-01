# Antigravity Copilot

Native PySide6 AI Copilot Add-in for RoboDK powered by the Agent Client Protocol (`agy acp`) and `robodk-mcp`.

- RoboDK Add-ins documentation: <https://robodk.com/doc/en/Add-ins.html>
- RoboDK Python API for Apps: <https://robodk.com/doc/en/PythonAPI/app.html>

## Features

- **Warm ACP Session (`QProcess` NDJSON):** Connects over `stdio` JSON-RPC 2.0 to `agy acp` with `ROBODK_PORT` and `ROBODK_HOST` propagated for multi-instance targeting, streaming responses, tool call badges, Tier-2 permission prompts, Fast/Deep model toggle, and turn cancellation.
- **Live Station Context:** Dedicated `QThread` selection poller (`100 ms` active / `1500 ms` unfocused / paused during ACP turns) emitting bounded (`<= 2800` chars) sanitized JSON context inside untrusted-data delimiters without ever including Notes or Python program bodies.
- **One-Shot Viewport Snapshot (`Attach View`):** Captures the active 3D viewport via RoboDK `Snapshot`, downscales to `<= 1280 px`, attaches to the next prompt, and auto-resets.
- **Checkpoint Ring-Buffer Undo:** Saves up to 5 `.rdk` checkpoints in `%TEMP%/robodk_copilot_undo` (250 MB ring cap, read-only turn discard, auto-pause above 15 MB or 400 ms with manual checkpoint override).
- **Win32 Lifecycle Hygiene:** Windows Job Object (`KILL_ON_JOB_CLOSE`), single-instance `QLocalServer`, owner window pairing (`GWLP_HWNDPARENT`), right-edge snapping, and parent PID exit watchdog.

## Actions

- **Antigravity Copilot** (`AntigravityCopilot.py`, checkable): Opens and manages the Copilot window.
- **Settings** (`Settings.py`): Edits ACP command, arguments, model IDs, experimental `EmbedWindow` toggle, and undo thresholds via `roboapps.AppSettings`.

## Requirements

Runs inside RoboDK's embedded Python (`Python 3.10 + robodk + PySide6-Essentials`) with zero extra pip dependencies.
Requires an ACP-compatible CLI (`agy acp` by default) installed and authenticated for AI turns; selection context, viewport snapshot, and checkpoint undo remain functional even without the CLI.
