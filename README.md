# robodk-mcp-gemini — RoboDK MCP Server & Native Gemini AI Copilot

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![MCP](https://img.shields.io/badge/Protocol-MCP%20%7C%20ACP%20%7C%20A2A--ready-0B5D8A)](https://modelcontextprotocol.io/)
[![FastMCP](https://img.shields.io/badge/Server-FastMCP-151619)](https://github.com/jlowin/fastmcp)
[![RoboDK](https://img.shields.io/badge/Simulator-RoboDK%206.2%2B-B33A10)](https://robodk.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-2E7D32)](LICENSE)

> **Hardened 33-tool Model Context Protocol (MCP) server for RoboDK (`robodk-mcp`) + Native PySide6 Gemini AI Copilot Add-in (official `.rdkp` package) over ACP (`Agent Client Protocol`) and A2A-ready multi-agent workflows.**

Bring conversational robotics directly into **RoboDK** (often searched as *RobotDK MCP*) without sacrificing deterministic kinematics, collision checking, or industrial safety boundaries. Works with **Google Gemini / Antigravity**, **Claude Desktop**, **Cursor**, and any standard **MCP**, **ACP**, or **A2A** agent orchestrator.

📖 **Full Engineering Story & Architecture Deep Dive:** [Building `robodk-mcp-gemini`: From Robotics Student Daydream to 33-Tool Reality](https://mr-span.github.io/personal-website/blog/building-robodk-mcp-copilot/)

---

## Highlights

- **33 Hardened MCP Tools (`mcp_server/server.py`):** Session control, station inspection, cell editing, forward/inverse kinematics (including nested reference-frame math & batch reachability up to 50 poses), collision checking, immediate gripper actions, native Pick & Place Simulation Events (`INS_TYPE_EVENT` Attach/Detach), offline programming (OLP), post-processors, and viewport vision snapshots (`ImageContent`).
- **82× Faster Warm IPC:** Single-thread persistent `Robolink()` singleton cuts IPC overhead from `13.93 ms` (cold) down to **`0.17 ms`**, with `SolveIK` in **`0.09 ms`** and 20-target batching **`5.8×` faster**.
- **1,800+ Official Online Library Models (`online_library.py`):** Search and mount industrial robots, external axes, and grippers directly from RoboDK's official online catalog with 24-hour local catalog caching.
- **Native PySide6 RoboDK Copilot Add-in (`addin/` & official `.rdkp`):** Docked `Qt.Tool` side panel (`GWLP_HWNDPARENT`, opt-in `EmbedWindow`), adaptive selection poller (`100 ms` active / `1,500 ms` idle), Fast/Deep model toggle, autonomous auto-review (approves non-destructive simulation ops automatically while prompting strictly for critical hardware/security/destructive actions), and Windows Job Object process supervision (`KILL_ON_JOB_CLOSE`).
- **Native Pick & Place Simulation Events (`create_program` + `add_program_event` + `gripper_action`):** Builds full multi-step `MoveJ`/`MoveL` + `Attach`/`Detach` + `Pause`/`SetDO` programs directly via RoboDK's native `INS_TYPE_EVENT` API (zero embedded Python macros).
- **License-Free Multi-Robot JSON Persistence & Undo:** `export_scene_json`, `import_scene_json`, and an in-place JSON snapshot `UndoManager` that work on multi-robot stations even on the **RoboDK Free** tier without calling `rdk.Save()`.
- **Simulation-Only Safety by Default:** Hardware run modes (`RUNMODE` 4, 5, and 6) are hard-blocked server-side (`ROBODK_ALLOW_REAL_ROBOT=false`), `run_program` scans `InstructionList()` against embedded Python scripts in untrusted `.rdk` files, file tools enforce path allowlists & reject UNC traversal, and JSON-RPC `stdio` is FD-isolated.

---

## Architecture (MCP + ACP + A2A-Ready)

```text
PySide6 RoboDK Add-in (Qt.Tool docked panel + adaptive SelectionPoller + JSON Undo + Auto-Review)
  └─ QProcess (Windows Job Object: KILL_ON_JOB_CLOSE)
       └─ Agent Client Protocol (ACP) / Gemini Agent Harness (A2A-ready orchestration)
            └─ robodk-mcp (FastMCP stdio server · 33 hardened tools)
                 └─ Persistent single-thread Robolink() singleton ──▶ RoboDK 6.2.3
```

---

## Measured Micro-Benchmarks & Live Stress-Tests (RoboDK 6.2.3)

| Operation | Cold / Baseline | Warm `robodk-mcp` | Speedup |
| :--- | ---: | ---: | ---: |
| `Robolink()` IPC connection | `13.93 ms` | **`0.17 ms`** | **82× faster** |
| `SolveFK` / `SolveIK` | — | **`0.11 ms` / `0.09 ms`** | Sub-ms |
| `Collisions()` check | `292 ms` init | **`0.40 ms`** | Sub-ms |
| 20 targets (`Render ON` vs `OFF→ON`) | `137.43 ms` | **`23.67 ms`** | **5.8× faster** |
| Viewport PNG snapshot (`ImageContent`) | — | **`66.89 ms`** (~149 KB) | Live vision |

**Live end-to-end workcells built purely via `robodk-mcp` (zero hand-coded station scripts):**
- **2-Robot Handoff Cell:** 2× 6-axis robots on pedestals + vacuum grippers + 2 pallets + central transfer table (`20.79 s` cycle, `valid_ratio: 1.0`, **0 collisions / 192 active pairs**).
- **4-Robot Assembly Line:** 4.3 m conveyor + 2 loaders/assemblers + paint station + palletizer with soft/vacuum/parallel grippers (`67.47 s` cycle, `23.06 m` path, `valid_ratio: 1.0`, **0 collisions / 1,026 active pairs**).

---

## All 33 MCP Tools

| Category | Tools |
| :--- | :--- |
| **Session & Persistence (8)** | `station_status`, `start_robodk`, `new_station`, `open_station`, `save_station`, `export_scene_json`, `import_scene_json`, `set_run_mode` |
| **Inspection, Context, Vision & Library (8)** | `list_items`, `get_item_details`, `get_active_context`, `list_library_files`, `search_online_library`, `load_online_library_model`, `list_post_processors`, `render_snapshot` |
| **Scene & Workcell Editing (8)** | `add_file`, `add_frame`, `add_tool`, `add_target`, `set_item_pose`, `reparent_item`, `configure_item`, `delete_item` |
| **Kinematics, Collisions, Gripper & Motion (5)** | `solve_kinematics` (nested-frame + batch up to 50 poses), `check_collisions`, `set_robot_joints`, `move_robot`, `gripper_action` |
| **Offline Programming, Simulation Events & Export (4)** | `create_program` (supports ordered `instructions` with `movej`/`movel`/`attach`/`detach`/`pause`/`set_do`/`call_program`), `add_program_event`, `run_program`, `generate_program` |

---

## Quick Start

### 1. Run the MCP Server (`uv`)

```bash
git clone https://github.com/Mr-Span/robodk-mcp-gemini.git
cd robodk-mcp-gemini/mcp_server
uv sync
uv run python server.py
```

### 2. Connect to Gemini / Antigravity, Claude Desktop, or Cursor

Add `robodk-mcp` to your MCP client config (see [`examples/mcp_config.example.json`](examples/mcp_config.example.json)):

```json
{
  "mcpServers": {
    "robodk-mcp": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/robodk-mcp-gemini/mcp_server", "python", "server.py"],
      "env": {
        "ROBODK_ALLOW_REAL_ROBOT": "false"
      }
    }
  }
}
```

### 3. Install the Native PySide6 RoboDK Copilot Add-in (`.rdkp` Package or Manual)

- **1-Click Official `.rdkp` Package (Recommended):** Download `com.robodk.app.antigravity-v1.1.0.rdkp` from [GitHub Releases](https://github.com/Mr-Span/robodk-mcp-gemini/releases) and drag-and-drop it into RoboDK (or open **Tools → Add-in Manager → Load Add-in**).
- **Manual Dev Install:** Copy `addin/com.robodk.app.antigravity` into your RoboDK `Addins` folder, restart RoboDK, and enable **Tools → Antigravity Copilot**.

Pair with RoboDK's official [`RoboDK/RoboDK-Agent-Skills`](https://github.com/RoboDK/RoboDK-Agent-Skills) for full post-processor, driver, shape-builder, and station-audit skills.

---

## Known Issues (Work in Progress)

- **Iterative collision recovery can get stuck:** When an agent iteratively adjusts targets or joint paths around tight obstacle clearances with collision checking active, it can occasionally loop or stall trying to escape a collision.
- **Headless `-NOUI` + Simulation Events:** Running RoboDK with `-NOUI` can crash during live `Attach`/`Detach` simulation events; run RoboDK with its normal GUI (or minimized).
- **Windows-first Add-in docking:** `_win32_utils.py` (`GWLP_HWNDPARENT` docking & `JobObject` process cleanup) targets Windows; the MCP server itself is standard Python.

---

## Safety & Hardening

- **`ROBODK_ALLOW_REAL_ROBOT=false` (default):** Blocks hardware execution modes (`RUNMODE` 4, 5, and 6) server-side across `set_run_mode`, `set_robot_joints`, `move_robot`, `run_program`, and `generate_program`.
- **Embedded Python Gate:** `run_program` inspects `InstructionList()` and blocks untrusted `RunCode` / `ITEM_TYPE_PROGRAM_PYTHON` calls unless explicitly allowed.
- **Filesystem & Prompt-Injection Hygiene:** Rejects UNC paths, `..` traversal, and writes to protected RoboDK system folders; wraps station context (`<= 2,800` chars) in untrusted-data delimiters and strips control characters from item names.

---

## Running Tests

```bash
# Live MCP server tests (requires RoboDK running locally)
cd mcp_server
uv run python -m unittest discover -s tests -v

# Native PySide6 Add-in unit tests
python -m unittest discover -s addin/com.robodk.app.antigravity/AntigravityCopilot/_tests -v
```

---

## Author & Links

Built by **Claudiu Șpan** — Applied AI, Automation & Industrial Robotics Engineer (BSc Robotics & MSc Cyber-Physical Systems, Technical University of Cluj-Napoca).

- 🌐 Portfolio: https://mr-span.github.io/personal-website/
- 📝 Technical Blog Post: https://mr-span.github.io/personal-website/blog/building-robodk-mcp-copilot/
- 💼 LinkedIn: https://www.linkedin.com/in/claudiuspan
- 📄 License: [MIT](LICENSE)
