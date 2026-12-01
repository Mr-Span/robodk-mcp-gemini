"""Native PySide6 Antigravity Copilot Add-in window and lifecycle manager for RoboDK."""

from __future__ import annotations

import base64
import html
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import traceback
from typing import Any, Optional

# CRITICAL: Import PySide6 BEFORE roboapps.get_qt_app() so robodk never loads PySide2.
from PySide6 import QtCore, QtGui, QtWidgets, QtNetwork
from robodk import robolink, roboapps

import Settings as copilot_settings
import _acp_client as acp_mod
import _context_formatter as ctx_fmt
import _selection_poller as poller_mod
import _undo_manager as undo_mod
import _win32_utils as win32_utils

APP_ROOT = Path(__file__).resolve().parent
if APP_ROOT.suffix != "" and not APP_ROOT.is_dir():
    APP_ROOT = APP_ROOT.parent
if Path(__file__).suffix != ".py":
    APP_ROOT = APP_ROOT.parent

MAX_SNAPSHOT_SIDE_PX = 1280
APP_TITLE = "Antigravity Copilot"
CRASH_LOG_PATH = Path(tempfile.gettempdir()) / "robodk_copilot_crash.log"


def _install_crash_logger() -> None:
    """Persist uncaught Python exceptions to %TEMP%\\robodk_copilot_crash.log."""
    prev_hook = sys.excepthook

    def _hook(exc_type, exc_value, exc_tb) -> None:
        try:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            body = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
            with CRASH_LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(f"\n[{stamp}] Uncaught exception:\n{body}\n")
        except Exception:
            pass
        prev_hook(exc_type, exc_value, exc_tb)

    sys.excepthook = _hook


def resolve_robodk_port(rdk: Optional[robolink.Robolink] = None) -> int:
    """Resolve the active RoboDK API port from connection or environment."""
    if rdk is not None and getattr(rdk, "PORT", -1) > 0:
        return int(rdk.PORT)
    for key in ("ROBODK_PORT", "ROBODK_API_PORT"):
        val = os.environ.get(key, "").strip()
        if val.isdigit() and int(val) > 0:
            return int(val)
    return 20500


def local_server_name(port: int) -> str:
    """Return single-instance QLocalServer pipe name scoped to a RoboDK port."""
    return f"robodk_antigravity_copilot_{int(port)}"


def send_ipc_command(port: int, command: str, timeout_ms: int = 300) -> bool:
    """Send a one-line IPC command ('RAISE' or 'CLOSE') to an existing instance."""
    socket = QtNetwork.QLocalSocket()
    socket.connectToServer(local_server_name(port))
    if not socket.waitForConnected(timeout_ms):
        return False
    socket.write((command.strip() + "\n").encode("utf-8"))
    socket.flush()

    app = QtCore.QCoreApplication.instance()
    if app is not None:
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while socket.bytesToWrite() > 0 and time.monotonic() < deadline:
            app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 10)
        socket.disconnectFromServer()
        end_disc = time.monotonic() + 0.1
        while (
            socket.state() != QtNetwork.QLocalSocket.LocalSocketState.UnconnectedState
            and time.monotonic() < end_disc
        ):
            app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 10)
    else:
        socket.waitForBytesWritten(timeout_ms)
        socket.disconnectFromServer()
    return True


def capture_viewport_snapshot(rdk: Any, max_side: int = MAX_SNAPSHOT_SIDE_PX) -> Optional[dict[str, Any]]:
    """Capture RoboDK 3D viewport PNG, downscale to <= max_side px, and base64-encode."""
    if rdk is None:
        return None
    snap_dir = Path(tempfile.gettempdir()) / "robodk_copilot_snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    snap_path = snap_dir / f"view_{int(time.time() * 1000)}.png"

    try:
        status = rdk.Command("Snapshot", str(snap_path))
    except Exception:
        return None
    if status != "OK" or not snap_path.exists() or snap_path.stat().st_size == 0:
        return None

    image = QtGui.QImage(str(snap_path))
    if image.isNull():
        return None

    w, h = image.width(), image.height()
    if max(w, h) > max_side:
        image = image.scaled(
            max_side,
            max_side,
            QtCore.Qt.AspectRatioMode.KeepAspectRatio,
            QtCore.Qt.TransformationMode.SmoothTransformation,
        )
        image.save(str(snap_path), "PNG")
        w, h = image.width(), image.height()

    raw_bytes = snap_path.read_bytes()
    return {
        "path": str(snap_path),
        "width": int(w),
        "height": int(h),
        "mime_type": "image/png",
        "base64": base64.b64encode(raw_bytes).decode("ascii"),
    }


def _markdown_to_html_fragment(text: str, *, dark: bool) -> str:
    """Render concise safe HTML from markdown/plain text for QTextBrowser."""
    code_bg = "#1E293B" if dark else "#E2E8F0"
    code_fg = "#E2E8F0" if dark else "#0F172A"
    escaped = html.escape(text)

    def _code_block(match: re.Match[str]) -> str:
        body = match.group(2).strip("\n")
        return (
            f'<pre style="background:{code_bg};color:{code_fg};padding:6px 8px;'
            f'border-radius:4px;font-family:Consolas,monospace;font-size:9pt;'
            f'white-space:pre-wrap;margin:4px 0;">{body}</pre>'
        )

    escaped = re.sub(r"```([a-zA-Z0-9_-]*)\n([\s\S]*?)```", _code_block, escaped)
    escaped = re.sub(
        r"`([^`\n]+)`",
        rf'<code style="background:{code_bg};color:{code_fg};padding:1px 4px;'
        r'border-radius:3px;font-family:Consolas,monospace;">\1</code>',
        escaped,
    )
    escaped = re.sub(r"\*\*([^\*\n]+)\*\*", r"<b>\1</b>", escaped)
    parts = escaped.split("<pre ")
    out_parts: list[str] = []
    for idx, part in enumerate(parts):
        if idx == 0:
            out_parts.append(part.replace("\n", "<br>"))
        else:
            pre_end = part.find("</pre>")
            if pre_end == -1:
                out_parts.append("<pre " + part)
            else:
                head = part[: pre_end + 6]
                tail = part[pre_end + 6 :].replace("\n", "<br>")
                out_parts.append("<pre " + head + tail)
    return "".join(out_parts)


class PromptInputEdit(QtWidgets.QPlainTextEdit):
    """Compact multi-line prompt input: Enter sends, Shift+Enter inserts newline."""

    send_requested = QtCore.Signal()

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setPlaceholderText("Ask about the station, robotics, or type a command... (Enter to send)")
        self.setTabChangesFocus(True)
        self.setMinimumHeight(54)
        self.setMaximumHeight(96)

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        if event.key() in (QtCore.Qt.Key.Key_Return, QtCore.Qt.Key.Key_Enter):
            if not (event.modifiers() & (QtCore.Qt.KeyboardModifier.ShiftModifier | QtCore.Qt.KeyboardModifier.ControlModifier)):
                event.accept()
                self.send_requested.emit()
                return
        super().keyPressEvent(event)


class PermissionPromptDialog(QtWidgets.QDialog):
    """Modal Tier-2 permission prompt rendered when ACP invokes session/request_permission."""

    def __init__(self, params: dict[str, Any], parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.selected_option_id: Optional[str] = None
        self.setWindowTitle("Action Approval Required")
        self.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        self.setMinimumWidth(420)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(8)

        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        title = str(tool_call.get("title") or params.get("title") or "Tool execution")
        kind = str(tool_call.get("kind") or "")
        raw_input = tool_call.get("rawInput")

        header = QtWidgets.QLabel(f"<b>{html.escape(title)}</b>" + (f" ({html.escape(kind)})" if kind else ""))
        header.setWordWrap(True)
        layout.addWidget(header)

        if raw_input is not None:
            details = QtWidgets.QPlainTextEdit()
            details.setReadOnly(True)
            details.setMaximumHeight(160)
            try:
                text = json.dumps(raw_input, indent=2, ensure_ascii=False)
            except TypeError:
                text = str(raw_input)
            details.setPlainText(text[:2000])
            layout.addWidget(details)

        btn_row = QtWidgets.QHBoxLayout()
        btn_row.addStretch(1)

        options = params.get("options")
        if isinstance(options, list) and options:
            for opt in options:
                if not isinstance(opt, dict):
                    continue
                opt_id = str(opt.get("optionId") or opt.get("id") or "")
                opt_name = str(opt.get("name") or opt.get("label") or opt_id or "Allow")
                if not opt_id:
                    continue
                btn = QtWidgets.QPushButton(opt_name, self)
                btn.clicked.connect(lambda _checked=False, oid=opt_id: self._choose(oid))
                btn_row.addWidget(btn)
        else:
            allow_btn = QtWidgets.QPushButton("Allow Once", self)
            allow_btn.clicked.connect(lambda _checked=False: self._choose("allow_once"))
            btn_row.addWidget(allow_btn)

        cancel_btn = QtWidgets.QPushButton("Cancel", self)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

    def _choose(self, option_id: str) -> None:
        self.selected_option_id = option_id
        self.accept()


class AntigravityCopilotWindow(QtWidgets.QMainWindow):
    """Main engineering panel for Antigravity Copilot inside RoboDK."""

    def __init__(
        self,
        *,
        rdk: Optional[robolink.Robolink] = None,
        port: Optional[int] = None,
        host: str = "localhost",
        settings: Optional[copilot_settings.Settings] = None,
        local_server: Optional[QtNetwork.QLocalServer] = None,
        app_watcher: Optional[roboapps.RunApplication] = None,
        start_background: bool = True,
        quit_on_close: bool = False,
        parent: Optional[QtWidgets.QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.rdk = rdk
        self.port = int(port if port is not None else resolve_robodk_port(rdk))
        self.host = host or "localhost"
        self.settings = settings or self._load_settings()
        self._local_server = local_server
        self._app_watcher = app_watcher
        self._quit_on_close = bool(quit_on_close)
        self._active_perm_dialogs: list[PermissionPromptDialog] = []

        self._robodk_pid = win32_utils.find_robodk_pid(self.port)
        self._owner_hwnd = win32_utils.find_robodk_hwnd(self._robodk_pid) if not self.settings.experimental_embed_window else None
        self._job_object: Optional[win32_utils.JobObject] = win32_utils.JobObject() if win32_utils.IS_WINDOWS else None

        self._user_moved = False
        self._snapping_programmatically = False
        self._latest_selection_snapshot: dict[str, Any] = {}
        self._pending_snapshot: Optional[dict[str, Any]] = None
        self._active_checkpoint_path: Optional[str] = None
        self._model_mode = "fast"
        self._turn_count = 0
        self._entries: list[dict[str, Any]] = []
        self._streaming_active_entry: Optional[dict[str, Any]] = None
        self._thinking_raw: str = ""
        self._thinking_entry: Optional[dict[str, Any]] = None
        self._is_dark = self._detect_dark_theme()

        station_dir = self._safe_get_param("PATH_OPENSTATION")
        self.undo_manager = undo_mod.UndoManager(
            max_file_mb=float(self.settings.undo_max_mb),
            max_save_ms=float(self.settings.undo_max_ms),
        )
        self.acp_client = acp_mod.AcpClient(
            command=self.settings.acp_command,
            args=self.settings.get_acp_args_list(),
            robodk_port=self.port,
            robodk_host=self.host,
            working_dir=station_dir,
            job_object=self._job_object,
            parent=self,
        )
        self.poller = poller_mod.SelectionPoller(
            host=self.host,
            port=self.port,
            robodk_pid=self._robodk_pid,
            parent=self,
        )

        self._init_window_flags()
        self._init_ui()
        self._wire_signals()
        self._init_timers()
        self._refresh_undo_ui()
        self._update_session_stats()

        if start_background:
            self.poller.start()
            self.acp_client.start()

    def _load_settings(self) -> copilot_settings.Settings:
        s = copilot_settings.Settings()
        if self.rdk is not None:
            try:
                s.Load(self.rdk)
            except Exception:
                pass
        return s

    def _safe_get_param(self, key: str) -> str:
        if self.rdk is None:
            return ""
        try:
            return str(self.rdk.getParam(key) or "")
        except Exception:
            return ""

    def _detect_dark_theme(self) -> bool:
        if self.rdk is not None:
            try:
                return roboapps.get_robodk_theme(self.rdk) == "Dark"
            except Exception:
                pass
        app = QtWidgets.QApplication.instance()
        if app is not None:
            return app.palette().window().color().lightness() < 128
        return False

    def _init_window_flags(self) -> None:
        self.setWindowTitle(f"{APP_TITLE} ({self.port})")
        icon_path = APP_ROOT / "AntigravityCopilot.svg"
        if icon_path.exists():
            self.setWindowIcon(QtGui.QIcon(str(icon_path)))
        if not self.settings.experimental_embed_window:
            self.setWindowFlag(QtCore.Qt.WindowType.Tool, True)
        self.resize(430, 720)

    def _palette_tokens(self) -> dict[str, str]:
        if self._is_dark:
            return {
                "bg": "#1F2227",
                "surface": "#262A30",
                "border": "#383D46",
                "text": "#E5E7EB",
                "muted": "#9CA3AF",
                "accent": "#2563EB",
                "accent_text": "#FFFFFF",
                "warn_bg": "#3A2C16",
                "warn_border": "#B45309",
                "warn_text": "#FDE68A",
            }
        return {
            "bg": "#F5F6F8",
            "surface": "#FFFFFF",
            "border": "#D0D5DD",
            "text": "#111827",
            "muted": "#4B5563",
            "accent": "#1D4ED8",
            "accent_text": "#FFFFFF",
            "warn_bg": "#FEF3C7",
            "warn_border": "#D97706",
            "warn_text": "#78350F",
        }

    def _init_ui(self) -> None:
        t = self._palette_tokens()
        self.setStyleSheet(
            f"QMainWindow {{ background: {t['bg']}; color: {t['text']}; }}"
            f"QWidget {{ font-family: 'Segoe UI', sans-serif; font-size: 9pt; }}"
            f"QPushButton, QToolButton {{ border: 1px solid {t['border']}; background: {t['surface']}; "
            f"color: {t['text']}; padding: 3px 7px; border-radius: 3px; }}"
            f"QPushButton:hover, QToolButton:hover {{ border-color: {t['accent']}; }}"
            f"QPushButton:checked, QToolButton:checked {{ background: {t['accent']}; color: {t['accent_text']}; "
            f"border-color: {t['accent']}; }}"
            f"QPushButton:disabled {{ color: {t['muted']}; }}"
            f"QTextBrowser, QPlainTextEdit {{ background: {t['surface']}; color: {t['text']}; "
            f"border: 1px solid {t['border']}; border-radius: 3px; }}"
        )

        central = QtWidgets.QWidget(self)
        root = QtWidgets.QVBoxLayout(central)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(5)

        # 1. Top toolbar strip
        top_row = QtWidgets.QHBoxLayout()
        top_row.setSpacing(4)

        self.status_dot = QtWidgets.QLabel("●", central)
        self.status_dot.setFixedWidth(12)
        self.status_label = QtWidgets.QLabel("Starting...", central)
        self.status_label.setMinimumWidth(68)
        top_row.addWidget(self.status_dot)
        top_row.addWidget(self.status_label)
        top_row.addStretch(1)

        self.fast_btn = QtWidgets.QToolButton(central)
        self.fast_btn.setText("⚡ Fast")
        self.fast_btn.setCheckable(True)
        self.fast_btn.setChecked(True)
        self.deep_btn = QtWidgets.QToolButton(central)
        self.deep_btn.setText("🧠 Deep")
        self.deep_btn.setCheckable(True)
        self.mode_group = QtWidgets.QButtonGroup(self)
        self.mode_group.setExclusive(True)
        self.mode_group.addButton(self.fast_btn)
        self.mode_group.addButton(self.deep_btn)
        top_row.addWidget(self.fast_btn)
        top_row.addWidget(self.deep_btn)

        self.undo_btn = QtWidgets.QPushButton("↩ Undo", central)
        self.undo_btn.setEnabled(False)
        top_row.addWidget(self.undo_btn)

        self.new_session_btn = QtWidgets.QPushButton("New", central)
        self.new_session_btn.setToolTip("Start a fresh ACP conversation session")
        top_row.addWidget(self.new_session_btn)

        self.snap_btn = QtWidgets.QPushButton("Snap", central)
        self.snap_btn.setToolTip("Re-snap Copilot to RoboDK right edge")
        self.snap_btn.setVisible(not self.settings.experimental_embed_window)
        top_row.addWidget(self.snap_btn)

        self.settings_btn = QtWidgets.QPushButton("⚙", central)
        self.settings_btn.setToolTip("Open Antigravity Copilot Settings")
        self.settings_btn.setFixedWidth(28)
        top_row.addWidget(self.settings_btn)
        root.addLayout(top_row)

        # 2. Context & Attachment strip
        ctx_row = QtWidgets.QHBoxLayout()
        ctx_row.setSpacing(6)
        self.context_pill = QtWidgets.QLabel("Stație: - | Selectat: -", central)
        self.context_pill.setStyleSheet(
            f"font-family: Consolas, monospace; font-size: 8.5pt; color: {t['muted']}; "
            f"padding: 2px 4px; border: 1px solid {t['border']}; background: {t['surface']}; border-radius: 3px;"
        )
        self.context_pill.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        ctx_row.addWidget(self.context_pill, 1)

        self.auto_context_chk = QtWidgets.QCheckBox("Auto-Context", central)
        self.auto_context_chk.setChecked(True)
        ctx_row.addWidget(self.auto_context_chk)

        self.attach_view_btn = QtWidgets.QToolButton(central)
        self.attach_view_btn.setText("📷 Attach View")
        self.attach_view_btn.setCheckable(True)
        ctx_row.addWidget(self.attach_view_btn)
        root.addLayout(ctx_row)

        # 3. Inline Warning / Action Banners (hidden unless needed)
        self.banner_frame = QtWidgets.QFrame(central)
        self.banner_frame.setStyleSheet(
            f"QFrame {{ background: {t['warn_bg']}; border: 1px solid {t['warn_border']}; border-radius: 3px; }}"
            f"QLabel {{ color: {t['warn_text']}; border: none; background: transparent; font-size: 8.5pt; }}"
        )
        banner_layout = QtWidgets.QHBoxLayout(self.banner_frame)
        banner_layout.setContentsMargins(6, 4, 6, 4)
        banner_layout.setSpacing(6)
        self.banner_label = QtWidgets.QLabel("", self.banner_frame)
        self.banner_label.setWordWrap(True)
        self.banner_action_btn = QtWidgets.QPushButton("Create Checkpoint", self.banner_frame)
        self.banner_action_btn.setVisible(False)
        self.banner_close_btn = QtWidgets.QPushButton("✕", self.banner_frame)
        self.banner_close_btn.setFixedWidth(22)
        banner_layout.addWidget(self.banner_label, 1)
        banner_layout.addWidget(self.banner_action_btn)
        banner_layout.addWidget(self.banner_close_btn)
        self.banner_frame.setVisible(False)
        root.addWidget(self.banner_frame)

        # 4. Transcript area
        self.transcript_view = QtWidgets.QTextBrowser(central)
        self.transcript_view.setOpenExternalLinks(True)
        self.transcript_view.setReadOnly(True)
        root.addWidget(self.transcript_view, 1)

        self.stats_label = QtWidgets.QLabel("", central)
        self.stats_label.setStyleSheet(f"color: {t['muted']}; font-size: 8pt;")
        root.addWidget(self.stats_label)

        # 5. Prompt input bar
        input_row = QtWidgets.QHBoxLayout()
        input_row.setSpacing(5)
        self.prompt_input = PromptInputEdit(central)
        self.send_btn = QtWidgets.QPushButton("Send", central)
        self.send_btn.setMinimumHeight(54)
        self.send_btn.setMinimumWidth(66)
        input_row.addWidget(self.prompt_input, 1)
        input_row.addWidget(self.send_btn)
        root.addLayout(input_row)

        self.setCentralWidget(central)

    def _wire_signals(self) -> None:
        self.fast_btn.clicked.connect(lambda: self._on_mode_selected("fast"))
        self.deep_btn.clicked.connect(lambda: self._on_mode_selected("deep"))
        self.undo_btn.clicked.connect(self._on_undo_clicked)
        self.new_session_btn.clicked.connect(self._on_new_session_clicked)
        self.snap_btn.clicked.connect(self.resnap_to_robodk)
        self.settings_btn.clicked.connect(self._on_settings_clicked)
        self.attach_view_btn.toggled.connect(self._on_attach_view_toggled)
        self.banner_close_btn.clicked.connect(lambda: self.banner_frame.setVisible(False))
        self.banner_action_btn.clicked.connect(self._on_manual_checkpoint)
        self.prompt_input.send_requested.connect(self._on_send_or_stop_clicked)
        self.send_btn.clicked.connect(self._on_send_or_stop_clicked)

        self.poller.selection_changed.connect(self._on_selection_changed)
        self.poller.connection_state_changed.connect(self._on_rdk_connection_changed)

        self.acp_client.status_changed.connect(self._on_acp_status_changed)
        self.acp_client.session_ready.connect(self._on_session_ready)
        self.acp_client.message_chunk.connect(self._on_message_chunk)
        self.acp_client.thought_chunk.connect(self._on_thought_chunk)
        self.acp_client.tool_call_updated.connect(self._on_tool_call_updated)
        self.acp_client.turn_completed.connect(self._on_turn_completed)
        self.acp_client.permission_requested.connect(self._on_permission_requested)
        self.acp_client.error_occurred.connect(self._on_acp_error)

        if self._local_server is not None:
            self._local_server.newConnection.connect(self._on_ipc_connection)

    def _init_timers(self) -> None:
        self._render_timer = QtCore.QTimer(self)
        self._render_timer.setInterval(60)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self._render_transcript)

        self._app_poll_timer = QtCore.QTimer(self)
        self._app_poll_timer.setInterval(250)
        self._app_poll_timer.timeout.connect(self._poll_roboapps_running)
        if self._app_watcher is not None:
            self._app_poll_timer.start()

        self._watchdog_timer = QtCore.QTimer(self)
        self._watchdog_timer.setInterval(2000)
        self._watchdog_timer.timeout.connect(self._check_robodk_alive)
        if self._robodk_pid:
            self._watchdog_timer.start()

        self._snap_timer = QtCore.QTimer(self)
        self._snap_timer.setInterval(500)
        self._snap_timer.timeout.connect(self._track_owner_position)
        if not self.settings.experimental_embed_window and self._owner_hwnd:
            self._snap_timer.start()

    def attach_and_position_window(self) -> None:
        """Bind Win32 ownership and snap/embed after initial window.show()."""
        if self.settings.experimental_embed_window:
            title = self.windowTitle()
            QtCore.QTimer.singleShot(
                150,
                lambda: robolink.EmbedWindow(
                    title,
                    docked_name=APP_TITLE,
                    pid=os.getpid(),
                    area_add=1,
                    port=self.port,
                ),
            )
            return
        if self._owner_hwnd:
            win32_utils.attach_owner(int(self.winId()), self._owner_hwnd)
            self.resnap_to_robodk()

    def resnap_to_robodk(self) -> None:
        """Re-snap window to the right edge of RoboDK and resume position tracking."""
        self._user_moved = False
        if not self._owner_hwnd:
            self._robodk_pid = win32_utils.find_robodk_pid(self.port)
            self._owner_hwnd = win32_utils.find_robodk_hwnd(self._robodk_pid)
        if self._owner_hwnd:
            self._snapping_programmatically = True
            try:
                win32_utils.snap_to_right_edge(self, self._owner_hwnd)
            finally:
                self._snapping_programmatically = False

    def moveEvent(self, event: QtGui.QMoveEvent) -> None:
        if not self._snapping_programmatically and self.isVisible():
            self._user_moved = True
        super().moveEvent(event)

    def _track_owner_position(self) -> None:
        if self._user_moved or not self._owner_hwnd or self.settings.experimental_embed_window:
            return
        self._snapping_programmatically = True
        try:
            win32_utils.snap_to_right_edge(self, self._owner_hwnd)
        finally:
            self._snapping_programmatically = False

    def _poll_roboapps_running(self) -> None:
        if self._app_watcher is not None and not self._app_watcher.Run():
            self.close()

    def _check_robodk_alive(self) -> None:
        if self._robodk_pid and not win32_utils.is_pid_alive(self._robodk_pid):
            self.close()

    def _handle_ipc_payload(self, data: str) -> None:
        upper = data.strip().upper()
        if "CLOSE" in upper:
            self.close()
        elif "RAISE" in upper:
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def _on_ipc_connection(self) -> None:
        if self._local_server is None:
            return
        while self._local_server.hasPendingConnections():
            conn = self._local_server.nextPendingConnection()
            if conn is None:
                continue
            buf = bytearray()
            state = {"done": False}

            def _drain(sock: QtNetwork.QLocalSocket = conn, b: bytearray = buf, st: dict = state) -> None:
                b.extend(bytes(sock.readAll()))
                if st["done"]:
                    return
                if b"\n" in b or sock.state() == QtNetwork.QLocalSocket.LocalSocketState.UnconnectedState:
                    text = bytes(b).decode("utf-8", errors="replace").strip()
                    b.clear()
                    if text:
                        st["done"] = True
                        self._handle_ipc_payload(text)
                    sock.disconnectFromServer()

            conn.readyRead.connect(_drain)
            conn.disconnected.connect(_drain)
            conn.disconnected.connect(conn.deleteLater)
            if conn.bytesAvailable() > 0:
                _drain()

    def _on_selection_changed(self, snapshot: dict[str, Any]) -> None:
        self._latest_selection_snapshot = snapshot
        station_name = ctx_fmt.sanitize_name(snapshot.get("station_name") or "-", 32) or "-"
        selected = snapshot.get("selected_items") or []
        if not selected:
            sel_text = "None"
        elif len(selected) == 1:
            sel_text = ctx_fmt.sanitize_name(selected[0].get("name") or "-", 36)
        else:
            first = ctx_fmt.sanitize_name(selected[0].get("name") or "-", 24)
            sel_text = f"{first} (+{len(selected) - 1})"
        self.context_pill.setText(f"Stație: {station_name} | Selectat: {sel_text}")

    def _on_rdk_connection_changed(self, connected: bool, detail: str) -> None:
        if not connected:
            self.context_pill.setText(f"Stație: offline ({detail[:32]})")

    def _on_acp_status_changed(self, state: str, detail: str) -> None:
        color_map = {
            "warm": ("#22C55E", "Warm"),
            "busy": ("#F59E0B", "Busy"),
            "starting": ("#3B82F6", "Starting"),
            "offline": ("#64748B", "Offline"),
            "no_cli": ("#EF4444", "No CLI"),
            "auth_required": ("#EF4444", "Auth Needed"),
        }
        hex_color, label = color_map.get(state, ("#64748B", state))
        self.status_dot.setStyleSheet(f"color: {hex_color}; font-size: 11pt;")
        self.status_label.setText(label)
        self.status_label.setToolTip(detail)
        if state in ("no_cli", "auth_required"):
            self._show_banner(
                f"{label}: {detail}. Configure CLI in Settings (selection, snapshot, and undo stay active).",
                show_checkpoint_btn=False,
            )

    def _desired_thought_level(self) -> str:
        return "low" if self._model_mode == "fast" else "high"

    def _on_session_ready(self, _session_id: str, _meta: dict[str, Any]) -> None:
        self.acp_client.set_permission_mode("auto" if self.settings.auto_approve_safe_tools else "default")
        model_id = self.settings.fast_model if self._model_mode == "fast" else self.settings.deep_model
        if model_id:
            self.acp_client.set_model_mode(
                model_id,
                thought_level=self._desired_thought_level(),
                allow_fallback=False,
            )

    def _on_mode_selected(self, mode: str) -> None:
        self._model_mode = mode
        model_id = self.settings.fast_model if mode == "fast" else self.settings.deep_model
        self.acp_client.set_model_mode(model_id, thought_level=self._desired_thought_level())

    def _on_attach_view_toggled(self, checked: bool) -> None:
        if not checked:
            old = self._pending_snapshot
            self._pending_snapshot = None
            if old and old.get("path"):
                try:
                    Path(str(old["path"])).unlink(missing_ok=True)
                except OSError:
                    pass
            self.attach_view_btn.setText("📷 Attach View")
            return
        snap = capture_viewport_snapshot(self.rdk, MAX_SNAPSHOT_SIDE_PX)
        if snap is None:
            self.attach_view_btn.blockSignals(True)
            self.attach_view_btn.setChecked(False)
            self.attach_view_btn.blockSignals(False)
            self.attach_view_btn.setText("📷 Attach View")
            self._show_banner("Unable to capture RoboDK viewport snapshot.", show_checkpoint_btn=False)
            return
        self._pending_snapshot = snap
        self.attach_view_btn.setText(f"📷 {snap['width']}×{snap['height']}")

    def _on_send_or_stop_clicked(self) -> None:
        if self.acp_client.is_turn_active:
            self.acp_client.cancel()
            return

        user_text = self.prompt_input.toPlainText().strip()
        if not user_text and self._pending_snapshot is None:
            return
        if not self.acp_client.session_id:
            self._show_banner("ACP session is offline or initializing; cannot send prompt yet.", show_checkpoint_btn=False)
            return

        self.poller.set_paused(True)
        self._active_checkpoint_path = None
        if self.rdk is not None:
            try:
                cp_res = self.undo_manager.create_checkpoint(self.rdk)
                if cp_res.get("created"):
                    self._active_checkpoint_path = cp_res.get("path")
                if self.undo_manager.auto_paused:
                    self._show_banner(
                        f"Large/slow station ({self.undo_manager.auto_pause_reason}): auto-undo paused.",
                        show_checkpoint_btn=True,
                    )
            except Exception:
                self._active_checkpoint_path = None
        self._refresh_undo_ui()

        blocks: list[dict[str, Any]] = []
        prompt_parts: list[str] = []
        if self.auto_context_chk.isChecked() and self._latest_selection_snapshot:
            prompt_parts.append(ctx_fmt.format_station_context(self._latest_selection_snapshot))
        if user_text:
            prompt_parts.append(user_text)

        attached = self._pending_snapshot
        if attached is not None:
            prompt_parts.append(f"[Attached RoboDK viewport PNG: {attached['width']}x{attached['height']} at {attached['path']}]")

        blocks.append({"type": "text", "text": "\n\n".join(prompt_parts)})
        if attached is not None:
            blocks.append(
                {
                    "type": "image",
                    "data": attached["base64"],
                    "mimeType": attached["mime_type"],
                }
            )
            self._pending_snapshot = None
            self.attach_view_btn.blockSignals(True)
            self.attach_view_btn.setChecked(False)
            self.attach_view_btn.blockSignals(False)
            self.attach_view_btn.setText("📷 Attach View")

        display_user = user_text or "[Viewport Snapshot]"
        self._entries.append({"role": "user", "text": display_user})
        self._thinking_raw = ""
        self._thinking_entry = {"role": "thought", "steps": [], "text": ""}
        self._entries.append(self._thinking_entry)
        self._streaming_active_entry = {"role": "assistant", "text": ""}
        self._entries.append(self._streaming_active_entry)
        self.prompt_input.clear()
        self.send_btn.setText("Stop")
        self._turn_count += 1
        self._render_transcript()

        req_id = self.acp_client.send_prompt(blocks)
        if req_id is None:
            self.poller.set_paused(False)
            self.send_btn.setText("Send")
            self._streaming_active_entry = None
            self._thinking_entry = None
            self._thinking_raw = ""
            if self._active_checkpoint_path:
                self.undo_manager.finalize_turn(self._active_checkpoint_path, False)
                self._active_checkpoint_path = None
                self._refresh_undo_ui()

    def _on_thought_chunk(self, delta: str) -> None:
        if not delta:
            return
        self._thinking_raw += delta
        steps = acp_mod.extract_major_thinking_steps(self._thinking_raw)
        if not steps:
            return
        if self._thinking_entry is None:
            self._thinking_entry = {"role": "thought", "steps": [], "text": ""}
            self._entries.append(self._thinking_entry)
        if steps != self._thinking_entry.get("steps"):
            self._thinking_entry["steps"] = steps
            self._thinking_entry["text"] = "\n".join(steps)
            if not self._render_timer.isActive():
                self._render_timer.start()

    def _on_message_chunk(self, delta: str) -> None:
        if self._streaming_active_entry is None:
            self._streaming_active_entry = {"role": "assistant", "text": ""}
            self._entries.append(self._streaming_active_entry)
        self._streaming_active_entry["text"] += delta
        if not self._render_timer.isActive():
            self._render_timer.start()

    def _on_tool_call_updated(self, event: dict[str, Any]) -> None:
        tool_id = event.get("tool_id") or ""
        title = event.get("tool_title") or "tool"
        status = event.get("tool_status") or "running"
        for entry in reversed(self._entries):
            if entry.get("role") == "tool" and tool_id and entry.get("tool_id") == tool_id:
                entry["text"] = f"[tool] {title} ({status})"
                if not self._render_timer.isActive():
                    self._render_timer.start()
                return
        self._entries.append({"role": "tool", "tool_id": tool_id, "text": f"[tool] {title} ({status})"})
        if not self._render_timer.isActive():
            self._render_timer.start()

    def _on_turn_completed(self, stop_reason: str, info: dict[str, Any]) -> None:
        self._render_timer.stop()
        self.poller.set_paused(False)
        self.send_btn.setText("Send")

        if stop_reason == "error":
            err = info.get("error") if isinstance(info.get("error"), dict) else {}
            msg = str(err.get("message") or f"Turn failed ({stop_reason})")
            self._entries.append({"role": "system", "text": f"Error: {msg}"})
        elif stop_reason == "cancelled":
            self._entries.append({"role": "system", "text": "Turn cancelled."})

        self._streaming_active_entry = None
        self._thinking_entry = None
        self._thinking_raw = ""
        if self._active_checkpoint_path:
            self.undo_manager.finalize_turn(
                self._active_checkpoint_path,
                self.acp_client.turn_had_mutating_tool,
            )
            self._active_checkpoint_path = None

        self._refresh_undo_ui()
        self._render_transcript()

    def _on_permission_requested(self, req_id: Any, params: dict[str, Any]) -> None:
        if acp_mod.should_auto_approve_permission(
            params, enabled=bool(self.settings.auto_approve_safe_tools)
        ):
            prefer_always = acp_mod.is_always_safe_robodk_tool(params)
            opt_id = (
                acp_mod.select_allow_option_id(params.get("options"), prefer_always=prefer_always)
                or ("allow_always" if prefer_always else "allow_once")
            )
            self.acp_client.respond_permission(req_id, opt_id)
            return

        dlg = PermissionPromptDialog(params, self)
        self._active_perm_dialogs.append(dlg)

        def _on_finished(res: int, d: PermissionPromptDialog = dlg, rid: Any = req_id) -> None:
            if d in self._active_perm_dialogs:
                self._active_perm_dialogs.remove(d)
            option_id = (
                d.selected_option_id
                if res == int(QtWidgets.QDialog.DialogCode.Accepted)
                else None
            )
            self.acp_client.respond_permission(rid, option_id)
            d.deleteLater()

        dlg.finished.connect(_on_finished)
        dlg.open()

    def _on_acp_error(self, message: str) -> None:
        self._entries.append({"role": "system", "text": message})
        self._render_transcript()

    def _on_undo_clicked(self) -> None:
        if self.rdk is None:
            return
        res = self.undo_manager.undo_last_turn(self.rdk)
        self._refresh_undo_ui()
        if res.get("restored"):
            removed = int(res.get("removed_count", 0))
            restored = int(res.get("restored_count", 0))
            missing = int(res.get("missing_deleted_count", 0))
            msg = f"Undid last turn in-place (removed {removed} added, restored {restored} items)."
            if missing > 0:
                msg += f" ({missing} deleted items require import_scene_json to recreate.)"
            self._show_banner(msg, show_checkpoint_btn=False)

    def _on_manual_checkpoint(self) -> None:
        if self.rdk is None:
            return
        res = self.undo_manager.create_checkpoint(self.rdk, force=True)
        if res.get("created"):
            self._show_banner("Manual checkpoint saved.", show_checkpoint_btn=False)
        self._refresh_undo_ui()

    def _on_new_session_clicked(self) -> None:
        self._entries.clear()
        self._streaming_active_entry = None
        self._thinking_entry = None
        self._thinking_raw = ""
        self._turn_count = 0
        self._render_transcript()
        self.acp_client.new_session()

    def _on_settings_clicked(self) -> None:
        s = copilot_settings.Settings()
        if self.rdk is not None:
            try:
                s.Load(self.rdk)
            except Exception:
                pass
        if s.ShowUI("Antigravity Copilot Settings"):
            self.settings = s
            self.undo_manager.set_limits(float(s.undo_max_mb), float(s.undo_max_ms))
            cmd_changed = (
                s.acp_command != self.acp_client._command
                or s.get_acp_args_list() != self.acp_client._args
            )
            self.acp_client.configure(command=s.acp_command, args=s.get_acp_args_list())
            if cmd_changed:
                self.acp_client.stop()
                self.acp_client.start()
            else:
                self.acp_client.set_permission_mode("auto" if s.auto_approve_safe_tools else "default")
                model_id = s.fast_model if self._model_mode == "fast" else s.deep_model
                self.acp_client.set_model_mode(model_id, thought_level=self._desired_thought_level())

    def _show_banner(self, text: str, *, show_checkpoint_btn: bool) -> None:
        self.banner_label.setText(text)
        self.banner_action_btn.setVisible(show_checkpoint_btn)
        self.banner_frame.setVisible(True)

    def _refresh_undo_ui(self) -> None:
        count = self.undo_manager.checkpoint_count
        self.undo_btn.setEnabled(count > 0 and not self.acp_client.is_turn_active)
        self.undo_btn.setToolTip(
            f"Revert previous turn in-place without rdk.Save ({count}/{self.undo_manager.max_checkpoints} available)"
        )
        self._update_session_stats()

    def _update_session_stats(self) -> None:
        total_bytes = sum(len(e.get("text", "").encode("utf-8")) for e in self._entries)
        kb = total_bytes / 1024.0
        self.stats_label.setText(
            f"Turns: {self._turn_count} | Transcript: {kb:.1f} KB | Undo: {self.undo_manager.checkpoint_count}/{self.undo_manager.max_checkpoints}"
        )

    def _render_transcript(self) -> None:
        t = self._palette_tokens()
        chunks: list[str] = []
        for entry in self._entries:
            role = entry.get("role", "assistant")
            text = entry.get("text", "")
            if not text and role == "assistant":
                continue
            if role == "user":
                chunks.append(
                    f'<div style="margin:6px 0;padding:5px 7px;border-left:3px solid {t["accent"]};">'
                    f'<div style="font-size:8pt;color:{t["muted"]};margin-bottom:2px;">You</div>'
                    f'<div>{html.escape(text).replace(chr(10), "<br>")}</div></div>'
                )
            elif role == "thought":
                steps = entry.get("steps") or []
                if not steps:
                    continue
                items_html = "".join(
                    f'<div style="margin:1px 0 1px 8px;">• {html.escape(str(step))}</div>'
                    for step in steps
                )
                chunks.append(
                    f'<div style="margin:4px 0;padding:4px 7px;border-left:2px solid {t["border"]};'
                    f'font-size:8.3pt;color:{t["muted"]};">'
                    f'<div style="font-weight:600;margin-bottom:1px;">▸ Thinking</div>'
                    f'{items_html}</div>'
                )
            elif role == "tool":
                chunks.append(
                    f'<div style="margin:2px 0;font-family:Consolas,monospace;font-size:8.5pt;color:{t["muted"]};">'
                    f'{html.escape(text)}</div>'
                )
            elif role == "system":
                chunks.append(
                    f'<div style="margin:4px 0;font-size:8.5pt;color:{t["muted"]};font-style:italic;">'
                    f'{html.escape(text)}</div>'
                )
            else:
                body_html = _markdown_to_html_fragment(text, dark=self._is_dark)
                chunks.append(
                    f'<div style="margin:6px 0;padding:4px 2px;">'
                    f'<div style="font-size:8pt;color:{t["muted"]};margin-bottom:2px;">Copilot</div>'
                    f'<div>{body_html}</div></div>'
                )

        scrollbar = self.transcript_view.verticalScrollBar()
        at_bottom = scrollbar.value() >= max(0, scrollbar.maximum() - 16)
        self.transcript_view.setHtml(
            f'<div style="font-family:\'Segoe UI\',sans-serif;font-size:9pt;color:{t["text"]};">'
            + "".join(chunks)
            + "</div>"
        )
        if at_bottom:
            scrollbar.setValue(scrollbar.maximum())
        self._update_session_stats()

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        for timer in (self._render_timer, self._app_poll_timer, self._watchdog_timer, self._snap_timer):
            timer.stop()

        if self._app_watcher is not None and self._app_watcher.param_name and self.rdk is not None:
            try:
                self.rdk.setParam(self._app_watcher.param_name, "0")
            except Exception:
                pass

        self.poller.requestInterruption()
        self.poller.wait(1500)

        self.acp_client.stop()
        self.undo_manager.cleanup()
        snap_dir = Path(tempfile.gettempdir()) / "robodk_copilot_snapshots"
        if snap_dir.exists():
            import shutil

            shutil.rmtree(snap_dir, ignore_errors=True)

        if self._job_object is not None:
            self._job_object.close()

        if self._local_server is not None:
            self._local_server.close()

        super().closeEvent(event)
        if self._quit_on_close:
            app = QtWidgets.QApplication.instance()
            if app is not None:
                app.quit()


def _ActionUnchecked() -> None:
    rdk = robolink.Robolink(robodk_path="")
    port = resolve_robodk_port(rdk)
    send_ipc_command(port, "CLOSE")
    roboapps.Exit(0)


def _ActionChecked() -> None:
    _install_crash_logger()
    rdk = robolink.Robolink(robodk_path="")
    connected = bool(rdk._is_connected())
    port = resolve_robodk_port(rdk)
    host = getattr(rdk, "IP", "localhost") or "localhost"

    app = roboapps.get_qt_app(robodk_icon=True, robodk_theme=True, RDK=rdk if connected else None)
    # CRITICAL: Main window uses Qt.Tool flag; without this, closing any child QDialog
    # (PermissionPromptDialog / Settings) causes Qt to quit the whole app immediately!
    app.setQuitOnLastWindowClosed(False)
    if send_ipc_command(port, "RAISE"):
        roboapps.Exit(0)
        return

    server_name = local_server_name(port)
    QtNetwork.QLocalServer.removeServer(server_name)
    server = QtNetwork.QLocalServer()
    server.listen(server_name)

    watcher = roboapps.RunApplication(rdk) if connected else None
    window = AntigravityCopilotWindow(
        rdk=rdk if connected else None,
        port=port,
        host=host,
        local_server=server,
        app_watcher=watcher,
        start_background=True,
        quit_on_close=True,
    )
    window.show()
    window.attach_and_position_window()
    sys.exit(app.exec())


def runmain() -> None:
    """Entrypoint invoked by RoboDK Add-in loader (supports Checkable lifecycle)."""
    if roboapps.Unchecked():
        _ActionUnchecked()
    else:
        roboapps.SkipKill()
        _ActionChecked()


if __name__ == "__main__":
    runmain()
