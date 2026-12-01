"""Warm QProcess NDJSON JSON-RPC 2.0 client for Antigravity ACP."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from typing import Any, Callable, Optional

from PySide6 import QtCore

import _undo_manager as undo_mgr
import _win32_utils as win32_utils


MODEL_ALIASES: dict[str, str] = {
    "flash": "gemini-4-hydrogen",
    "pro": "gemini-4-neon",
}

SAFE_AUTO_APPROVE_ROBODK_TOOLS: frozenset[str] = frozenset(
    {
        "station_status",
        "start_robodk",
        "new_station",
        "open_station",
        "save_station",
        "export_scene_json",
        "import_scene_json",
        "list_items",
        "get_item_details",
        "get_active_context",
        "list_library_files",
        "search_online_library",
        "load_online_library_model",
        "list_post_processors",
        "render_snapshot",
        "add_file",
        "add_frame",
        "add_tool",
        "add_target",
        "set_item_pose",
        "reparent_item",
        "configure_item",
        "delete_item",
        "solve_kinematics",
        "check_collisions",
        "set_robot_joints",
        "move_robot",
        "gripper_action",
        "create_program",
        "add_program_event",
        "run_program",
        "generate_program",
    }
)

ALWAYS_PROMPT_TOOLS: frozenset[str] = frozenset(
    {
        "set_run_mode",
        "delete_file",
        "remove_file",
        "empty_trash",
        "delete_doc",
    }
)

_SHELL_TOOLS: frozenset[str] = frozenset(
    {
        "run_command",
        "bash",
        "powershell",
        "terminal",
        "execute_command",
        "shell",
    }
)

_SAFE_SHELL_PREFIXES: tuple[str, ...] = (
    "python ",
    "python.exe ",
    "py ",
    "pytest",
    "git status",
    "git diff",
    "git log",
    "git branch",
    "dir",
    "ls",
    "get-childitem",
    "get-process",
    "netstat",
    "where ",
    "which ",
    "echo ",
)

_SENSITIVE_TEXT_TOKENS: tuple[str, ...] = (
    "id_rsa",
    ".pem",
    ".key",
    "oauth_creds",
    "google_accounts",
    "run_robot",
    "robodk_allow_real_robot",
    "allow_embedded_python",
    "make_robotprog_and_upload",
    "make_robotprog_and_start",
    "posts\\",
    "posts/",
    "robodk\\bin",
    "robodk/bin",
    "robodk\\addins",
    "robodk/addins",
    "programs\\startup",
    "push --force",
    "git push",
    "reset --hard",
    "git clean",
    "rm -rf",
    "remove-item",
    "del /",
    "rmdir",
    "format ",
    "executionpolicy bypass",
    "stop-process",
    "taskkill",
    "shutdown",
    "curl | sh",
    "irm ",
    "iex",
    "gh repo",
    "empty-trash",
)

_ENV_SECRET_RE = re.compile(r"(?:^|[\\/\"'\s])\.env(?:\.(?!example\b|sample\b|template\b)[a-z0-9_-]+)?(?=$|[\"'\s,}\]])")
_DANGEROUS_SHELL_OP_RE = re.compile(r"[|&;>`]|\$\(")

_BOLD_HEADING_RE = re.compile(r"^\s*(?:[-*•]\s+|\d+\.\s+)?\*\*([^\*\n]{4,120})\*\*\s*:?\s*$")
_MD_HEADING_RE = re.compile(r"^\s*#{1,4}\s+([^\n]{4,120})\s*$")
_INLINE_BOLD_RE = re.compile(r"\*\*([^\*\n]{4,110})\*\*")


def extract_major_thinking_steps(raw_thought: str, max_steps: int = 8) -> list[str]:
    """Extract only concise major milestone headings from streamed thinking text."""
    text = (raw_thought or "").strip()
    if not text:
        return []

    steps: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        cleaned = re.sub(r"\s+", " ", candidate).strip(" :.-•*")
        if len(cleaned) < 4:
            return
        if len(cleaned) > 100:
            cleaned = cleaned[:97].rstrip() + "..."
        key = cleaned.lower()
        if key not in seen and len(steps) < max_steps:
            seen.add(key)
            steps.append(cleaned)

    for line in text.splitlines():
        m = _BOLD_HEADING_RE.match(line)
        if m:
            _add(m.group(1))
            continue
        m = _MD_HEADING_RE.match(line)
        if m:
            _add(m.group(1))

    if not steps:
        for m in _INLINE_BOLD_RE.finditer(text):
            _add(m.group(1))

    if not steps and len(text) >= 40:
        first_line = text.splitlines()[0].strip()
        first_sentence = re.split(r"(?<=[.!?])\s+", first_line, maxsplit=1)[0]
        _add(first_sentence)

    return steps


def _normalize_tool_name(raw_title: str) -> str:
    text = (raw_title or "").strip().lower()
    if "(" in text:
        text = text.split("(", 1)[0].strip()
    if " " in text:
        # Handle titles like "Call robodk_robodk-mcp/add_frame"
        text = text.split()[-1].strip()
    for sep in ("/", ":", "."):
        if sep in text:
            text = text.rsplit(sep, 1)[-1]
    for prefix in ("mcp_robodk_robodk-mcp_", "robodk_robodk-mcp_", "robodk-mcp_"):
        if text.startswith(prefix):
            text = text[len(prefix) :]
    return text.strip()


def _matches_any_tool(raw_title: str, norm_name: str, tool_set: frozenset[str]) -> bool:
    if norm_name in tool_set:
        return True
    low = (raw_title or "").lower()
    for tool in tool_set:
        if re.search(rf"(?:^|[^a-z0-9_]){re.escape(tool)}(?:[^a-z0-9_]|$)", low):
            return True
    return False


def select_allow_option_id(options: Any, *, prefer_always: bool = False) -> Optional[str]:
    """Select an 'allow' optionId from ACP session/request_permission options."""
    if not isinstance(options, list):
        return None
    preferred_kinds = (
        ("allow_always", "allow_once", "allow")
        if prefer_always
        else ("allow_once", "allow_always", "allow")
    )
    for wanted in preferred_kinds:
        for opt in options:
            if not isinstance(opt, dict):
                continue
            oid = str(opt.get("optionId") or opt.get("id") or "")
            kind = str(opt.get("kind") or "").lower()
            if oid and (kind == wanted or oid.lower() == wanted):
                return oid
    for opt in options:
        if not isinstance(opt, dict):
            continue
        oid = str(opt.get("optionId") or opt.get("id") or "")
        kind = str(opt.get("kind") or "").lower()
        name = str(opt.get("name") or opt.get("label") or "").lower()
        if oid and ("allow" in kind or "allow" in oid.lower() or "allow" in name):
            return oid
    return None


def _extract_shell_command(raw_input: Any) -> str:
    if isinstance(raw_input, dict):
        for k in ("CommandLine", "command", "cmd", "script", "input"):
            val = raw_input.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()
    elif isinstance(raw_input, str):
        return raw_input.strip()
    return ""


def _is_safe_readonly_shell(raw_input: Any) -> bool:
    cmd = _extract_shell_command(raw_input)
    if not cmd:
        return False
    if _DANGEROUS_SHELL_OP_RE.search(cmd):
        return False
    low = cmd.lower()
    if any(tok in low for tok in _SENSITIVE_TEXT_TOKENS) or _ENV_SECRET_RE.search(low):
        return False
    return any(low == p.strip() or low.startswith(p) for p in _SAFE_SHELL_PREFIXES)


def is_always_safe_robodk_tool(params: dict[str, Any]) -> bool:
    """Return True if this permission request targets a known safe simulation-only RoboDK tool."""
    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    raw_title = str(tool_call.get("title") or tool_call.get("name") or params.get("title") or "")
    norm = _normalize_tool_name(raw_title)
    return _matches_any_tool(raw_title, norm, SAFE_AUTO_APPROVE_ROBODK_TOOLS)


def should_auto_approve_permission(params: dict[str, Any], *, enabled: bool = True) -> bool:
    """Autonomous auto-review policy: approve normal workflow ops, prompt ONLY on critical ops.

    Prompts strictly for:
      - Real hardware robot control (`set_run_mode`, `run_robot`, upload/start modes)
      - Embedded Python execution (`allow_embedded_python`)
      - Secrets / protected directories (`.env`, private keys, `Posts/`, `RoboDK/bin`, `Addins/`)
      - Filesystem deletions (`delete_file`) and mutating/destructive shell commands
    """
    if not enabled:
        return False
    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    raw_title = str(tool_call.get("title") or tool_call.get("name") or params.get("title") or "")
    kind = str(tool_call.get("kind") or params.get("kind") or "").strip().lower()
    raw_input = tool_call.get("rawInput")

    try:
        serialized = (raw_title + " " + json.dumps(raw_input, ensure_ascii=False)).lower()
    except TypeError:
        serialized = (raw_title + " " + str(raw_input)).lower()

    if any(tok in serialized for tok in _SENSITIVE_TEXT_TOKENS) or _ENV_SECRET_RE.search(serialized):
        return False

    norm = _normalize_tool_name(raw_title)
    if _matches_any_tool(raw_title, norm, ALWAYS_PROMPT_TOOLS):
        return False

    # Known simulation-only RoboDK tools (including delete_item inside RoboDK simulation)
    if _matches_any_tool(raw_title, norm, SAFE_AUTO_APPROVE_ROBODK_TOOLS):
        return True

    # Shell / command execution: auto-approve only strictly safe read-only/diagnostic commands
    if (
        _matches_any_tool(raw_title, norm, _SHELL_TOOLS)
        or kind in ("shell", "terminal", "command", "execute")
    ):
        return _is_safe_readonly_shell(raw_input)

    # Filesystem delete tools (non-RoboDK) require explicit user confirmation
    if kind == "delete" or any(tok in norm for tok in ("delete_file", "remove_file", "unlink")):
        return False

    # All other non-critical operations (reads, searches, normal edits, MCP tools) auto-approve
    return True


def resolve_acp_command(command: str, args: list[str]) -> Optional[tuple[str, list[str]]]:
    """Resolve ACP CLI executable safely across Windows .exe and .cmd/.bat wrappers."""
    cmd = (command or "").strip()
    if not cmd:
        return None
    resolved = cmd if os.path.isfile(cmd) else shutil.which(cmd)
    if not resolved and sys.platform == "win32" and cmd.lower() in ("agy", "agy.exe"):
        candidates = [
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "agy", "bin", "agy.exe"),
            os.path.join(os.path.expanduser("~"), ".local", "bin", "agy.exe"),
        ]
        for candidate in candidates:
            if candidate and os.path.isfile(candidate):
                resolved = candidate
                break
    if not resolved:
        return None
    if sys.platform == "win32" and resolved.lower().endswith((".cmd", ".bat")):
        return "cmd.exe", ["/c", resolved, *args]
    return resolved, list(args)


def normalize_session_update(params: dict[str, Any]) -> dict[str, Any]:
    """Normalize flat or nested ACP session/update notifications into a unified dict."""
    raw_update = params.get("update")
    update = raw_update if isinstance(raw_update, dict) else params

    kind = (
        update.get("sessionUpdate")
        or update.get("type")
        or update.get("kind")
        or params.get("sessionUpdate")
        or ""
    )

    text = ""
    content = update.get("content")
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            text = content["text"]
    elif isinstance(content, list):
        parts = [
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        text = "".join(parts)
    if not text:
        for key in ("text", "delta", "message"):
            if isinstance(update.get(key), str):
                text = update[key]
                break

    tool_id = str(update.get("toolCallId") or update.get("id") or "")
    tool_title = str(
        update.get("title") or update.get("name") or update.get("toolName") or tool_id or "tool"
    )
    tool_kind = str(update.get("kind") or update.get("toolKind") or "")
    if kind in ("tool_call", "tool_call_update") and tool_kind == kind:
        tool_kind = ""
    tool_status = str(update.get("status") or ("started" if kind == "tool_call" else ""))

    mode_id = str(
        update.get("currentModeId")
        or update.get("modeId")
        or update.get("mode")
        or ""
    )

    return {
        "kind": str(kind),
        "session_id": str(params.get("sessionId") or update.get("sessionId") or ""),
        "text": text,
        "tool_id": tool_id,
        "tool_title": tool_title,
        "tool_kind": tool_kind,
        "tool_status": tool_status,
        "raw_input": update.get("rawInput"),
        "raw_output": update.get("rawOutput"),
        "config_options": update.get("configOptions") if isinstance(update.get("configOptions"), list) else None,
        "config_id": update.get("configId"),
        "config_value": update.get("value"),
        "mode_id": mode_id,
        "raw": params,
    }


class AcpClient(QtCore.QObject):
    """Persistent stdio JSON-RPC 2.0 ACP subprocess client managed via QProcess."""

    status_changed = QtCore.Signal(str, str)
    session_ready = QtCore.Signal(str, dict)
    message_chunk = QtCore.Signal(str)
    thought_chunk = QtCore.Signal(str)
    tool_call_updated = QtCore.Signal(dict)
    config_updated = QtCore.Signal(dict)
    mode_updated = QtCore.Signal(str)
    turn_completed = QtCore.Signal(str, dict)
    permission_requested = QtCore.Signal(object, dict)
    error_occurred = QtCore.Signal(str)
    stderr_line = QtCore.Signal(str)

    MAX_BACKOFF_MS = 30000

    def __init__(
        self,
        command: str = "agy",
        args: Optional[list[str]] = None,
        robodk_port: int = 20500,
        robodk_host: str = "localhost",
        working_dir: str = "",
        job_object: Optional[win32_utils.JobObject] = None,
        parent: Optional[QtCore.QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._command = command
        self._args = list(args) if args is not None else ["acp"]
        self._robodk_port = int(robodk_port)
        self._robodk_host = robodk_host or "localhost"
        self._working_dir = working_dir or os.path.expanduser("~")
        self._job_object = job_object

        self._process: Optional[QtCore.QProcess] = None
        self._stdout_buf = bytearray()
        self._stderr_buf = bytearray()
        self._stderr_tail: list[str] = []

        self._next_id = 1
        self._pending: dict[int, tuple[str, Optional[Callable[[dict[str, Any]], None]]]] = {}
        self._session_id: Optional[str] = None
        self._config_option_supported = True
        self._available_models: list[str] = []
        self._desired_model: Optional[str] = None
        self._desired_thought_level: Optional[str] = None
        self._turn_active = False
        self._turn_had_mutating_tool = False
        self._stopping = False
        self._restart_attempt = 0

        self._restart_timer = QtCore.QTimer(self)
        self._restart_timer.setSingleShot(True)
        self._restart_timer.timeout.connect(self.start)

    @property
    def session_id(self) -> Optional[str]:
        return self._session_id

    @property
    def is_turn_active(self) -> bool:
        return self._turn_active

    @property
    def turn_had_mutating_tool(self) -> bool:
        return self._turn_had_mutating_tool

    def is_running(self) -> bool:
        return (
            self._process is not None
            and self._process.state() != QtCore.QProcess.ProcessState.NotRunning
        )

    def configure(
        self,
        *,
        command: Optional[str] = None,
        args: Optional[list[str]] = None,
        robodk_port: Optional[int] = None,
        robodk_host: Optional[str] = None,
        working_dir: Optional[str] = None,
    ) -> None:
        """Update launch configuration (takes effect on next start/restart)."""
        if command is not None:
            self._command = command
        if args is not None:
            self._args = list(args)
        if robodk_port is not None:
            self._robodk_port = int(robodk_port)
        if robodk_host is not None:
            self._robodk_host = robodk_host or "localhost"
        if working_dir is not None:
            self._working_dir = working_dir

    def start(self) -> bool:
        """Spawn the ACP process and perform initialize -> session/new handshake."""
        self._stopping = False
        self._restart_timer.stop()
        if self.is_running():
            return True

        resolved = resolve_acp_command(self._command, self._args)
        if resolved is None:
            self.status_changed.emit("no_cli", f"CLI '{self._command}' not found")
            return False

        program, launch_args = resolved
        self._stdout_buf.clear()
        self._stderr_buf.clear()
        self._stderr_tail.clear()
        self._pending.clear()
        self._session_id = None
        self._available_models.clear()
        self._turn_active = False

        proc = QtCore.QProcess(self)
        env = QtCore.QProcessEnvironment.systemEnvironment()
        env.insert("ROBODK_PORT", str(self._robodk_port))
        env.insert("ROBODK_HOST", str(self._robodk_host))
        proc.setProcessEnvironment(env)
        if self._working_dir and os.path.isdir(self._working_dir):
            proc.setWorkingDirectory(self._working_dir)

        proc.started.connect(self._on_started)
        proc.readyReadStandardOutput.connect(self._on_ready_stdout)
        proc.readyReadStandardError.connect(self._on_ready_stderr)
        proc.finished.connect(self._on_finished)
        proc.errorOccurred.connect(self._on_error)

        self._process = proc
        self.status_changed.emit("starting", f"Starting {self._command}...")
        proc.start(program, launch_args)
        return True

    def stop(self) -> None:
        """Gracefully terminate the ACP child process."""
        self._stopping = True
        self._restart_timer.stop()
        self._turn_active = False
        self._session_id = None
        proc = self._process
        if proc is None:
            self.status_changed.emit("offline", "Stopped")
            return
        if proc.state() != QtCore.QProcess.ProcessState.NotRunning:
            proc.closeWriteChannel()
            if not proc.waitForFinished(400):
                proc.terminate()
                if not proc.waitForFinished(600):
                    proc.kill()
                    proc.waitForFinished(500)
        self._process = None
        self.status_changed.emit("offline", "Stopped")

    def _alloc_id(self) -> int:
        req_id = self._next_id
        self._next_id += 1
        return req_id

    def _write_message(self, payload: dict[str, Any]) -> bool:
        if not self.is_running() or self._process is None:
            return False
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        written = self._process.write(raw)
        return written == len(raw)

    def _send_request(
        self,
        method: str,
        params: dict[str, Any],
        callback: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> Optional[int]:
        req_id = self._alloc_id()
        self._pending[req_id] = (method, callback)
        ok = self._write_message(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": params,
            }
        )
        if not ok:
            self._pending.pop(req_id, None)
            return None
        return req_id

    def _send_notification(self, method: str, params: dict[str, Any]) -> bool:
        return self._write_message({"jsonrpc": "2.0", "method": method, "params": params})

    def _on_started(self) -> None:
        if self._process is not None and self._job_object is not None:
            pid = int(self._process.processId())
            if pid > 0:
                self._job_object.assign_pid(pid)
        self._restart_attempt = 0
        self._send_request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientInfo": {"name": "robodk-antigravity-copilot", "version": "1.0.0"},
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
            },
            self._on_initialize_reply,
        )

    def _on_initialize_reply(self, msg: dict[str, Any]) -> None:
        if "error" in msg:
            err = msg["error"] or {}
            text = str(err.get("message") or "initialize failed")
            if "auth" in text.lower() or "login" in text.lower():
                self.status_changed.emit("auth_required", text)
            else:
                self.status_changed.emit("offline", text)
            self.error_occurred.emit(text)
            return

        result = msg.get("result") or {}
        if result.get("authRequired") is True:
            self.status_changed.emit("auth_required", "Authentication required in Antigravity CLI")
            return
        self.new_session()

    def new_session(self, cwd: Optional[str] = None) -> Optional[int]:
        """Create a fresh ACP session on the warm subprocess (or start subprocess)."""
        if not self.is_running():
            self.start()
            return None
        target_cwd = cwd or self._working_dir or os.path.expanduser("~")
        self._session_id = None
        return self._send_request(
            "session/new",
            {"cwd": target_cwd, "mcpServers": []},
            self._on_session_new_reply,
        )

    def _on_session_new_reply(self, msg: dict[str, Any]) -> None:
        if "error" in msg:
            err = msg["error"] or {}
            text = str(err.get("message") or "session/new failed")
            lowered = text.lower()
            if "auth" in lowered or "login" in lowered or "unauthenticated" in lowered:
                self.status_changed.emit("auth_required", text)
            else:
                self.status_changed.emit("offline", text)
            self.error_occurred.emit(text)
            return

        result = msg.get("result") or {}
        sid = result.get("sessionId") or result.get("session_id")
        if not sid:
            self.status_changed.emit("offline", "Agent did not return sessionId")
            self.error_occurred.emit("Missing sessionId in session/new response")
            return
        self._session_id = str(sid)
        self._available_models = self._extract_available_models(result)
        self.status_changed.emit("warm", f"Session {self._session_id[:8]}")
        desired_before_emit = self._desired_model
        self.session_ready.emit(self._session_id, result)
        if desired_before_emit and desired_before_emit == self._desired_model and self._config_option_supported:
            resolved_model = self._resolve_model_value(self._desired_model)
            self._apply_model_option(
                resolved_model,
                thought_level=self._desired_thought_level,
                allow_fallback=False,
            )

    @staticmethod
    def _extract_available_models(session_result: dict[str, Any]) -> list[str]:
        config_options = session_result.get("configOptions")
        if not isinstance(config_options, list):
            return []
        for opt in config_options:
            if not isinstance(opt, dict) or opt.get("id") != "model":
                continue
            options = opt.get("options")
            if isinstance(options, list):
                return [
                    str(item["value"])
                    for item in options
                    if isinstance(item, dict) and item.get("value")
                ]
        return []

    def _resolve_model_value(self, model_value: str) -> str:
        val = (model_value or "").strip()
        if not val:
            return val
        mapped = MODEL_ALIASES.get(val.lower())
        if (
            mapped
            and self._available_models
            and val not in self._available_models
            and mapped in self._available_models
        ):
            return mapped
        return val

    def set_model_mode(
        self,
        model_value: str,
        *,
        thought_level: Optional[str] = None,
        allow_fallback: bool = True,
    ) -> None:
        """Switch active session model (and optional thought_level) via set_config_option."""
        self._desired_model = model_value
        if thought_level is not None:
            self._desired_thought_level = thought_level
        if not self.is_running() or not self._session_id:
            return
        if self._config_option_supported:
            resolved_model = self._resolve_model_value(model_value)
            self._apply_model_option(
                resolved_model,
                thought_level=thought_level,
                allow_fallback=allow_fallback,
            )
        elif allow_fallback:
            self.new_session()

    def set_thought_level(self, level: str) -> None:
        """Set ACP session thinking level ('low', 'medium', 'high', 'xhigh') if supported."""
        val = (level or "").strip().lower()
        if not val:
            return
        self._desired_thought_level = val
        if not self.is_running() or not self._session_id:
            return

        def _on_reply(msg: dict[str, Any]) -> None:
            result = msg.get("result")
            if isinstance(result, dict):
                self.config_updated.emit(result)

        self._send_request(
            "session/set_config_option",
            {
                "sessionId": self._session_id,
                "configId": "thought_level",
                "value": val,
            },
            _on_reply,
        )

    def set_permission_mode(self, mode_value: str) -> None:
        """Set ACP session permission mode (e.g. 'auto' or 'default') if supported."""
        if not self.is_running() or not self._session_id:
            return
        val = (mode_value or "").strip()
        if not val:
            return

        def _on_reply(msg: dict[str, Any]) -> None:
            result = msg.get("result")
            if isinstance(result, dict):
                self.config_updated.emit(result)

        self._send_request(
            "session/set_config_option",
            {
                "sessionId": self._session_id,
                "configId": "mode",
                "value": val,
            },
            _on_reply,
        )

    def _apply_model_option(
        self,
        model_value: str,
        *,
        thought_level: Optional[str] = None,
        allow_fallback: bool,
    ) -> None:
        if not self._session_id:
            return

        def _on_reply(msg: dict[str, Any]) -> None:
            if "error" in msg:
                err = msg.get("error") or {}
                code = err.get("code")
                if allow_fallback and code == -32601:
                    self._config_option_supported = False
                    self.new_session()
                    return
                self.error_occurred.emit(str(err.get("message") or "Model switch failed"))
                return
            result = msg.get("result")
            if isinstance(result, dict):
                self.config_updated.emit(result)
            if thought_level:
                self.set_thought_level(thought_level)

        self._send_request(
            "session/set_config_option",
            {
                "sessionId": self._session_id,
                "configId": "model",
                "value": model_value,
            },
            _on_reply,
        )

    def send_prompt(self, content_blocks: list[dict[str, Any]]) -> Optional[int]:
        """Send an explicit user prompt turn to the active ACP session."""
        if not self._session_id or not self.is_running():
            self.error_occurred.emit("ACP session is not ready.")
            return None
        if self._turn_active:
            self.error_occurred.emit("An ACP turn is already in progress.")
            return None

        self._turn_active = True
        self._turn_had_mutating_tool = False
        self.status_changed.emit("busy", "Thinking...")

        def _on_reply(msg: dict[str, Any]) -> None:
            self._turn_active = False
            if self._session_id and self.is_running():
                self.status_changed.emit("warm", f"Session {self._session_id[:8]}")
            if "error" in msg:
                err = msg["error"] or {}
                self.turn_completed.emit("error", {"error": err})
                return
            result = msg.get("result") or {}
            stop_reason = str(result.get("stopReason") or "end_turn")
            self.turn_completed.emit(stop_reason, result)

        req_id = self._send_request(
            "session/prompt",
            {
                "sessionId": self._session_id,
                "prompt": content_blocks,
            },
            _on_reply,
        )
        if req_id is None:
            self._turn_active = False
            self.status_changed.emit("offline", "Failed to write prompt")
        return req_id

    def cancel(self) -> bool:
        """Cancel the currently active ACP prompt turn."""
        if not self._session_id or not self.is_running():
            return False
        return self._send_notification("session/cancel", {"sessionId": self._session_id})

    def respond_permission(self, req_id: Any, option_id: Optional[str]) -> bool:
        """Send the user's Tier-2 permission choice (or cancellation) back to the agent."""
        if option_id:
            outcome = {"outcome": "selected", "optionId": str(option_id)}
        else:
            outcome = {"outcome": "cancelled"}
        return self._write_message(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"outcome": outcome},
            }
        )

    def _on_ready_stdout(self) -> None:
        if self._process is None:
            return
        self._stdout_buf.extend(bytes(self._process.readAllStandardOutput()))
        while b"\n" in self._stdout_buf:
            idx = self._stdout_buf.index(b"\n")
            raw_line = bytes(self._stdout_buf[:idx]).decode("utf-8", errors="replace").strip()
            del self._stdout_buf[: idx + 1]
            if not raw_line:
                continue
            try:
                msg = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict):
                self._dispatch_message(msg)

    def _on_ready_stderr(self) -> None:
        if self._process is None:
            return
        self._stderr_buf.extend(bytes(self._process.readAllStandardError()))
        while b"\n" in self._stderr_buf:
            idx = self._stderr_buf.index(b"\n")
            line = bytes(self._stderr_buf[:idx]).decode("utf-8", errors="replace").strip()
            del self._stderr_buf[: idx + 1]
            if line:
                self._stderr_tail.append(line)
                if len(self._stderr_tail) > 50:
                    self._stderr_tail.pop(0)
                self.stderr_line.emit(line)
                lower = line.lower()
                if "login" in lower or "authenticate" in lower or "unauthorized" in lower:
                    self.status_changed.emit("auth_required", line[:160])

    def _dispatch_message(self, msg: dict[str, Any]) -> None:
        # 1. Response to client-initiated request
        if "method" not in msg and "id" in msg:
            req_id = msg["id"]
            pending = self._pending.pop(req_id, None)
            if pending is not None:
                _, callback = pending
                if callback is not None:
                    callback(msg)
            return

        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # 2. Reverse request from agent (has both id and method)
        if "id" in msg and msg["id"] is not None:
            req_id = msg["id"]
            if method == "session/request_permission":
                self.permission_requested.emit(req_id, params)
                return
            self._write_message(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not supported: {method}"},
                }
            )
            return

        # 3. Inbound notification
        if method == "session/update":
            event = normalize_session_update(params)
            kind = event["kind"]
            if kind == "agent_message_chunk":
                if event["text"]:
                    self.message_chunk.emit(event["text"])
            elif kind == "agent_thought_chunk":
                if event["text"]:
                    self.thought_chunk.emit(event["text"])
            elif kind in ("tool_call", "tool_call_update"):
                if undo_mgr.is_mutating_tool_call(event["tool_title"], event["tool_kind"]):
                    self._turn_had_mutating_tool = True
                self.tool_call_updated.emit(event)
            elif kind == "config_option_update":
                self.config_updated.emit(event)
            elif kind == "current_mode_update" and event["mode_id"]:
                self.mode_updated.emit(event["mode_id"])

    def _on_error(self, proc_error: QtCore.QProcess.ProcessError) -> None:
        if self._stopping:
            return
        if proc_error == QtCore.QProcess.ProcessError.FailedToStart:
            self.status_changed.emit("no_cli", f"Failed to start '{self._command}'")
            self.error_occurred.emit(f"Failed to start '{self._command}'")

    def _on_finished(self, exit_code: int, _exit_status: QtCore.QProcess.ExitStatus) -> None:
        was_turn_active = self._turn_active
        self._turn_active = False
        self._session_id = None

        for req_id, (_, callback) in list(self._pending.items()):
            self._pending.pop(req_id, None)
            if callback is not None:
                callback({"error": {"code": -32000, "message": f"ACP process exited ({exit_code})"}})

        if was_turn_active:
            self.turn_completed.emit("error", {"exit_code": exit_code})

        if self._stopping:
            self.status_changed.emit("offline", "Stopped")
            return

        tail = self._stderr_tail[-1] if self._stderr_tail else f"exit code {exit_code}"
        self._restart_attempt += 1
        delay_ms = min(self.MAX_BACKOFF_MS, 1000 * (2 ** min(self._restart_attempt - 1, 5)))
        self.status_changed.emit("offline", f"Exited ({tail}); retrying in {delay_ms // 1000}s")
        self._restart_timer.start(delay_ms)
