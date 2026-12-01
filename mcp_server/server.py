"""Local FastMCP server for RoboDK station editing, inspection, kinematics, and offline programming.

Hardening & Safety:
- Simulation-only by default: refuses motion, program execution, and program generation
  when RoboDK is in hardware modes (RUNMODE_MAKE_ROBOTPROG_AND_UPLOAD=4,
  RUNMODE_MAKE_ROBOTPROG_AND_START=5, RUNMODE_RUN_ROBOT=6) unless
  ROBODK_ALLOW_REAL_ROBOT=true is set (and confirm_real_robot=True in set_run_mode).
- Thread-safe stdout isolation: relies on FastMCP / mcp.server.stdio claiming fd 1
  (os.dup(1) for JSON-RPC wire, os.dup2(2, 1) diverting stdout prints to stderr),
  plus a single-thread _RoboDKWorker owning a persistent Robolink() singleton so
  concurrent MCP requests never race on sockets or sys.stdout.
- Path allowlist & UNC rejection: blocks UNC paths, null bytes, relative '..' traversal,
  and writes to protected directories (RoboDK Posts/bin/Addins, Startup, .gemini).
- Embedded Python execution gate: inspects program instructions before run_program()
  and blocks INS_TYPE_CODE / Python script calls unless allow_embedded_python=True.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, TypeVar

from fastmcp import FastMCP
from fastmcp.utilities.types import Image
from robodk import robolink, robomath

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import online_library  # noqa: E402

ROBODK_HOST = os.environ.get("ROBODK_HOST", "localhost")
ROBODK_PORT = int(os.environ.get("ROBODK_PORT", "20500"))
ROBODK_EXE = os.environ.get("ROBODK_EXE", r"C:\RoboDK\bin\RoboDK.exe")
ROBODK_POSTS_DIR = os.environ.get("ROBODK_POSTS_DIR", r"C:\RoboDK\Posts")
ALLOW_REAL_ROBOT = os.environ.get("ROBODK_ALLOW_REAL_ROBOT", "false").strip().lower() in {
    "1",
    "true",
    "yes",
}

CONTEXT_START_DELIMITER = "<<<ROBODK_STATION_CONTEXT_UNTRUSTED_DATA>>>"
CONTEXT_END_DELIMITER = "<<<END_ROBODK_STATION_CONTEXT>>>"
MAX_CONTEXT_CHARS = 2800
MAX_ITEM_NAME_CHARS = 120
MAX_SNAPSHOT_CACHE_FILES = 20
MAX_BATCH_IK_POSES = 50

ITEM_TYPE_MAP: dict[str, int] = {
    "station": robolink.ITEM_TYPE_STATION,
    "robot": robolink.ITEM_TYPE_ROBOT,
    "frame": robolink.ITEM_TYPE_FRAME,
    "tool": robolink.ITEM_TYPE_TOOL,
    "object": robolink.ITEM_TYPE_OBJECT,
    "target": robolink.ITEM_TYPE_TARGET,
    "curve": robolink.ITEM_TYPE_CURVE,
    "program": robolink.ITEM_TYPE_PROGRAM,
    "instruction": robolink.ITEM_TYPE_INSTRUCTION,
    "python": robolink.ITEM_TYPE_PROGRAM_PYTHON,
    "machining": robolink.ITEM_TYPE_MACHINING,
    "folder": robolink.ITEM_TYPE_FOLDER,
    "camera": robolink.ITEM_TYPE_CAMERA,
    "notes": robolink.ITEM_TYPE_NOTES,
    "robot_arm": robolink.ITEM_TYPE_ROBOT_ARM,
    "robot_axes": robolink.ITEM_TYPE_ROBOT_AXES,
    "generic": robolink.ITEM_TYPE_GENERIC,
}

ITEM_TYPE_NAMES: dict[int, str] = {v: k for k, v in ITEM_TYPE_MAP.items()}

RUNMODE_MAP: dict[str, int] = {
    "simulate": robolink.RUNMODE_SIMULATE,
    "quickvalidate": robolink.RUNMODE_QUICKVALIDATE,
    "make_robotprog": robolink.RUNMODE_MAKE_ROBOTPROG,
    "make_robotprog_and_upload": robolink.RUNMODE_MAKE_ROBOTPROG_AND_UPLOAD,
    "make_robotprog_and_start": robolink.RUNMODE_MAKE_ROBOTPROG_AND_START,
    "run_robot": robolink.RUNMODE_RUN_ROBOT,
}

RUNMODE_NAMES: dict[int, str] = {v: k for k, v in RUNMODE_MAP.items()}

HARDWARE_RUNMODES: set[int] = {
    robolink.RUNMODE_MAKE_ROBOTPROG_AND_UPLOAD,
    robolink.RUNMODE_MAKE_ROBOTPROG_AND_START,
    robolink.RUNMODE_RUN_ROBOT,
}

POSE_ITEM_TYPES: set[int] = {
    robolink.ITEM_TYPE_FRAME,
    robolink.ITEM_TYPE_TOOL,
    robolink.ITEM_TYPE_OBJECT,
    robolink.ITEM_TYPE_TARGET,
    robolink.ITEM_TYPE_ROBOT,
    robolink.ITEM_TYPE_CAMERA,
}

BBOX_ITEM_TYPES: set[int] = {
    robolink.ITEM_TYPE_ROBOT,
    robolink.ITEM_TYPE_OBJECT,
    robolink.ITEM_TYPE_TOOL,
}

mcp = FastMCP(
    name="robodk-mcp",
    instructions=(
        "Local RoboDK MCP server for inspecting and editing robot stations, "
        "checking kinematics/collisions, taking viewport snapshots, and generating "
        "offline robot programs. Pose vectors use RoboDK XYZ+Rxyz convention: "
        "[x_mm, y_mm, z_mm, rx, ry, rz]. Simulation-only by default."
    ),
)

_T = TypeVar("_T")


def _is_robodk_listening(timeout: float = 0.5) -> bool:
    """Return True if a TCP listener responds on ROBODK_HOST:ROBODK_PORT."""
    try:
        with socket.create_connection((ROBODK_HOST, ROBODK_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def _connect() -> robolink.Robolink:
    """Open a new Robolink TCP API connection to a running RoboDK instance."""
    if not _is_robodk_listening():
        raise RuntimeError(
            f"RoboDK is not listening on {ROBODK_HOST}:{ROBODK_PORT}. "
            "Launch RoboDK first or call start_robodk()."
        )
    rdk = robolink.Robolink(robodk_ip=ROBODK_HOST, port=ROBODK_PORT, close_std_out=True)
    if rdk.COM is None and not rdk.Connect():
        raise RuntimeError(f"Failed to connect to RoboDK at {ROBODK_HOST}:{ROBODK_PORT}.")
    if rdk.COM is not None:
        with contextlib.suppress(OSError, AttributeError):
            rdk.COM.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    with contextlib.suppress(Exception):
        rdk.Command("API_NODELAY", "1")
    return rdk


def _is_disconnect_error(exc: BaseException) -> bool:
    """Return True if exc indicates a dropped socket or RoboDK RPC desync."""
    if isinstance(
        exc,
        (
            FileNotFoundError,
            PermissionError,
            FileExistsError,
            IsADirectoryError,
            NotADirectoryError,
        ),
    ):
        return False
    if isinstance(exc, (ConnectionError, TimeoutError, struct.error, EOFError)):
        return True
    if isinstance(exc, OSError):
        return getattr(exc, "filename", None) is None
    return type(exc) is Exception and str(exc) in {
        "Communication problems",
        "Unable to connect",
    }


class _RoboDKWorker:
    """Single-thread worker owning a persistent Robolink() singleton."""

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="robodk-rpc")
        self._rdk: robolink.Robolink | None = None
        self._render_lock = threading.Lock()
        self._render_depth = 0
        self._collision_active = False
        self._item_sources: dict[str, dict[str, Any]] = {}

    def _ensure_connected(self) -> robolink.Robolink:
        if self._rdk is None:
            self._rdk = _connect()
            setattr(self._rdk, "_mcp_collision_active", self._collision_active)
        return self._rdk

    def _reset_connection(self) -> None:
        rdk = self._rdk
        self._rdk = None
        with self._render_lock:
            self._render_depth = 0
        if rdk is not None:
            with contextlib.suppress(Exception):
                rdk.Disconnect()

    def run(self, fn: Callable[[robolink.Robolink], _T], *, retry_on_disconnect: bool = False) -> _T:
        """Execute fn(rdk) on the dedicated worker thread.

        Tier-0 idempotent reads pass retry_on_disconnect=True so a stale socket
        reconnects once transparently. Tier-1/2 mutations pass False (fail-closed)
        while clearing the dead singleton so subsequent calls can reconnect.
        """
        def _task() -> _T:
            rdk = self._ensure_connected()
            try:
                return fn(rdk)
            except Exception as exc:
                if not _is_disconnect_error(exc):
                    raise
                self._reset_connection()
                if not retry_on_disconnect:
                    raise
                fresh_rdk = self._ensure_connected()
                try:
                    return fn(fresh_rdk)
                except Exception as retry_exc:
                    if _is_disconnect_error(retry_exc):
                        self._reset_connection()
                    raise

        return self._executor.submit(_task).result()


_worker = _RoboDKWorker()


def _run_rdk(fn: Callable[[robolink.Robolink], _T], *, retry_on_disconnect: bool = False) -> _T:
    """Dispatch a RoboDK API callable through the single-thread _RoboDKWorker."""
    return _worker.run(fn, retry_on_disconnect=retry_on_disconnect)


@contextlib.contextmanager
def _render_suspended(rdk: robolink.Robolink):
    """Ref-counted context manager suspending auto-render during multi-step edits."""
    with _worker._render_lock:
        if _worker._render_depth == 0:
            rdk.Render(False)
        _worker._render_depth += 1

    exc_active = False
    try:
        yield
    except BaseException:
        exc_active = True
        raise
    finally:
        should_restore = False
        with _worker._render_lock:
            if _worker._render_depth > 0:
                _worker._render_depth -= 1
                should_restore = _worker._render_depth == 0
        if should_restore:
            try:
                rdk.Render(True)
            except Exception:
                if not exc_active:
                    raise


def _sanitize_name(raw: Any, max_len: int = MAX_ITEM_NAME_CHARS) -> str:
    """Strip control characters/newlines and truncate untrusted RoboDK names."""
    text = "" if raw is None else str(raw)
    cleaned = "".join(
        " " if ch in "\r\n\t" else ("" if (ord(ch) < 32 or 127 <= ord(ch) <= 159) else ch)
        for ch in text
    )
    return " ".join(cleaned.split())[:max_len]


def _check_raw_path_safety(raw_path: str) -> str:
    """Reject empty strings, null bytes, and Windows UNC/network paths early."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("File path cannot be empty.")
    if "\x00" in raw_path:
        raise PermissionError("Rejected path containing null bytes.")
    stripped = raw_path.strip()
    if (
        stripped.startswith("\\\\")
        or stripped.startswith("//")
        or Path(stripped).drive.startswith("\\\\")
    ):
        raise PermissionError(
            f"Rejected UNC/network path: '{raw_path}'. Only allowlisted local paths are permitted."
        )
    return stripped


def _get_forbidden_write_dirs() -> list[Path]:
    """Return resolved protected directories that must never be written to."""
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
    program_data = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
    user_profile = Path(os.environ.get("USERPROFILE", str(home)))
    candidates = [
        Path(ROBODK_POSTS_DIR),
        Path(r"C:\RoboDK\Posts"),
        Path(r"C:\RoboDK\bin"),
        Path(ROBODK_EXE).parent,
        Path(r"C:\RoboDK\Addins"),
        appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup",
        program_data / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup",
        home / ".gemini",
        user_profile / ".gemini",
    ]
    resolved: list[Path] = []
    for cand in candidates:
        with contextlib.suppress(OSError, RuntimeError):
            resolved.append(cand.expanduser().resolve())
    return resolved


def _get_library_path(rdk: robolink.Robolink) -> Path:
    """Return RoboDK's configured Library path."""
    raw = rdk.getParam("PATH_LIBRARY")
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip())
    return Path(r"C:\RoboDK\Library")


def _get_allowed_roots(*, for_write: bool, rdk: robolink.Robolink | None = None) -> list[Path]:
    """Return resolved allowlisted directories for reads or writes."""
    home = Path.home()
    user_profile = Path(os.environ.get("USERPROFILE", str(home)))
    candidates: list[Path] = [
        Path(tempfile.gettempdir()),
        Path(r"C:\Dev"),
        home / "Desktop",
        home / "Documents",
        home / "OneDrive" / "Desktop",
        home / "OneDrive" / "Documents",
        user_profile / "Desktop",
        user_profile / "Documents",
        user_profile / "OneDrive" / "Desktop",
        user_profile / "OneDrive" / "Documents",
    ]

    for env_key in ("TEMP", "TMP"):
        val = os.environ.get(env_key, "").strip()
        if val:
            candidates.append(Path(val))

    if not for_write:
        candidates.append(Path(r"C:\RoboDK\Library"))
        candidates.append(online_library.get_models_cache_dir())
        if rdk is not None:
            with contextlib.suppress(Exception):
                candidates.append(_get_library_path(rdk))

    if rdk is not None:
        with contextlib.suppress(Exception):
            raw_open = rdk.getParam("PATH_OPENSTATION")
            if isinstance(raw_open, str) and raw_open.strip():
                _check_raw_path_safety(raw_open)
                open_p = Path(raw_open.strip()).expanduser().resolve()
                if open_p.suffix.lower() == ".rdk" or open_p.is_file():
                    candidates.append(open_p.parent)
                else:
                    candidates.append(open_p)
        with contextlib.suppress(Exception):
            raw_desktop = rdk.getParam("PATH_DESKTOP")
            if isinstance(raw_desktop, str) and raw_desktop.strip():
                _check_raw_path_safety(raw_desktop)
                candidates.append(Path(raw_desktop.strip()))

    extra_raw = os.environ.get("ROBODK_ALLOWED_DIRS", "").strip()
    if extra_raw:
        for seg in extra_raw.split(";"):
            seg = seg.strip()
            if not seg:
                continue
            try:
                _check_raw_path_safety(seg)
            except (PermissionError, ValueError):
                continue
            candidates.append(Path(seg))

    roots: list[Path] = []
    for cand in candidates:
        with contextlib.suppress(OSError, RuntimeError):
            resolved = cand.expanduser().resolve()
            if not str(resolved).startswith("\\\\"):
                roots.append(resolved)
    return roots


def _validate_path(
    raw_path: str,
    *,
    for_write: bool,
    rdk: robolink.Robolink | None = None,
) -> Path:
    """Validate and resolve a filesystem path against UNC, protected-dir, and allowlist rules."""
    stripped = _check_raw_path_safety(raw_path)
    resolved = Path(stripped).expanduser().resolve()
    resolved_str = str(resolved)
    if (
        resolved_str.startswith("\\\\")
        or resolved_str.startswith("//")
        or resolved.drive.startswith("\\\\")
    ):
        raise PermissionError(f"Rejected UNC/network path after resolution: '{resolved}'.")

    if for_write:
        for blocked in _get_forbidden_write_dirs():
            if resolved == blocked or resolved.is_relative_to(blocked):
                raise PermissionError(
                    f"Write access denied inside protected directory '{blocked}': {resolved}"
                )

    allowed_roots = _get_allowed_roots(for_write=for_write, rdk=rdk)
    if not any(resolved == root or resolved.is_relative_to(root) for root in allowed_roots):
        raise PermissionError(
            f"Path '{resolved}' is outside allowed RoboDK MCP directories."
        )
    return resolved


def _parse_item_type(item_type: str | None) -> int | None:
    if not item_type:
        return None
    key = item_type.strip().lower()
    if key not in ITEM_TYPE_MAP:
        valid = ", ".join(sorted(ITEM_TYPE_MAP))
        raise ValueError(f"Unknown item_type '{item_type}'. Valid values: {valid}")
    return ITEM_TYPE_MAP[key]


def _get_item(
    rdk: robolink.Robolink,
    name: str | None = None,
    item_type: str | None = None,
    *,
    item_id: str | None = None,
) -> robolink.Item:
    """Resolve an item by stable item_id (preferred when given) or by item name."""
    itype = _parse_item_type(item_type)
    if item_id is not None and str(item_id).strip():
        raw_id = str(item_id).strip()
        try:
            ptr = int(raw_id)
        except ValueError as exc:
            raise ValueError(f"Invalid item_id '{item_id}': expected integer item pointer.") from exc
        if ptr <= 0:
            raise ValueError(f"Invalid item_id '{item_id}': must be positive.")
        item = robolink.Item(rdk, ptr)
        if not item.Valid(check_deleted=True):
            raise ValueError(f"Item ID '{item_id}' is invalid or deleted in active RoboDK station.")
        if itype is not None:
            actual_type = item.Type()
            if actual_type != itype:
                actual_name = ITEM_TYPE_NAMES.get(actual_type, f"type_{actual_type}")
                raise ValueError(
                    f"Item ID '{item_id}' has type '{actual_name}', expected '{item_type}'."
                )
        return item

    if name is None or not name.strip():
        raise ValueError("Either item name or item_id must be provided.")
    item = rdk.Item(name, itype) if itype is not None else rdk.Item(name)
    if not item.Valid():
        kind = f" of type '{item_type}'" if item_type else ""
        raise ValueError(f"Item '{name}'{kind} not found in active RoboDK station.")
    return item


def _verify_expected_station(rdk: robolink.Robolink, expected_station_id: str | None) -> None:
    """Fail-closed guard ensuring mutations hit the station the caller expects."""
    if expected_station_id is None:
        return
    station = rdk.ActiveStation()
    actual_id = str(station.item) if station.Valid() else ""
    if actual_id != str(expected_station_id).strip():
        actual_name = station.Name() if station.Valid() else "none"
        raise ValueError(
            f"Active station ID mismatch: expected '{expected_station_id}', "
            f"got '{actual_id}' ({actual_name})."
        )


def _pose_to_list(pose: robomath.Mat) -> list[float]:
    return [round(float(v), 4) for v in robomath.Pose_2_TxyzRxyz(pose)]


def _list_to_pose(pose_xyzrxyz: list[float]) -> robomath.Mat:
    if len(pose_xyzrxyz) != 6:
        raise ValueError(
            "pose_xyzrxyz must contain exactly 6 numbers: [x_mm, y_mm, z_mm, rx, ry, rz]."
        )
    return robomath.TxyzRxyz_2_Pose([float(v) for v in pose_xyzrxyz])


def _mat_to_float_list(mat: robomath.Mat) -> list[float]:
    return [round(float(v), 4) for v in mat.list()]


def _safe_bbox(item: robolink.Item, relative: bool = False) -> dict[str, Any] | None:
    """Safely query item bounding box as a dict (world or relative/local).

    Note: RoboDK 6.2.3 crashes when 'BoundingBox' with 'Relative' is requested on
    an ITEM_TYPE_ROBOT item, so relative queries on robots return None safely.
    When relative=True on objects/tools, robolink.Item.setParam returns raw JSON text
    starting with '{', which this helper parses defensively.
    """
    if relative and callable(getattr(item, "Type", None)):
        with contextlib.suppress(Exception):
            if item.Type() == robolink.ITEM_TYPE_ROBOT:
                return None
    try:
        val = item.setParam("BoundingBox", "Relative" if relative else "")
    except Exception:
        return None
    if isinstance(val, dict):
        return val
    if isinstance(val, str) and val.lstrip().startswith("{"):
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, dict) else None
        except (ValueError, TypeError):
            return None
    return None


def _set_collision_checking(rdk: robolink.Robolink, enabled: bool) -> int:
    """Toggle global collision checking and record tracked state."""
    state = robolink.COLLISION_ON if enabled else robolink.COLLISION_OFF
    res = int(rdk.setCollisionActive(state))
    _worker._collision_active = enabled
    setattr(rdk, "_mcp_collision_active", enabled)
    return res


def _collision_checking_enabled(rdk: robolink.Robolink) -> bool:
    """Determine whether collision checking is actively enabled on rdk.

    RoboDK 6.2.3's Python API (`robodk.robolink.Robolink`) does not expose a
    `CollisionActive()` getter, `getParam` collision key, or `Command` getter
    (`CollisionCalcTime` returns `'-1'`). If an object exposes `CollisionActive()`,
    we call it directly; otherwise we return the tracked state set via
    `setCollisionActive` (defaulting to False until enabled).
    """
    getter = getattr(rdk, "CollisionActive", None)
    if callable(getter):
        return bool(getter())
    return bool(getattr(rdk, "_mcp_collision_active", False))


def _enforce_simulation_safety(rdk: robolink.Robolink, action: str) -> None:
    mode = rdk.RunMode()
    if mode in HARDWARE_RUNMODES and not ALLOW_REAL_ROBOT:
        mode_name = RUNMODE_NAMES.get(mode, str(mode))
        raise PermissionError(
            f"Blocked '{action}': RoboDK is in {mode_name} (hardware mode {mode}), "
            "and ROBODK_ALLOW_REAL_ROBOT is not enabled. Switch RoboDK back to Simulate "
            "or explicitly enable ROBODK_ALLOW_REAL_ROBOT=true in mcp_config.json."
        )


def _snapshot_summary(rdk: robolink.Robolink) -> dict[str, Any]:
    station = rdk.ActiveStation()
    items = rdk.ItemList()
    counts: dict[str, int] = {}
    for it in items:
        tname = ITEM_TYPE_NAMES.get(it.Type(), f"type_{it.Type()}")
        counts[tname] = counts.get(tname, 0) + 1
    mode = rdk.RunMode()
    open_stations = [s.Name() for s in rdk.getOpenStations()]
    station_path = rdk.getParam("PATH_OPENSTATION")
    return {
        "connected": True,
        "host": ROBODK_HOST,
        "port": ROBODK_PORT,
        "version": rdk.Version(),
        "station_id": str(station.item) if station.Valid() else None,
        "active_station": station.Name() if station.Valid() else None,
        "station_path": station_path if isinstance(station_path, str) else None,
        "open_stations": open_stations,
        "run_mode": RUNMODE_NAMES.get(mode, str(mode)),
        "allow_real_robot": ALLOW_REAL_ROBOT,
        "simulation_speed": float(rdk.SimulationSpeed()),
        "item_count": len(items),
        "counts_by_type": counts,
    }


def _prune_snapshot_cache(
    snapshot_dir: Path,
    max_files: int = MAX_SNAPSHOT_CACHE_FILES,
    keep: Path | None = None,
) -> None:
    """Enforce an LRU file cap (max_files) in the temporary snapshot directory."""
    files = [p for p in snapshot_dir.iterdir() if p.is_file()]
    if len(files) <= max_files:
        return
    files.sort(key=lambda p: p.stat().st_mtime)
    excess = len(files) - max_files
    deleted = 0
    keep_resolved = keep.resolve() if keep is not None else None
    for candidate in files:
        if deleted >= excess:
            break
        if keep_resolved is not None and candidate.resolve() == keep_resolved:
            continue
        with contextlib.suppress(OSError):
            candidate.unlink()
            deleted += 1


def _inspect_program_for_embedded_code(
    rdk: robolink.Robolink, prog: robolink.Item
) -> list[str]:
    """Inspect a RoboDK program for INS_TYPE_CODE or Python script invocations."""
    findings: list[str] = []
    if prog.Type() == robolink.ITEM_TYPE_PROGRAM_PYTHON:
        findings.append(f"Program '{prog.Name()}' is a Python item (ITEM_TYPE_PROGRAM_PYTHON).")

    with contextlib.suppress(Exception):
        py_link = prog.getLink(robolink.ITEM_TYPE_PROGRAM_PYTHON)
        if py_link.Valid():
            findings.append(f"Program links to Python item '{py_link.Name()}'.")

    py_names: set[str] = set()
    with contextlib.suppress(Exception):
        for it in rdk.ItemList(robolink.ITEM_TYPE_PROGRAM_PYTHON):
            if it.Valid():
                py_names.add(it.Name().strip().lower())

    count = int(prog.InstructionCount())
    for idx in range(count):
        ins_name, instype, *_ = prog.Instruction(idx)
        ins_label = str(ins_name or "").strip()
        if instype == robolink.INS_TYPE_CODE:
            findings.append(f"Instruction #{idx} invokes INS_TYPE_CODE / RunCode ('{ins_label}').")
            continue
        call_target = ins_label.split("(", 1)[0].strip().lower()
        if call_target and call_target in py_names:
            findings.append(f"Instruction #{idx} calls Python item '{ins_label}'.")
            continue
        with contextlib.suppress(Exception):
            meta = prog.setParam(str(idx), "")
            if isinstance(meta, dict):
                code_str = str(meta.get("Code", "")).strip()
                code_target = code_str.split("(", 1)[0].strip().lower()
                if meta.get("Type") == robolink.INS_TYPE_CODE or (
                    code_target and code_target in py_names
                ):
                    findings.append(
                        f"Instruction #{idx} invokes embedded code/Python ('{code_str or ins_label}')."
                    )

    with contextlib.suppress(Exception):
        _ = prog.InstructionList()

    return findings


def _format_context_envelope(payload: dict[str, Any], max_chars: int) -> tuple[str, bool]:
    """Serialize payload into a bounded untrusted-data envelope <= max_chars."""
    budget = max(120, min(int(max_chars), MAX_CONTEXT_CHARS))

    def _wrap(data: dict[str, Any]) -> str:
        body = json.dumps(data, separators=(",", ":"), ensure_ascii=True)
        return f"{CONTEXT_START_DELIMITER}\n{body}\n{CONTEXT_END_DELIMITER}"

    work = {
        "station_id": payload["station_id"],
        "station_name": payload["station_name"],
        "run_mode": payload["run_mode"],
        "selected_items": list(payload["selected_items"]),
        "counts_by_type": dict(payload["counts_by_type"]),
        "tree_skeleton": list(payload["tree_skeleton"]),
    }

    envelope = _wrap(work)
    if len(envelope) <= budget:
        return envelope, False

    # 1. Trim tree skeleton entries from the tail.
    while work["tree_skeleton"] and len(envelope) > budget:
        step = max(1, len(work["tree_skeleton"]) // 2)
        work["tree_skeleton"] = work["tree_skeleton"][: len(work["tree_skeleton"]) - step]
        envelope = _wrap(work)

    # 2. Compact heavy fields on selected items if still over budget.
    if len(envelope) > budget:
        compact_sel = []
        for entry in work["selected_items"]:
            slim = {k: v for k, v in entry.items() if k not in {"bounding_box_world", "joints"}}
            compact_sel.append(slim)
        work["selected_items"] = compact_sel
        envelope = _wrap(work)

    # 3. Trim selected_items from the tail.
    while work["selected_items"] and len(envelope) > budget:
        work["selected_items"].pop()
        envelope = _wrap(work)

    # 4. Drop counts_by_type or shorten station_name if an ultra-tight budget was requested.
    if len(envelope) > budget:
        work["counts_by_type"] = {}
        envelope = _wrap(work)

    if len(envelope) > budget and work["station_name"]:
        overflow = len(envelope) - budget
        keep_len = max(0, len(work["station_name"]) - overflow)
        work["station_name"] = work["station_name"][:keep_len]
        envelope = _wrap(work)

    return envelope, True


# ---------------------------------------------------------------------------
# 1. Session & Station Management
# ---------------------------------------------------------------------------


@mcp.tool()
def station_status() -> dict[str, Any]:
    """Return connection status, RoboDK version, active station info, run mode, and item counts."""
    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        return _snapshot_summary(rdk)

    try:
        return _run_rdk(_op, retry_on_disconnect=True)
    except RuntimeError:
        if not _is_robodk_listening():
            return {
                "connected": False,
                "host": ROBODK_HOST,
                "port": ROBODK_PORT,
                "allow_real_robot": ALLOW_REAL_ROBOT,
                "message": "RoboDK is not running. Call start_robodk() or launch RoboDK manually.",
            }
        raise


@mcp.tool()
def start_robodk(hidden: bool = False, wait_seconds: float = 15.0) -> dict[str, Any]:
    """Start RoboDK if not already running and wait until the API socket responds.

    Args:
        hidden: Start RoboDK minimized/hidden (-HIDDEN -NOSPLASH) if True.
        wait_seconds: Max seconds to wait for RoboDK TCP API on ROBODK_PORT.
    """
    if _is_robodk_listening():
        res = _run_rdk(_snapshot_summary, retry_on_disconnect=True)
        res["already_running"] = True
        return res

    exe = Path(ROBODK_EXE)
    if not exe.exists():
        raise FileNotFoundError(
            f"RoboDK executable not found at '{exe}'. Set ROBODK_EXE environment variable."
        )

    cmd = [str(exe), "-NOSPLASH", f"-PORT={ROBODK_PORT}"]
    if hidden:
        cmd.append("-HIDDEN")

    subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
    )

    deadline = time.time() + max(1.0, float(wait_seconds))
    while time.time() < deadline:
        if _is_robodk_listening(timeout=0.5):
            time.sleep(0.5)
            res = _run_rdk(_snapshot_summary, retry_on_disconnect=True)
            res["already_running"] = False
            return res
        time.sleep(0.4)

    raise TimeoutError(
        f"Launched '{exe}' but RoboDK API did not respond on {ROBODK_HOST}:{ROBODK_PORT} "
        f"within {wait_seconds}s."
    )


@mcp.tool()
def new_station(name: str = "New Station") -> dict[str, Any]:
    """Create a new empty RoboDK station and set it as active."""
    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        with _render_suspended(rdk):
            station = rdk.AddStation(name)
            rdk.setActiveStation(station)
        return _snapshot_summary(rdk)

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def open_station(file_path: str) -> dict[str, Any]:
    """Open an existing .rdk station file in RoboDK (path must be allowlisted)."""
    _check_raw_path_safety(file_path)

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        path = _validate_path(file_path, for_write=False, rdk=rdk)
        if not path.exists():
            raise FileNotFoundError(f"Station file not found: {path}")
        with _render_suspended(rdk):
            item = rdk.AddFile(str(path))
            if item.Valid() and item.Type() == robolink.ITEM_TYPE_STATION:
                rdk.setActiveStation(item)
        return {
            "opened": str(path),
            "item_id": str(item.item) if item.Valid() else None,
            "item_name": item.Name() if item.Valid() else None,
            "status": _snapshot_summary(rdk),
        }

    return _run_rdk(_op, retry_on_disconnect=False)


def _load_item_sources(_rdk: robolink.Robolink) -> dict[str, dict[str, Any]]:
    """Return in-memory map of item_id -> file/online source metadata recorded by this server."""
    return dict(_worker._item_sources)


def _record_item_source(_rdk: robolink.Robolink, item_id: str, source: dict[str, Any]) -> None:
    """Record an item's source path / online catalog metadata for license-free JSON scene export."""
    if item_id and isinstance(source, dict):
        _worker._item_sources[str(item_id)] = dict(source)


def _infer_source_for_item(
    item_id: str,
    name: str,
    itype: int,
    known_sources: dict[str, dict[str, Any]],
    catalog_by_name: dict[str, dict[str, Any]],
    lib_dir: Path,
) -> dict[str, Any] | None:
    if item_id in known_sources:
        return dict(known_sources[item_id])
    if itype not in {robolink.ITEM_TYPE_ROBOT, robolink.ITEM_TYPE_TOOL, robolink.ITEM_TYPE_OBJECT}:
        return None
    low = name.strip().lower()
    if low in catalog_by_name:
        entry = catalog_by_name[low]
        return {"online_id": entry["id"], "online_filename": entry["filename"]}
    # Try matching base name without trailing " 2", " (2)" suffix in catalog
    stripped_num = low.rsplit(" ", 1)[0] if " " in low and low.rsplit(" ", 1)[1].isdigit() else ""
    if stripped_num and stripped_num in catalog_by_name:
        entry = catalog_by_name[stripped_num]
        return {"online_id": entry["id"], "online_filename": entry["filename"]}
    if lib_dir.exists():
        ext = ".robot" if itype == robolink.ITEM_TYPE_ROBOT else (".tool" if itype == robolink.ITEM_TYPE_TOOL else "")
        if ext:
            for candidate in lib_dir.rglob(f"*{ext}"):
                if candidate.stem.lower() == low or candidate.stem.lower().replace("-", " ") == low:
                    return {"local_path": str(candidate.resolve())}
    return None


@mcp.tool()
def save_station(file_path: str, expected_station_id: str | None = None) -> dict[str, Any]:
    """Save the active RoboDK station to an allowlisted .rdk file path (subject to RoboDK license limits)."""
    stripped = _check_raw_path_safety(file_path)
    candidate = Path(stripped).expanduser()
    if candidate.suffix.lower() != ".rdk":
        candidate = candidate.with_suffix(".rdk")

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        path = _validate_path(str(candidate), for_write=True, rdk=rdk)
        path.parent.mkdir(parents=True, exist_ok=True)
        ok = rdk.Save(str(path))
        return {"saved": bool(ok), "file_path": str(path)}

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def export_scene_json(file_path: str) -> dict[str, Any]:
    """Export the full RoboDK scene to an external JSON manifest without calling rdk.Save().

    Works on RoboDK Free licenses even with multiple robots/mechanisms. Captures hierarchy,
    frames, robots (with joints & source file/online library ID), tools, objects, targets,
    visibility, poses, and MoveJ/MoveL programs so the scene can be rebuilt via import_scene_json().
    """
    stripped = _check_raw_path_safety(file_path)
    candidate = Path(stripped).expanduser()
    if candidate.suffix.lower() != ".json":
        candidate = candidate.with_name(candidate.name + ".robodk-scene.json")

    catalog_by_name: dict[str, dict[str, Any]] = {}
    with contextlib.suppress(Exception):
        cache_file = online_library.get_cache_dir() / "online_catalog.json"
        if cache_file.exists():
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
            for e in payload.get("entries") or []:
                if isinstance(e, dict) and e.get("name"):
                    catalog_by_name[str(e["name"]).strip().lower()] = e
                    if e.get("id"):
                        catalog_by_name[str(e["id"]).strip().lower()] = e

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        out_path = _validate_path(str(candidate), for_write=True, rdk=rdk)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        station = rdk.ActiveStation()
        if not station.Valid():
            raise RuntimeError("No active RoboDK station to export.")

        known_sources = _load_item_sources(rdk)
        lib_dir = _get_library_path(rdk)

        ordered_items: list[robolink.Item] = []
        visited: set[str] = set()

        def _walk(node: robolink.Item) -> None:
            for ch in node.Childs():
                if not ch.Valid():
                    continue
                cid = str(ch.item)
                if cid in visited:
                    continue
                visited.add(cid)
                ordered_items.append(ch)
                _walk(ch)

        _walk(station)

        id_to_ref: dict[str, str] = {str(station.item): "root"}
        for idx, it in enumerate(ordered_items, start=1):
            id_to_ref[str(it.item)] = f"n{idx}"

        exported_items: list[dict[str, Any]] = []
        exported_programs: list[dict[str, Any]] = []
        robot_count = 0
        with_source = 0
        without_source = 0

        for it in ordered_items:
            itype = it.Type()
            iid = str(it.item)
            ref = id_to_ref[iid]
            parent = it.Parent()
            parent_ref = id_to_ref.get(str(parent.item), "root") if parent.Valid() else "root"
            tname = ITEM_TYPE_NAMES.get(itype, f"type_{itype}")

            if itype == robolink.ITEM_TYPE_PROGRAM:
                prog_robot = it.getLink(robolink.ITEM_TYPE_ROBOT)
                prog_robot_ref = id_to_ref.get(str(prog_robot.item)) if prog_robot.Valid() else None
                instructions: list[dict[str, Any]] = []
                n_ins = int(it.InstructionCount())
                for i in range(n_ins):
                    with contextlib.suppress(Exception):
                        ins_tuple = it.Instruction(i)
                        ins_name = str(ins_tuple[0]) if ins_tuple else ""
                        ins_type = int(ins_tuple[1]) if (len(ins_tuple) > 1 and ins_tuple[1] is not None) else -1
                        move_type = int(ins_tuple[2]) if (len(ins_tuple) > 2 and ins_tuple[2] is not None) else -1
                        if ins_type == getattr(robolink, "INS_TYPE_MOVE", 0):
                            tgt_name = ""
                            if "(" in ins_name and ins_name.endswith(")"):
                                tgt_name = ins_name[ins_name.find("(") + 1 : -1].strip()
                            instructions.append(
                                {
                                    "type": "movel" if move_type == getattr(robolink, "MOVE_TYPE_LINEAR", 2) else "movej",
                                    "move_type": "MoveL" if move_type == getattr(robolink, "MOVE_TYPE_LINEAR", 2) else "MoveJ",
                                    "target_name": tgt_name,
                                }
                            )
                        elif ins_type == getattr(robolink, "INS_TYPE_EVENT", 7):
                            ins_dict = it.setParam(i)
                            if isinstance(ins_dict, dict):
                                behavior = int(ins_dict.get("Behavior", 0))
                                if behavior in {0, 1}:
                                    t_ptr = str(ins_dict.get("ToolPtr") or "0")
                                    f_ptr = str(ins_dict.get("FramePtr") or "0")
                                    instructions.append(
                                        {
                                            "type": "attach" if behavior == 0 else "detach",
                                            "name": str(ins_dict.get("Name") or ins_name),
                                            "tool_ref": id_to_ref.get(t_ptr),
                                            "frame_ref": id_to_ref.get(f_ptr) if f_ptr != "0" else None,
                                            "attach_distance_mm": float(ins_dict.get("AttachDistance", 200)),
                                        }
                                    )
                        elif ins_type == getattr(robolink, "INS_TYPE_PAUSE", 6):
                            ins_dict = it.setParam(i)
                            if isinstance(ins_dict, dict) and "Pause" in ins_dict:
                                instructions.append({"type": "pause", "ms": float(ins_dict["Pause"])})
                exported_programs.append(
                    {
                        "ref": ref,
                        "name": it.Name(),
                        "parent_ref": parent_ref,
                        "robot_ref": prog_robot_ref,
                        "instructions": instructions,
                    }
                )
                continue

            if itype in {robolink.ITEM_TYPE_NOTES, robolink.ITEM_TYPE_PROGRAM_PYTHON}:
                continue

            entry: dict[str, Any] = {
                "ref": ref,
                "name": it.Name(),
                "type": tname,
                "parent_ref": parent_ref,
                "visible": bool(it.Visible()),
            }
            if itype in {
                robolink.ITEM_TYPE_FRAME,
                robolink.ITEM_TYPE_TOOL,
                robolink.ITEM_TYPE_OBJECT,
                robolink.ITEM_TYPE_TARGET,
                robolink.ITEM_TYPE_CAMERA,
            }:
                with contextlib.suppress(Exception):
                    entry["pose_local_xyzrxyz"] = _pose_to_list(it.Pose())

            if itype == robolink.ITEM_TYPE_ROBOT:
                robot_count += 1
                with contextlib.suppress(Exception):
                    entry["joints"] = _mat_to_float_list(it.Joints())
                with contextlib.suppress(Exception):
                    entry["joints_home"] = _mat_to_float_list(it.JointsHome())
                with contextlib.suppress(Exception):
                    post = it.setParam("PostProcessor")
                    if isinstance(post, str) and post:
                        entry["post_processor"] = post
            elif itype == robolink.ITEM_TYPE_TOOL:
                with contextlib.suppress(Exception):
                    entry["tcp_xyzrxyz"] = _pose_to_list(it.PoseTool())
            elif itype == robolink.ITEM_TYPE_TARGET:
                with contextlib.suppress(Exception):
                    entry["is_joint_target"] = bool(it.isJointTarget())
                with contextlib.suppress(Exception):
                    entry["joints"] = _mat_to_float_list(it.Joints())
                with contextlib.suppress(Exception):
                    t_robot = it.getLink(robolink.ITEM_TYPE_ROBOT)
                    if t_robot.Valid() and str(t_robot.item) in id_to_ref:
                        entry["robot_ref"] = id_to_ref[str(t_robot.item)]

            src = _infer_source_for_item(iid, it.Name(), itype, known_sources, catalog_by_name, lib_dir)
            if src is not None:
                entry["source"] = src
                with_source += 1
            elif itype in {robolink.ITEM_TYPE_ROBOT, robolink.ITEM_TYPE_OBJECT}:
                without_source += 1

            exported_items.append(entry)

        manifest = {
            "schema_version": 1,
            "station_name": station.Name(),
            "robodk_version": rdk.Version(),
            "simulation_speed": float(rdk.SimulationSpeed()),
            "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "items": exported_items,
            "programs": exported_programs,
        }
        tmp_path = out_path.with_name(out_path.name + ".tmp")
        tmp_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, out_path)

        return {
            "exported": True,
            "file_path": str(out_path),
            "station_name": station.Name(),
            "item_count": len(exported_items),
            "program_count": len(exported_programs),
            "robot_count": robot_count,
            "items_with_source": with_source,
            "items_without_source": without_source,
        }

    return _run_rdk(_op, retry_on_disconnect=True)


@mcp.tool()
def import_scene_json(
    file_path: str,
    new_station_name: str | None = None,
) -> dict[str, Any]:
    """Rebuild a RoboDK scene from an external JSON manifest exported by export_scene_json().

    Works on RoboDK Free licenses with unlimited robots by recreating frames, downloading/loading
    robots/tools/objects from their recorded sources, restoring poses/joints, and rebuilding programs.
    """
    _check_raw_path_safety(file_path)

    def _read_manifest(rdk: robolink.Robolink) -> tuple[Path, dict[str, Any]]:
        path = _validate_path(file_path, for_write=False, rdk=rdk)
        if not path.exists():
            raise FileNotFoundError(f"Scene JSON file not found: {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError(f"Invalid RoboDK scene manifest: {path}")
        return path, data

    src_path, manifest = _run_rdk(_read_manifest, retry_on_disconnect=True)

    # Pre-resolve / download online library assets outside the RoboDK RPC thread.
    resolved_files: dict[str, Path] = {}
    download_warnings: list[str] = []
    for entry in manifest.get("items") or []:
        if not isinstance(entry, dict):
            continue
        ref = str(entry.get("ref") or "")
        src = entry.get("source")
        if not ref or not isinstance(src, dict):
            continue
        local_raw = src.get("local_path")
        if isinstance(local_raw, str) and local_raw.strip():
            try:
                _check_raw_path_safety(local_raw)
                p = Path(local_raw).expanduser().resolve()
                if p.exists():
                    resolved_files[ref] = p
                    continue
            except Exception:
                pass
        online_key = src.get("online_filename") or src.get("online_id")
        if isinstance(online_key, str) and online_key.strip():
            try:
                _, dl_path, _ = online_library.download_model(online_key)
                resolved_files[ref] = dl_path
            except Exception as exc:
                download_warnings.append(f"{entry.get('name', ref)}: {exc}")

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        with _render_suspended(rdk):
            if new_station_name is not None:
                st_name = new_station_name.strip() or str(manifest.get("station_name") or "Imported Station")
                station = rdk.AddStation(st_name)
                rdk.setActiveStation(station)
            else:
                station = rdk.ActiveStation()

            ref_to_item: dict[str, robolink.Item] = {"root": station}
            name_to_target: dict[str, robolink.Item] = {}
            created_count = 0
            robot_count = 0
            skipped: list[str] = list(download_warnings)

            for entry in manifest.get("items") or []:
                if not isinstance(entry, dict):
                    continue
                ref = str(entry.get("ref") or "")
                name = str(entry.get("name") or "Item")
                tname = str(entry.get("type") or "")
                parent_ref = str(entry.get("parent_ref") or "root")
                parent = ref_to_item.get(parent_ref, station)
                created: robolink.Item | None = None

                if tname == "frame":
                    created = rdk.AddFrame(name, parent)
                    if entry.get("pose_local_xyzrxyz"):
                        created.setPose(_list_to_pose(entry["pose_local_xyzrxyz"]))

                elif tname in {"robot", "object", "tool"}:
                    asset_path = resolved_files.get(ref)
                    if asset_path is not None:
                        validated_asset = _validate_path(str(asset_path), for_write=False, rdk=rdk)
                        created = rdk.AddFile(str(validated_asset), parent)
                        if created.Valid():
                            created.setName(name)
                            if tname == "robot":
                                robot_count += 1
                                if entry.get("joints"):
                                    created.setJoints([float(j) for j in entry["joints"]])
                                if entry.get("post_processor"):
                                    with contextlib.suppress(Exception):
                                        created.setParam("PostProcessor", str(entry["post_processor"]))
                            elif entry.get("pose_local_xyzrxyz"):
                                created.setPose(_list_to_pose(entry["pose_local_xyzrxyz"]))
                            if isinstance(entry.get("source"), dict):
                                _record_item_source(rdk, str(created.item), entry["source"])
                    elif tname == "tool" and parent.Valid() and parent.Type() == robolink.ITEM_TYPE_ROBOT:
                        tcp = _list_to_pose(entry["tcp_xyzrxyz"]) if entry.get("tcp_xyzrxyz") else robomath.eye(4)
                        created = parent.AddTool(tcp, name)
                    else:
                        skipped.append(f"Skipped {tname} '{name}' (no source file/catalog match)")

                elif tname == "target":
                    robot_ref = entry.get("robot_ref")
                    linked_robot = ref_to_item.get(str(robot_ref), 0) if robot_ref else 0
                    created = rdk.AddTarget(name, parent, linked_robot)
                    if entry.get("is_joint_target"):
                        created.setAsJointTarget()
                    else:
                        created.setAsCartesianTarget()
                    if entry.get("joints"):
                        created.setJoints([float(j) for j in entry["joints"]])
                    if entry.get("pose_local_xyzrxyz"):
                        created.setPose(_list_to_pose(entry["pose_local_xyzrxyz"]))
                    name_to_target[name] = created

                if created is not None and created.Valid():
                    if entry.get("visible") is False:
                        with contextlib.suppress(Exception):
                            created.setVisible(0)
                    if ref:
                        ref_to_item[ref] = created
                    created_count += 1

            prog_count = 0
            for p_entry in manifest.get("programs") or []:
                if not isinstance(p_entry, dict):
                    continue
                p_name = str(p_entry.get("name") or "Program")
                r_ref = p_entry.get("robot_ref")
                p_robot = ref_to_item.get(str(r_ref), 0) if r_ref else 0
                prog = rdk.AddProgram(p_name, p_robot)
                for ins in p_entry.get("instructions") or []:
                    if not isinstance(ins, dict):
                        continue
                    itype_str = str(ins.get("type") or "").strip().lower()
                    if itype_str in {"attach", "detach"}:
                        t_ref = ins.get("tool_ref")
                        t_item = ref_to_item.get(str(t_ref)) if t_ref else None
                        f_ref = ins.get("frame_ref")
                        f_item = ref_to_item.get(str(f_ref)) if f_ref else None
                        if t_item is not None and t_item.Valid():
                            _add_simulation_event_to_program(
                                prog,
                                event_type=itype_str,
                                tool=t_item,
                                frame=f_item,
                                attach_distance_mm=float(ins.get("attach_distance_mm", 200.0)),
                                name=ins.get("name"),
                            )
                        continue
                    if itype_str == "pause":
                        with contextlib.suppress(Exception):
                            prog.Pause(float(ins.get("ms", 500.0)))
                        continue
                    tgt = name_to_target.get(str(ins.get("target_name") or ""))
                    if tgt is None or not tgt.Valid():
                        continue
                    if itype_str == "movel" or str(ins.get("move_type") or "MoveJ").lower() == "movel":
                        prog.MoveL(tgt)
                    else:
                        prog.MoveJ(tgt)
                prog_count += 1

            sim_speed = manifest.get("simulation_speed")
            if isinstance(sim_speed, (int, float)) and sim_speed > 0:
                with contextlib.suppress(Exception):
                    rdk.setSimulationSpeed(float(sim_speed))

        return {
            "imported": True,
            "file_path": str(src_path),
            "station_id": str(station.item) if station.Valid() else None,
            "station_name": station.Name() if station.Valid() else None,
            "created_count": created_count,
            "robot_count": robot_count,
            "program_count": prog_count,
            "skipped": skipped,
        }

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def set_run_mode(
    mode: str,
    confirm_real_robot: bool = False,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Set RoboDK run mode: simulate, quickvalidate, make_robotprog, or hardware modes (4/5/6).

    Switching to any hardware mode (make_robotprog_and_upload=4,
    make_robotprog_and_start=5, run_robot=6) is blocked unless
    ROBODK_ALLOW_REAL_ROBOT=true is set AND confirm_real_robot=True is passed.
    """
    key = mode.strip().lower()
    if key not in RUNMODE_MAP:
        raise ValueError(f"Unknown mode '{mode}'. Valid: {', '.join(RUNMODE_MAP)}")
    mode_id = RUNMODE_MAP[key]
    if mode_id in HARDWARE_RUNMODES:
        if not ALLOW_REAL_ROBOT:
            raise PermissionError(
                f"Blocked: ROBODK_ALLOW_REAL_ROBOT is false. Enable it explicitly in "
                f"mcp_config.json to allow hardware run mode '{key}' ({mode_id})."
            )
        if not confirm_real_robot:
            raise PermissionError(
                f"Blocked: confirm_real_robot=True is required to enter hardware run mode '{key}' ({mode_id})."
            )

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        rdk.setRunMode(mode_id)
        current = rdk.RunMode()
        return {"run_mode": RUNMODE_NAMES.get(current, str(current))}

    return _run_rdk(_op, retry_on_disconnect=False)


# ---------------------------------------------------------------------------
# 2. Inspection, Library Search & Visual Snapshot
# ---------------------------------------------------------------------------


@mcp.tool()
def list_items(item_type: str | None = None, include_hierarchy: bool = True) -> dict[str, Any]:
    """List items in the active RoboDK station, optionally filtered by type.

    Args:
        item_type: Optional filter (robot, frame, tool, target, object, program,
            python, machining, curve, camera, folder, station).
        include_hierarchy: Include parent and child item names.
    """
    itype = _parse_item_type(item_type)

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        items = rdk.ItemList(itype) if itype is not None else rdk.ItemList()
        result = []
        for it in items:
            entry: dict[str, Any] = {
                "item_id": str(it.item),
                "name": it.Name(),
                "type": ITEM_TYPE_NAMES.get(it.Type(), f"type_{it.Type()}"),
                "visible": bool(it.Visible()),
            }
            if include_hierarchy:
                parent = it.Parent()
                entry["parent"] = parent.Name() if parent.Valid() else None
                entry["children"] = [c.Name() for c in it.Childs()]
            result.append(entry)
        station = rdk.ActiveStation()
        return {
            "station_id": str(station.item) if station.Valid() else None,
            "station": station.Name() if station.Valid() else None,
            "filter": item_type,
            "count": len(result),
            "items": result,
        }

    return _run_rdk(_op, retry_on_disconnect=True)


@mcp.tool()
def get_item_details(
    item_name: str | None = None,
    item_type: str | None = None,
    item_id: str | None = None,
) -> dict[str, Any]:
    """Inspect full details of a RoboDK item (ID, poses, bounding boxes, hierarchy, joints/limits)."""
    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        item = _get_item(rdk, item_name, item_type, item_id=item_id)
        itype = item.Type()
        parent = item.Parent()
        info: dict[str, Any] = {
            "item_id": str(item.item),
            "name": item.Name(),
            "type": ITEM_TYPE_NAMES.get(itype, f"type_{itype}"),
            "visible": bool(item.Visible()),
            "parent": parent.Name() if parent.Valid() else None,
            "children": [c.Name() for c in item.Childs()],
        }

        if itype in POSE_ITEM_TYPES:
            info["pose_local_xyzrxyz"] = _pose_to_list(item.Pose())
            info["pose_abs_xyzrxyz"] = _pose_to_list(item.PoseAbs())

        if itype in BBOX_ITEM_TYPES:
            info["bounding_box_world"] = _safe_bbox(item, relative=False)
            info["bounding_box_local"] = _safe_bbox(item, relative=True)

        if itype == robolink.ITEM_TYPE_ROBOT:
            lower, upper, _ = item.JointLimits()
            info["joints"] = _mat_to_float_list(item.Joints())
            info["joints_home"] = _mat_to_float_list(item.JointsHome())
            info["joint_limits_lower"] = _mat_to_float_list(lower)
            info["joint_limits_upper"] = _mat_to_float_list(upper)
            info["pose_tool_xyzrxyz"] = _pose_to_list(item.PoseTool())
            info["pose_frame_xyzrxyz"] = _pose_to_list(item.PoseFrame())
            info["post_processor"] = item.setParam("PostProcessor")

        elif itype == robolink.ITEM_TYPE_TARGET:
            info["is_joint_target"] = bool(item.isJointTarget())
            info["joints"] = _mat_to_float_list(item.Joints())

        elif itype == robolink.ITEM_TYPE_PROGRAM:
            info["instruction_count"] = int(item.InstructionCount())

        return info

    return _run_rdk(_op, retry_on_disconnect=True)


@mcp.tool()
def get_active_context(max_chars: int = MAX_CONTEXT_CHARS) -> dict[str, Any]:
    """Return a sanitized, bounded spatial context snapshot of the active station and selection.

    Wraps station metadata inside untrusted-data delimiters (<= 2800 chars), strips control
    characters, truncates names to 120 chars, and never exposes Notes or Python script bodies.
    """
    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        station = rdk.ActiveStation()
        station_id = str(station.item) if station.Valid() else ""
        station_name = _sanitize_name(station.Name()) if station.Valid() else ""
        mode = rdk.RunMode()
        run_mode = RUNMODE_NAMES.get(mode, str(mode))

        all_items = rdk.ItemList()
        counts_by_type: dict[str, int] = {}
        for it in all_items:
            tname = ITEM_TYPE_NAMES.get(it.Type(), f"type_{it.Type()}")
            counts_by_type[tname] = counts_by_type.get(tname, 0) + 1

        selected_items: list[dict[str, Any]] = []
        for it in rdk.Selection():
            if not it.Valid():
                continue
            itype = it.Type()
            parent = it.Parent()
            entry: dict[str, Any] = {
                "item_id": str(it.item),
                "name": _sanitize_name(it.Name()),
                "type": ITEM_TYPE_NAMES.get(itype, f"type_{itype}"),
                "parent": _sanitize_name(parent.Name()) if parent.Valid() else None,
                "pose_abs_xyzrxyz": _pose_to_list(it.PoseAbs()) if itype in POSE_ITEM_TYPES else None,
            }
            if itype in BBOX_ITEM_TYPES:
                bbox = _safe_bbox(it, relative=False)
                if bbox is not None:
                    entry["bounding_box_world"] = bbox
            if itype in {robolink.ITEM_TYPE_ROBOT, robolink.ITEM_TYPE_TARGET}:
                entry["joints"] = _mat_to_float_list(it.Joints())
            selected_items.append(entry)

        top_children = station.Childs() if station.Valid() else []
        if not top_children and all_items:
            top_children = [
                it for it in all_items
                if not it.Parent().Valid() or it.Parent().item == station.item
            ]
        tree_skeleton = [
            {
                "item_id": str(c.item),
                "name": _sanitize_name(c.Name()),
                "type": ITEM_TYPE_NAMES.get(c.Type(), f"type_{c.Type()}"),
            }
            for c in top_children
            if c.Valid()
        ]

        payload = {
            "station_id": station_id,
            "station_name": station_name,
            "run_mode": run_mode,
            "selected_items": selected_items,
            "counts_by_type": counts_by_type,
            "tree_skeleton": tree_skeleton,
        }
        envelope, truncated = _format_context_envelope(payload, max_chars)
        return {
            **payload,
            "truncated": truncated,
            "context_envelope": envelope,
        }

    return _run_rdk(_op, retry_on_disconnect=True)


@mcp.tool()
def list_library_files(query: str = "", extension: str = "", limit: int = 30) -> dict[str, Any]:
    """Search RoboDK's local Library directory for robots (.robot), tools (.tool), objects, or stations."""
    if _worker._rdk is not None or _is_robodk_listening():
        lib_dir = _run_rdk(_get_library_path, retry_on_disconnect=True)
    else:
        lib_dir = Path(r"C:\RoboDK\Library")
    if not lib_dir.exists():
        raise FileNotFoundError(f"RoboDK library directory not found: {lib_dir}")

    q = query.strip().lower()
    ext = extension.strip().lower()
    if ext and not ext.startswith("."):
        ext = f".{ext}"

    matches: list[str] = []
    for p in sorted(lib_dir.rglob("*")):
        if not p.is_file():
            continue
        if ext and p.suffix.lower() != ext:
            continue
        rel = str(p.relative_to(lib_dir)).replace("\\", "/")
        if q and q not in rel.lower():
            continue
        matches.append(rel)
        if len(matches) >= max(1, min(limit, 200)):
            break

    return {
        "library_dir": str(lib_dir),
        "query": query,
        "extension": ext,
        "count": len(matches),
        "files": matches,
    }


@mcp.tool()
def search_online_library(
    query: str = "",
    brand: str = "",
    model_type: str = "",
    subtype: str = "",
    min_reach_mm: float | None = None,
    max_reach_mm: float | None = None,
    min_payload_kg: float | None = None,
    max_payload_kg: float | None = None,
    dof: int | None = None,
    application: str = "",
    limit: int = 20,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Search RoboDK's official online library (1,800+ robots, external axes, tools/grippers).

    Uses a 24-hour local cache of the official RoboDK catalog so filtering by brand,
    type, DOF, reach (mm), payload (kg), or application executes in milliseconds.

    Args:
        query: Free-text keywords (e.g. 'UR10e', 'KUKA KR 10', 'Robotiq gripper').
        brand: Manufacturer filter (e.g. 'ABB', 'KUKA', 'Universal Robots', 'FANUC').
        model_type: 'robot', 'external_axis', or 'tool'.
        subtype: Sub-category filter (e.g. '6 DOF', '7 DOF', 'SCARA', 'Delta', 'Gripper').
        min_reach_mm / max_reach_mm: Robot reach bounds in mm.
        min_payload_kg / max_payload_kg: Payload bounds in kg.
        dof: Exact axis / DOF count (e.g. 6, 7, 4).
        application: Application tag (e.g. 'Welding', 'Collaborative', 'Palletizing', 'Assembly').
        limit: Max results to return (1..100, default 20).
        force_refresh: Re-fetch the catalog index from cdn.robodk.com.
    """
    return online_library.search_catalog(
        query=query,
        brand=brand,
        model_type=model_type,
        subtype=subtype,
        min_reach_mm=min_reach_mm,
        max_reach_mm=max_reach_mm,
        min_payload_kg=min_payload_kg,
        max_payload_kg=max_payload_kg,
        dof=dof,
        application=application,
        limit=limit,
        force_refresh=force_refresh,
    )


@mcp.tool()
def load_online_library_model(
    model: str,
    parent_name: str | None = None,
    parent_id: str | None = None,
    pose_xyzrxyz: list[float] | None = None,
    expected_station_id: str | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Download a verified model from RoboDK's official online library CDN and load it into the active station.

    Downloads are cached locally under %LOCALAPPDATA%\\robodk_mcp_cache\\models so repeated
    loads are instantaneous. Only catalog-verified filenames from cdn.robodk.com are allowed.

    Args:
        model: Exact filename (e.g. 'UR10e.robot'), catalog id, or exact name from search_online_library().
        parent_name: Optional parent item name (e.g. a Frame, or a Robot when attaching a .tool).
        parent_id: Optional parent item_id.
        pose_xyzrxyz: Optional local pose [x_mm, y_mm, z_mm, rx_deg, ry_deg, rz_deg] applied after loading.
        expected_station_id: Optional station_id guard to prevent mutating the wrong station.
        force_refresh: Re-download the model even if cached locally.
    """
    pose_mat = _list_to_pose(pose_xyzrxyz) if pose_xyzrxyz is not None else None
    entry, local_path, cache_hit = online_library.download_model(model, force_refresh=force_refresh)

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        has_explicit_parent = bool(parent_name or parent_id)
        parent = _get_item(rdk, parent_name, item_id=parent_id) if has_explicit_parent else 0
        with _render_suspended(rdk):
            item = rdk.AddFile(str(local_path), parent)
            if not item.Valid():
                raise RuntimeError(f"RoboDK failed to load online library file: {local_path}")
            _record_item_source(
                rdk,
                str(item.item),
                {
                    "online_id": entry["id"],
                    "online_filename": entry["filename"],
                    "local_path": str(local_path),
                },
            )
            if pose_mat is not None:
                item_parent = item.Parent()
                if (
                    not has_explicit_parent
                    and item.Type() == robolink.ITEM_TYPE_ROBOT
                    and item_parent.Valid()
                    and item_parent.Type() == robolink.ITEM_TYPE_FRAME
                ):
                    item_parent.setPose(pose_mat)
                else:
                    item.setPose(pose_mat)

        out: dict[str, Any] = {
            "catalog_id": entry["id"],
            "catalog_name": entry["name"],
            "filename": entry["filename"],
            "model_type": entry["model_type"],
            "brand": entry["brand"],
            "reach_mm": entry["reach_mm"],
            "payload_kg": entry["payload_kg"],
            "local_path": str(local_path),
            "cache_hit": cache_hit,
            "item_id": str(item.item),
            "name": item.Name(),
            "type": ITEM_TYPE_NAMES.get(item.Type(), f"type_{item.Type()}"),
            "parent": item.Parent().Name() if item.Parent().Valid() else None,
        }
        if item.Type() in POSE_ITEM_TYPES:
            out["pose_abs_xyzrxyz"] = _pose_to_list(item.PoseAbs())
        if item.Type() in BBOX_ITEM_TYPES:
            bbox = _safe_bbox(item, relative=False)
            if bbox is not None:
                out["bounding_box_world"] = bbox
        return out

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def list_post_processors(query: str = "", limit: int = 40) -> dict[str, Any]:
    """Search available RoboDK post-processors in the local Posts directory."""
    posts_dir = Path(ROBODK_POSTS_DIR)
    if not posts_dir.exists():
        raise FileNotFoundError(f"RoboDK Posts directory not found: {posts_dir}")
    q = query.strip().lower()
    names: list[str] = []
    for p in sorted(posts_dir.glob("*.py")):
        if p.stem.startswith("_"):
            continue
        if q and q not in p.stem.lower():
            continue
        names.append(p.stem)
        if len(names) >= max(1, min(limit, 200)):
            break
    return {"posts_dir": str(posts_dir), "query": query, "count": len(names), "post_processors": names}


@mcp.tool()
def render_snapshot(
    output_path: str | None = None,
    camera_name: str | None = None,
    params: str = "",
    camera_id: str | None = None,
) -> Image:
    """Capture a PNG snapshot of the active RoboDK 3D viewport (or a named simulated camera).

    Args:
        output_path: Optional allowlisted file path to save the PNG. Uses an LRU-capped temp folder if omitted.
        camera_name: Optional Camera item name. Captures full 3D viewport when omitted.
        params: Optional camera params when camera_name/camera_id is set ('Color', 'Grayscale', 'Depth').
        camera_id: Optional Camera item_id.
    """
    if output_path is not None:
        _check_raw_path_safety(output_path)

    def _op(rdk: robolink.Robolink) -> Path:
        rdk.Render()

        if output_path is not None:
            out = _validate_path(output_path, for_write=True, rdk=rdk)
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp_dir: Path | None = None
        else:
            tmp_dir = Path(tempfile.gettempdir()).resolve() / "robodk_mcp_snapshots"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            out = tmp_dir / f"snapshot_{time.time_ns()}.png"

        if camera_name or camera_id:
            cam_item = _get_item(rdk, camera_name, "camera", item_id=camera_id)
            ok = rdk.Cam2D_Snapshot(str(out), cam_item, params)
            if not ok or not out.exists() or out.stat().st_size == 0:
                raise RuntimeError(
                    f"RoboDK Cam2D_Snapshot failed for camera '{cam_item.Name()}' (ok={ok}, path={out})."
                )
        else:
            status = rdk.Command("Snapshot", str(out))
            if status != "OK" or not out.exists() or out.stat().st_size == 0:
                raise RuntimeError(
                    f"RoboDK viewport Snapshot failed (status={status!r}, path={out}). "
                    "Ensure RoboDK window is open and visible (not -HIDDEN)."
                )

        if tmp_dir is not None:
            _prune_snapshot_cache(tmp_dir, max_files=MAX_SNAPSHOT_CACHE_FILES, keep=out)
        return out

    out_file = _run_rdk(_op, retry_on_disconnect=True)
    return Image(path=out_file)


# ---------------------------------------------------------------------------
# 3. Station Building & Scene Editing
# ---------------------------------------------------------------------------


@mcp.tool()
def add_file(
    file_path: str,
    parent_name: str | None = None,
    parent_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Load a robot (.robot), tool (.tool), CAD (.step/.stp/.stl/.igs/.obj), or .rdk file.

    Supports either an allowlisted absolute path or a safe path relative to RoboDK's Library
    directory (e.g. 'UR10e.robot' as returned by list_library_files).
    """
    stripped = _check_raw_path_safety(file_path)
    raw_path = Path(stripped).expanduser()
    if not raw_path.is_absolute() and ".." in raw_path.parts:
        raise PermissionError(f"Rejected relative path containing '..' traversal: '{file_path}'.")

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        candidate: Path | None = None
        if not raw_path.is_absolute():
            lib_root = _get_library_path(rdk).resolve()
            lib_candidate = (lib_root / raw_path).resolve()
            if lib_candidate.is_relative_to(lib_root) and lib_candidate.exists():
                candidate = _validate_path(str(lib_candidate), for_write=False, rdk=rdk)

        if candidate is None:
            candidate = _validate_path(stripped, for_write=False, rdk=rdk)
            if not candidate.exists():
                raise FileNotFoundError(
                    f"File not found: '{file_path}' (also checked RoboDK Library)."
                )

        parent = _get_item(rdk, parent_name, item_id=parent_id) if (parent_name or parent_id) else 0
        item = rdk.AddFile(str(candidate), parent)
        if not item.Valid():
            raise RuntimeError(f"RoboDK failed to load file: {candidate}")
        _record_item_source(rdk, str(item.item), {"local_path": str(candidate)})
        rdk.Render()
        return {
            "loaded": str(candidate),
            "item_id": str(item.item),
            "name": item.Name(),
            "type": ITEM_TYPE_NAMES.get(item.Type(), f"type_{item.Type()}"),
            "parent": item.Parent().Name() if item.Parent().Valid() else None,
        }

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def add_frame(
    name: str,
    pose_xyzrxyz: list[float] | None = None,
    parent_name: str | None = None,
    parent_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Add a reference coordinate frame to the active station."""
    pose_mat = _list_to_pose(pose_xyzrxyz) if pose_xyzrxyz is not None else None

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        with _render_suspended(rdk):
            parent = _get_item(rdk, parent_name, item_id=parent_id) if (parent_name or parent_id) else 0
            frame = rdk.AddFrame(name, parent)
            if pose_mat is not None:
                frame.setPose(pose_mat)
        return {
            "item_id": str(frame.item),
            "name": frame.Name(),
            "parent": frame.Parent().Name() if frame.Parent().Valid() else None,
            "pose_local_xyzrxyz": _pose_to_list(frame.Pose()),
            "pose_abs_xyzrxyz": _pose_to_list(frame.PoseAbs()),
        }

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def add_tool(
    name: str,
    robot_name: str | None = None,
    tcp_xyzrxyz: list[float] | None = None,
    robot_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Create a TCP tool attached to a robot flange."""
    tcp_pose = _list_to_pose(tcp_xyzrxyz) if tcp_xyzrxyz is not None else robomath.eye(4)

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        robot = _get_item(rdk, robot_name, "robot", item_id=robot_id)
        tool = robot.AddTool(tcp_pose, name)
        rdk.Render()
        return {
            "item_id": str(tool.item),
            "name": tool.Name(),
            "robot": robot.Name(),
            "tcp_xyzrxyz": _pose_to_list(tool.PoseTool()),
        }

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def add_target(
    name: str,
    robot_name: str | None = None,
    frame_name: str | None = None,
    pose_xyzrxyz: list[float] | None = None,
    joints: list[float] | None = None,
    is_joint_target: bool = False,
    robot_id: str | None = None,
    frame_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Create a robot target (Cartesian or Joint) in the active station."""
    pose_mat = _list_to_pose(pose_xyzrxyz) if pose_xyzrxyz is not None else None
    joint_vals = [float(j) for j in joints] if joints is not None else None

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        with _render_suspended(rdk):
            frame = _get_item(rdk, frame_name, "frame", item_id=frame_id) if (frame_name or frame_id) else 0
            robot = _get_item(rdk, robot_name, "robot", item_id=robot_id) if (robot_name or robot_id) else 0
            target = rdk.AddTarget(name, frame, robot)
            if is_joint_target:
                target.setAsJointTarget()
            else:
                target.setAsCartesianTarget()
            if joint_vals is not None:
                target.setJoints(joint_vals)
            if pose_mat is not None:
                target.setPose(pose_mat)
        return {
            "item_id": str(target.item),
            "name": target.Name(),
            "parent": target.Parent().Name() if target.Parent().Valid() else None,
            "is_joint_target": bool(target.isJointTarget()),
            "pose_local_xyzrxyz": _pose_to_list(target.Pose()),
            "joints": _mat_to_float_list(target.Joints()),
        }

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def set_item_pose(
    item_name: str | None = None,
    pose_xyzrxyz: list[float] | None = None,
    absolute: bool = False,
    item_type: str | None = None,
    item_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Set the local or absolute pose [x_mm, y_mm, z_mm, rx, ry, rz] of any item."""
    if pose_xyzrxyz is None:
        raise ValueError("pose_xyzrxyz is required.")
    mat = _list_to_pose(pose_xyzrxyz)

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        item = _get_item(rdk, item_name, item_type, item_id=item_id)
        if absolute:
            item.setPoseAbs(mat)
        else:
            item.setPose(mat)
        rdk.Render()
        return {
            "item_id": str(item.item),
            "name": item.Name(),
            "pose_local_xyzrxyz": _pose_to_list(item.Pose()),
            "pose_abs_xyzrxyz": _pose_to_list(item.PoseAbs()),
        }

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def reparent_item(
    item_name: str | None = None,
    new_parent_name: str | None = None,
    keep_world_pose: bool = True,
    item_type: str | None = None,
    item_id: str | None = None,
    new_parent_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Move an item under a new parent in the station tree."""
    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        item = _get_item(rdk, item_name, item_type, item_id=item_id)
        parent = _get_item(rdk, new_parent_name, item_id=new_parent_id)
        if keep_world_pose:
            item.setParentStatic(parent)
        else:
            item.setParent(parent)
        rdk.Render()
        return {
            "item_id": str(item.item),
            "name": item.Name(),
            "new_parent": item.Parent().Name() if item.Parent().Valid() else None,
            "pose_local_xyzrxyz": _pose_to_list(item.Pose()),
            "pose_abs_xyzrxyz": _pose_to_list(item.PoseAbs()),
        }

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def configure_item(
    item_name: str | None = None,
    new_name: str | None = None,
    visible: bool | None = None,
    visible_frame: bool | None = None,
    item_type: str | None = None,
    item_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Rename an item or toggle its 3D / coordinate-frame visibility."""
    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        item = _get_item(rdk, item_name, item_type, item_id=item_id)
        with _render_suspended(rdk):
            if new_name:
                item.setName(new_name)
            if visible is not None:
                if visible_frame is not None:
                    item.setVisible(int(visible), int(visible_frame))
                else:
                    item.setVisible(int(visible))
            elif visible_frame is not None:
                item.setVisible(int(item.Visible()), int(visible_frame))
        return {
            "item_id": str(item.item),
            "name": item.Name(),
            "visible": bool(item.Visible()),
        }

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def delete_item(
    item_name: str | None = None,
    item_type: str | None = None,
    item_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Delete an item from the active RoboDK station (never deletes the root station)."""
    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        item = _get_item(rdk, item_name, item_type, item_id=item_id)
        if item.Type() == robolink.ITEM_TYPE_STATION:
            raise ValueError("Refusing to delete the root station item via delete_item.")
        deleted_id = str(item.item)
        deleted_name = item.Name()
        item.Delete()
        rdk.Render()
        return {"item_id": deleted_id, "deleted": deleted_name}

    return _run_rdk(_op, retry_on_disconnect=False)


# ---------------------------------------------------------------------------
# 4. Kinematics, Collisions & Motion (Simulation-Only Guarded)
# ---------------------------------------------------------------------------


@mcp.tool()
def solve_kinematics(
    robot_name: str | None = None,
    mode: str = "ik",
    pose_xyzrxyz: list[float] | None = None,
    joints: list[float] | None = None,
    frame_name: str | None = None,
    tool_name: str | None = None,
    all_solutions: bool = False,
    poses_xyzrxyz: list[list[float]] | None = None,
    robot_id: str | None = None,
    frame_id: str | None = None,
    tool_id: str | None = None,
) -> dict[str, Any]:
    """Solve forward kinematics (fk) or inverse kinematics (ik, single or batch) without moving the robot.

    When frame_name or frame_id is provided, computes the frame reference relative to the
    robot base via robot.PoseAbs().inv() * frame.PoseAbs() (handling arbitrarily nested frames).
    """
    m = mode.strip().lower()
    if m not in {"fk", "ik"}:
        raise ValueError("mode must be 'ik' or 'fk'.")
    if m == "fk" and joints is None:
        raise ValueError("joints is required when mode='fk'.")
    if m == "ik":
        if poses_xyzrxyz is not None:
            if len(poses_xyzrxyz) == 0:
                raise ValueError("poses_xyzrxyz must not be empty.")
            if len(poses_xyzrxyz) > MAX_BATCH_IK_POSES:
                raise ValueError(f"poses_xyzrxyz supports at most {MAX_BATCH_IK_POSES} poses per call.")
            batch_mats = [_list_to_pose(p) for p in poses_xyzrxyz]
        elif pose_xyzrxyz is not None:
            single_mat = _list_to_pose(pose_xyzrxyz)
            batch_mats = None
        else:
            raise ValueError("pose_xyzrxyz or poses_xyzrxyz is required when mode='ik'.")

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        robot = _get_item(rdk, robot_name, "robot", item_id=robot_id)
        if frame_name or frame_id:
            frame = _get_item(rdk, frame_name, "frame", item_id=frame_id)
            ref = robot.PoseAbs().inv() * frame.PoseAbs()
        else:
            ref = None
        tool = (
            _get_item(rdk, tool_name, "tool", item_id=tool_id).PoseTool()
            if (tool_name or tool_id)
            else None
        )

        if m == "fk":
            j_vec = [float(j) for j in joints]  # type: ignore[union-attr]
            pose = robot.SolveFK(j_vec, tool=tool, reference=ref)
            return {
                "robot": robot.Name(),
                "mode": "fk",
                "joints": j_vec,
                "pose_xyzrxyz": _pose_to_list(pose),
            }

        n_dofs = len(robot.Joints().list())
        if batch_mats is not None:
            approx = [float(j) for j in joints] if joints is not None else robot.Joints()
            results: list[dict[str, Any]] = []
            for raw_p, pose in zip(poses_xyzrxyz, batch_mats):  # type: ignore[arg-type]
                if all_solutions:
                    sols_mat = robot.SolveIK_All(pose, tool=tool, reference=ref)
                    cols = sols_mat.size(1) if sols_mat else 0
                    sols = [
                        [round(float(v), 4) for v in sols_mat[:, c].list()]
                        for c in range(cols)
                    ]
                    results.append(
                        {
                            "pose_xyzrxyz": [float(v) for v in raw_p],
                            "reachable": len(sols) > 0,
                            "joints": sols[0] if sols else [],
                            "solutions": sols,
                        }
                    )
                else:
                    sol = robot.SolveIK(pose, joints_approx=approx, tool=tool, reference=ref)
                    sol_list = _mat_to_float_list(sol)
                    reachable = len(sol_list) >= n_dofs
                    results.append(
                        {
                            "pose_xyzrxyz": [float(v) for v in raw_p],
                            "reachable": reachable,
                            "joints": sol_list if reachable else [],
                        }
                    )
            return {
                "robot": robot.Name(),
                "mode": "ik_batch",
                "count": len(results),
                "reachable_count": sum(1 for r in results if r["reachable"]),
                "results": results,
            }

        if all_solutions:
            sols_mat = robot.SolveIK_All(single_mat, tool=tool, reference=ref)
            cols = sols_mat.size(1) if sols_mat else 0
            solutions = [
                [round(float(v), 4) for v in sols_mat[:, c].list()]
                for c in range(cols)
            ]
            return {
                "robot": robot.Name(),
                "mode": "ik_all",
                "reachable": len(solutions) > 0,
                "solution_count": len(solutions),
                "solutions": solutions,
            }

        approx = [float(j) for j in joints] if joints is not None else robot.Joints()
        sol = robot.SolveIK(single_mat, joints_approx=approx, tool=tool, reference=ref)
        sol_list = _mat_to_float_list(sol)
        reachable = len(sol_list) >= n_dofs
        return {
            "robot": robot.Name(),
            "mode": "ik",
            "reachable": reachable,
            "joints": sol_list if reachable else [],
        }

    return _run_rdk(_op, retry_on_disconnect=True)


@mcp.tool()
def check_collisions(enable_collision_checking: bool = True) -> dict[str, Any]:
    """Check active collisions in the RoboDK station and report colliding item pairs."""
    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        if enable_collision_checking:
            _set_collision_checking(rdk, True)
        enabled = _collision_checking_enabled(rdk)
        active_pairs = rdk.CollisionActivePairList()
        count = int(rdk.Collisions())
        pairs_raw = rdk.CollisionPairs()
        colliding_items = [it.Name() for it in rdk.CollisionItems()]
        pairs = []
        for entry in pairs_raw:
            it1, it2 = entry[0], entry[1]
            id1 = int(entry[2]) if len(entry) > 2 else 0
            id2 = int(entry[3]) if len(entry) > 3 else 0
            pairs.append(
                {
                    "item1": it1.Name() if it1.Valid() else str(it1),
                    "link1": id1,
                    "item2": it2.Name() if it2.Valid() else str(it2),
                    "link2": id2,
                }
            )
        return {
            "collision_checking_enabled": enabled,
            "active_pair_count": len(active_pairs),
            "collision_count": count,
            "has_collisions": count > 0,
            "colliding_items": colliding_items,
            "colliding_pairs": pairs,
        }

    return _run_rdk(_op, retry_on_disconnect=not enable_collision_checking)


@mcp.tool()
def set_robot_joints(
    robot_name: str | None = None,
    joints: list[float] | None = None,
    check_collisions_after: bool = True,
    robot_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Instantaneously set a simulated robot's joint angles (deg/mm)."""
    if joints is None:
        raise ValueError("joints is required.")
    joint_vals = [float(j) for j in joints]

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        _enforce_simulation_safety(rdk, "set_robot_joints")
        robot = _get_item(rdk, robot_name, "robot", item_id=robot_id)
        robot.setJoints(joint_vals)
        rdk.Render()
        enabled = _collision_checking_enabled(rdk)
        res: dict[str, Any] = {
            "item_id": str(robot.item),
            "robot": robot.Name(),
            "joints": _mat_to_float_list(robot.Joints()),
            "pose_xyzrxyz": _pose_to_list(robot.Pose()),
            "collision_checking_enabled": enabled,
        }
        if check_collisions_after:
            res["collision_count"] = int(rdk.Collisions())
        return res

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def move_robot(
    robot_name: str | None = None,
    move_type: str = "MoveJ",
    target_name: str | None = None,
    pose_xyzrxyz: list[float] | None = None,
    joints: list[float] | None = None,
    frame_name: str | None = None,
    tool_name: str | None = None,
    robot_id: str | None = None,
    target_id: str | None = None,
    frame_id: str | None = None,
    tool_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Move a robot in simulation using MoveJ or MoveL to a target, pose, or joint vector."""
    mt = move_type.strip().lower()
    if mt not in {"movej", "movel"}:
        raise ValueError("move_type must be 'MoveJ' or 'MoveL'.")
    if target_name is None and target_id is None and pose_xyzrxyz is None and joints is None:
        raise ValueError("Provide one of target_name/target_id, pose_xyzrxyz, or joints.")
    pose_mat = _list_to_pose(pose_xyzrxyz) if pose_xyzrxyz is not None else None
    joint_vals = [float(j) for j in joints] if joints is not None else None

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        _enforce_simulation_safety(rdk, "move_robot")
        robot = _get_item(rdk, robot_name, "robot", item_id=robot_id)
        if frame_name or frame_id:
            robot.setPoseFrame(_get_item(rdk, frame_name, "frame", item_id=frame_id))
        if tool_name or tool_id:
            robot.setPoseTool(_get_item(rdk, tool_name, "tool", item_id=tool_id))

        if target_name is not None or target_id is not None:
            dest: Any = _get_item(rdk, target_name, "target", item_id=target_id)
        elif pose_mat is not None:
            dest = pose_mat
        else:
            dest = joint_vals

        if mt == "movej":
            robot.MoveJ(dest)
        else:
            robot.MoveL(dest)

        rdk.Render()
        return {
            "item_id": str(robot.item),
            "robot": robot.Name(),
            "move_type": "MoveJ" if mt == "movej" else "MoveL",
            "joints": _mat_to_float_list(robot.Joints()),
            "pose_xyzrxyz": _pose_to_list(robot.Pose()),
            "collision_checking_enabled": _collision_checking_enabled(rdk),
            "collision_count": int(rdk.Collisions()),
        }

    return _run_rdk(_op, retry_on_disconnect=False)


# ---------------------------------------------------------------------------
# 5. Offline Programming, Simulation Events (Pick & Place) & Post-Processing
# ---------------------------------------------------------------------------


def _normalize_event_type(event_type: str) -> str:
    et = event_type.strip().lower()
    if et in {"attach", "attach_object", "pick"}:
        return "attach"
    if et in {"detach", "detach_object", "place", "drop"}:
        return "detach"
    raise ValueError(f"Unsupported event_type '{event_type}'. Use 'attach' or 'detach'.")


def _resolve_tool_for_event(
    rdk: robolink.Robolink,
    robot: robolink.Item | None,
    tool_name: str | None = None,
    tool_id: str | None = None,
    fallback_tool: robolink.Item | None = None,
) -> robolink.Item:
    if tool_name or tool_id:
        return _get_item(rdk, tool_name, "tool", item_id=tool_id)
    if fallback_tool is not None and fallback_tool.Valid():
        return fallback_tool
    if robot is not None and robot.Valid():
        for ch in robot.Childs():
            if ch.Valid() and ch.Type() == robolink.ITEM_TYPE_TOOL:
                return ch
    tools = rdk.ItemList(robolink.ITEM_TYPE_TOOL)
    if tools:
        return tools[0]
    raise ValueError("No tool found for Attach/Detach event. Pass tool_name or tool_id.")


def _add_simulation_event_to_program(
    prog: robolink.Item,
    event_type: str,
    tool: robolink.Item,
    frame: robolink.Item | None = None,
    attach_distance_mm: float = 200.0,
    name: str | None = None,
) -> dict[str, Any]:
    """Append a native RoboDK INS_TYPE_EVENT (Attach/Detach object) to a program."""
    et = _normalize_event_type(event_type)
    if not tool.Valid():
        raise ValueError("Valid tool item is required for Attach/Detach simulation event.")
    dist = max(0.0, float(attach_distance_mm))
    is_attach = et == "attach"
    default_name = f"Attach to {tool.Name()}" if is_attach else f"Detach from {tool.Name()}"
    event_name = (name or "").strip() or default_name
    frame_ptr = str(frame.item) if (not is_attach and frame is not None and frame.Valid()) else "0"
    payload = {
        "Type": getattr(robolink, "INS_TYPE_EVENT", 7),
        "Behavior": 0 if is_attach else 1,
        "Name": event_name,
        "ToolPtr": str(tool.item),
        "FramePtr": frame_ptr,
        "AttachDistance": dist,
        "AttachStrategy": 0,
        "ObjectList": "",
        "ParentList": "",
        "PoseList": "",
    }
    res = prog.setParam("Add", payload)
    if isinstance(res, str) and "illegal" in res.lower():
        raise RuntimeError(f"RoboDK rejected Simulation Event '{event_name}': {res}")
    return {
        "event_type": et,
        "name": event_name,
        "tool": tool.Name(),
        "frame": frame.Name() if (not is_attach and frame is not None and frame.Valid()) else None,
        "attach_distance_mm": dist,
    }


@mcp.tool()
def gripper_action(
    action: str,
    tool_name: str | None = None,
    object_name: str | None = None,
    frame_name: str | None = None,
    tolerance_mm: float = 200.0,
    tool_id: str | None = None,
    object_id: str | None = None,
    frame_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Immediately attach or detach an object on a tool in simulation (pick & place primitive).

    Args:
        action: 'attach' (pick) or 'detach' (place/drop).
        tool_name / tool_id: Gripper/tool item name or ID.
        object_name / object_id: Optional specific object to attach/detach; if omitted on attach,
            attaches the closest object within tolerance_mm via tool.AttachClosest().
        frame_name / frame_id: Optional destination reference frame when detaching (defaults to station root).
        tolerance_mm: Search radius in mm for AttachClosest() (default 200 mm).
        expected_station_id: Optional station_id guard.
    """
    act = _normalize_event_type(action)

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        _enforce_simulation_safety(rdk, "gripper_action")
        tool = _resolve_tool_for_event(rdk, None, tool_name=tool_name, tool_id=tool_id)

        if act == "attach":
            if object_name or object_id:
                obj = _get_item(rdk, object_name, "object", item_id=object_id)
                obj.setParentStatic(tool)
                attached = obj
            else:
                attached = tool.AttachClosest(tolerance_mm=float(tolerance_mm))
            rdk.Render()
            return {
                "action": "attach",
                "tool": tool.Name(),
                "tool_id": str(tool.item),
                "attached": bool(attached.Valid()),
                "object": attached.Name() if attached.Valid() else None,
                "object_id": str(attached.item) if attached.Valid() else None,
            }

        dest_frame = _get_item(rdk, frame_name, "frame", item_id=frame_id) if (frame_name or frame_id) else None
        if object_name or object_id:
            obj = _get_item(rdk, object_name, "object", item_id=object_id)
            obj.setParentStatic(dest_frame if dest_frame is not None else rdk.ActiveStation())
            detached_names = [obj.Name()]
        else:
            before_children = [c.Name() for c in tool.Childs() if c.Valid()]
            tool.DetachAll(dest_frame if dest_frame is not None else 0)
            detached_names = before_children
        rdk.Render()
        return {
            "action": "detach",
            "tool": tool.Name(),
            "tool_id": str(tool.item),
            "frame": dest_frame.Name() if (dest_frame is not None and dest_frame.Valid()) else None,
            "detached_objects": detached_names,
        }

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def add_program_event(
    event_type: str,
    program_name: str | None = None,
    tool_name: str | None = None,
    frame_name: str | None = None,
    attach_distance_mm: float = 200.0,
    event_name: str | None = None,
    insert_after_index: int | None = None,
    program_id: str | None = None,
    tool_id: str | None = None,
    frame_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Add a native RoboDK Simulation Event (Attach object / Detach object) instruction to an existing program.

    Uses RoboDK's native INS_TYPE_EVENT instruction (zero embedded Python scripts).

    Args:
        event_type: 'attach' (pick) or 'detach' (place).
        program_name / program_id: Target program item.
        tool_name / tool_id: Tool/gripper item (defaults to the program robot's first tool).
        frame_name / frame_id: Destination reference frame for 'detach' (defaults to station root).
        attach_distance_mm: Max distance in mm for 'attach' to grab the closest object (default 200).
        event_name: Optional custom label displayed in the program tree.
        insert_after_index: Optional 0-based instruction index after which to insert (default appends at end).
        expected_station_id: Optional station_id guard.
    """
    et = _normalize_event_type(event_type)

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        prog = _get_item(rdk, program_name, "program", item_id=program_id)
        prog_robot = prog.getLink(robolink.ITEM_TYPE_ROBOT)
        tool = _resolve_tool_for_event(rdk, prog_robot, tool_name=tool_name, tool_id=tool_id)
        frame = _get_item(rdk, frame_name, "frame", item_id=frame_id) if (frame_name or frame_id) else None

        with _render_suspended(rdk):
            if insert_after_index is not None:
                prog.InstructionSelect(int(insert_after_index))
            evt_info = _add_simulation_event_to_program(
                prog,
                event_type=et,
                tool=tool,
                frame=frame,
                attach_distance_mm=attach_distance_mm,
                name=event_name,
            )
            n_inst, path_time, path_length, valid_ratio, msg = prog.Update(robolink.COLLISION_OFF)

        return {
            "item_id": str(prog.item),
            "program": prog.Name(),
            **evt_info,
            "instruction_count": int(n_inst),
            "cycle_time_s": round(float(path_time), 3),
            "path_length_mm": round(float(path_length), 2),
            "valid": float(valid_ratio) >= 0.9999,
            "message": str(msg),
        }

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def create_program(
    program_name: str,
    robot_name: str | None = None,
    target_names: list[str] | None = None,
    instructions: list[dict[str, Any]] | None = None,
    move_type: str = "MoveJ",
    frame_name: str | None = None,
    tool_name: str | None = None,
    linear_speed_mm_s: float | None = None,
    joint_speed_deg_s: float | None = None,
    check_collisions: bool = True,
    robot_id: str | None = None,
    frame_id: str | None = None,
    tool_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Build a robot program with moves and native Simulation Events (Attach/Detach) and validate it.

    Provide either:
      - `target_names`: simple list of targets moved with `move_type` ('MoveJ' or 'MoveL'), OR
      - `instructions`: ordered list of step dicts for full pick & place programs, e.g.:
          {"type": "movej", "target": "T_ApproachPick"}
          {"type": "movel", "target": "T_Pick"}
          {"type": "attach", "tool": "GripperTCP", "attach_distance_mm": 200}
          {"type": "pause", "ms": 300}
          {"type": "movel", "target": "T_ApproachPick"}
          {"type": "movej", "target": "T_ApproachPlace"}
          {"type": "movel", "target": "T_Place"}
          {"type": "detach", "tool": "GripperTCP", "frame": "PlaceFrame"}
          {"type": "set_do", "io": "Gripper", "value": 1}
          {"type": "set_speed", "linear_mm_s": 100, "joint_deg_s": 50}
          {"type": "set_frame", "frame": "Table2"}
          {"type": "set_tool", "tool": "GripperTCP"}
          {"type": "call_program", "program": "GripperClose"}
    """
    if not target_names and not instructions:
        raise ValueError("Provide either target_names or instructions.")
    mt = move_type.strip().lower()
    if mt not in {"movej", "movel"}:
        raise ValueError("move_type must be 'MoveJ' or 'MoveL'.")

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        robot = _get_item(rdk, robot_name, "robot", item_id=robot_id)
        active_frame = _get_item(rdk, frame_name, "frame", item_id=frame_id) if (frame_name or frame_id) else None
        active_tool = _get_item(rdk, tool_name, "tool", item_id=tool_id) if (tool_name or tool_id) else None

        with _render_suspended(rdk):
            prog = rdk.AddProgram(program_name, robot)
            if active_frame is not None:
                prog.setPoseFrame(active_frame)
            if active_tool is not None:
                prog.setPoseTool(active_tool)
            if linear_speed_mm_s is not None or joint_speed_deg_s is not None:
                prog.setSpeed(
                    float(linear_speed_mm_s) if linear_speed_mm_s is not None else -1.0,
                    float(joint_speed_deg_s) if joint_speed_deg_s is not None else -1.0,
                )

            if instructions:
                for idx, step in enumerate(instructions):
                    if not isinstance(step, dict):
                        raise ValueError(f"Instruction #{idx} must be a dict.")
                    stype = str(step.get("type") or "").strip().lower()
                    if stype in {"movej", "movel"}:
                        tgt = _get_item(
                            rdk,
                            step.get("target") or step.get("target_name"),
                            "target",
                            item_id=step.get("target_id"),
                        )
                        if stype == "movej":
                            prog.MoveJ(tgt)
                        else:
                            prog.MoveL(tgt)
                    elif stype in {"attach", "attach_object", "pick", "detach", "detach_object", "place", "drop"}:
                        ev_tool = _resolve_tool_for_event(
                            rdk,
                            robot,
                            tool_name=step.get("tool") or step.get("tool_name"),
                            tool_id=step.get("tool_id"),
                            fallback_tool=active_tool,
                        )
                        ev_frame_name = step.get("frame") or step.get("frame_name")
                        ev_frame_id = step.get("frame_id")
                        ev_frame = (
                            _get_item(rdk, ev_frame_name, "frame", item_id=ev_frame_id)
                            if (ev_frame_name or ev_frame_id)
                            else None
                        )
                        _add_simulation_event_to_program(
                            prog,
                            event_type=stype,
                            tool=ev_tool,
                            frame=ev_frame,
                            attach_distance_mm=float(step.get("attach_distance_mm", 200.0)),
                            name=step.get("name"),
                        )
                    elif stype == "pause":
                        ms = float(step["ms"]) if "ms" in step else float(step.get("seconds", 0.5)) * 1000.0
                        prog.Pause(ms)
                    elif stype == "set_do":
                        if "io" not in step or "value" not in step:
                            raise ValueError(f"Instruction #{idx} (set_do) requires 'io' and 'value'.")
                        prog.setDO(step["io"], step["value"])
                    elif stype == "set_speed":
                        prog.setSpeed(
                            float(step["linear_mm_s"]) if step.get("linear_mm_s") is not None else -1.0,
                            float(step["joint_deg_s"]) if step.get("joint_deg_s") is not None else -1.0,
                        )
                    elif stype == "set_frame":
                        active_frame = _get_item(
                            rdk,
                            step.get("frame") or step.get("frame_name"),
                            "frame",
                            item_id=step.get("frame_id"),
                        )
                        prog.setPoseFrame(active_frame)
                    elif stype == "set_tool":
                        active_tool = _get_item(
                            rdk,
                            step.get("tool") or step.get("tool_name"),
                            "tool",
                            item_id=step.get("tool_id"),
                        )
                        prog.setPoseTool(active_tool)
                    elif stype == "call_program":
                        subprog = _get_item(
                            rdk,
                            step.get("program") or step.get("program_name"),
                            "program",
                            item_id=step.get("program_id"),
                        )
                        if subprog.Type() == robolink.ITEM_TYPE_PROGRAM_PYTHON:
                            raise PermissionError(
                                f"Instruction #{idx} (call_program) cannot call Python script '{subprog.Name()}'."
                            )
                        prog.RunInstruction(subprog.Name(), robolink.INSTRUCTION_CALL_PROGRAM)
                    else:
                        raise ValueError(
                            f"Unsupported instruction type '{stype}' at index {idx}. "
                            "Supported: movej, movel, attach, detach, pause, set_do, set_speed, set_frame, set_tool, call_program."
                        )
            else:
                targets = [_get_item(rdk, t, "target") for t in (target_names or [])]
                for tgt in targets:
                    if mt == "movej":
                        prog.MoveJ(tgt)
                    else:
                        prog.MoveL(tgt)

            flags = robolink.COLLISION_ON if check_collisions else robolink.COLLISION_OFF
            n_inst, path_time, path_length, valid_ratio, msg = prog.Update(flags)

        return {
            "item_id": str(prog.item),
            "program": prog.Name(),
            "robot": robot.Name(),
            "instruction_count": int(n_inst),
            "cycle_time_s": round(float(path_time), 3),
            "path_length_mm": round(float(path_length), 2),
            "valid_ratio": round(float(valid_ratio), 4),
            "valid": float(valid_ratio) >= 0.9999,
            "message": str(msg),
        }

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def run_program(
    program_name: str | None = None,
    simulation_speed: float | None = None,
    wait: bool = True,
    allow_embedded_python: bool = False,
    program_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Run a robot program in simulation after inspecting instructions for embedded code.

    Refuses programs that contain INS_TYPE_CODE / RunCode or call ITEM_TYPE_PROGRAM_PYTHON
    items unless allow_embedded_python=True is explicitly provided.
    """
    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        _enforce_simulation_safety(rdk, "run_program")
        prog = _get_item(rdk, program_name, "program", item_id=program_id)

        findings = _inspect_program_for_embedded_code(rdk, prog)
        if findings and not allow_embedded_python:
            raise PermissionError(
                "Blocked 'run_program': program contains embedded code / Python execution "
                f"({'; '.join(findings)}). Pass allow_embedded_python=True explicitly to allow."
            )

        if simulation_speed is not None:
            rdk.setSimulationSpeed(float(simulation_speed))
        status = int(prog.RunProgram())
        if wait:
            prog.WaitFinished()
        return {
            "item_id": str(prog.item),
            "program": prog.Name(),
            "run_status": status,
            "waited": wait,
            "collision_checking_enabled": _collision_checking_enabled(rdk),
            "collision_count": int(rdk.Collisions()),
        }

    return _run_rdk(_op, retry_on_disconnect=False)


@mcp.tool()
def generate_program(
    program_name: str | None = None,
    output_folder: str = "",
    post_processor: str | None = None,
    preview_lines: int = 80,
    program_id: str | None = None,
    expected_station_id: str | None = None,
) -> dict[str, Any]:
    """Generate controller code for a RoboDK program using a post-processor (MakeProgram).

    Args:
        program_name: Name of the Program item in the station.
        output_folder: Allowlisted target directory for generated files (defaults to a temp folder).
        post_processor: Optional post-processor stem name without .py (e.g. 'KUKA_KRC4', 'ABB_RAPID_IRC5').
        preview_lines: Max lines of generated code to include in the response preview.
        program_id: Optional Program item_id.
        expected_station_id: Optional active station ID guard.
    """
    if output_folder:
        _check_raw_path_safety(output_folder)

    def _op(rdk: robolink.Robolink) -> dict[str, Any]:
        _verify_expected_station(rdk, expected_station_id)
        _enforce_simulation_safety(rdk, "generate_program")
        prog = _get_item(rdk, program_name, "program", item_id=program_id)

        out_dir = (
            _validate_path(output_folder, for_write=True, rdk=rdk)
            if output_folder
            else (Path(tempfile.gettempdir()).resolve() / "robodk_mcp_programs")
        )
        out_dir.mkdir(parents=True, exist_ok=True)
        before_files = {p.resolve() for p in out_dir.glob("*") if p.is_file()}
        before_mtimes = {p: p.stat().st_mtime for p in before_files}

        if post_processor:
            robots = rdk.ItemList(robolink.ITEM_TYPE_ROBOT)
            prog_robot = prog.getLink(robolink.ITEM_TYPE_ROBOT)
            target_robot = prog_robot if prog_robot.Valid() else (robots[0] if robots else None)
            if target_robot is None or not target_robot.Valid():
                raise ValueError("No robot found to assign post_processor.")
            target_robot.setParam("PostProcessor", post_processor.removesuffix(".py"))

        result = prog.MakeProgram(str(out_dir))
        success = bool(result[0]) if isinstance(result, tuple) else bool(result)
        error_msg = str(result[1]) if isinstance(result, tuple) and len(result) > 1 else ""

        generated: list[Path] = []
        for p in sorted(out_dir.glob("*")):
            if not p.is_file():
                continue
            rp = p.resolve()
            if rp not in before_files or rp.stat().st_mtime > before_mtimes.get(rp, 0):
                generated.append(rp)

        previews: dict[str, str] = {}
        for g in generated[:3]:
            with contextlib.suppress(OSError):
                lines = g.read_text(encoding="utf-8", errors="replace").splitlines()
                previews[g.name] = "\n".join(lines[: max(1, preview_lines)])

        return {
            "item_id": str(prog.item),
            "program": prog.Name(),
            "post_processor": post_processor,
            "success": success,
            "error": error_msg,
            "output_folder": str(out_dir),
            "generated_files": [str(g) for g in generated],
            "preview": previews,
        }

    return _run_rdk(_op, retry_on_disconnect=False)


if __name__ == "__main__":
    # fastmcp 4.2.6 / mcp.server.stdio claims fd 1 via os.dup(1) for the JSON-RPC
    # wire and diverts fd 1 (and Win32 STD_OUTPUT_HANDLE) to stderr when
    # sys.stdout is backed by fd 1. Flush buffered output before starting transport.
    sys.stdout.flush()
    sys.stderr.flush()
    mcp.run(transport="stdio", show_banner=False)
