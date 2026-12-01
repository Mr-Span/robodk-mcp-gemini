"""Unit and integration tests for Antigravity Copilot Add-in core modules."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from xml.etree import ElementTree as ET

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore, QtGui, QtNetwork, QtWidgets

ADDIN_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = ADDIN_ROOT.parent
if str(ADDIN_ROOT) not in sys.path:
    sys.path.insert(0, str(ADDIN_ROOT))

import AntigravityCopilot as copilot_app
import Settings as copilot_settings
import _acp_client as acp_mod
import _context_formatter as ctx_fmt
import _selection_poller as poller_mod
import _undo_manager as undo_mod
import _win32_utils as win32_utils


def _ensure_qt_app() -> QtWidgets.QApplication:
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication([])
    return app


def _pump_until(predicate, timeout_s: float = 5.0) -> bool:
    app = _ensure_qt_app()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 20)
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class FakeStationItem:
    def __init__(self, valid: bool = True, item_id: int = 1, name: str = "DemoStation") -> None:
        self._valid = valid
        self.item = item_id
        self._name = name

    def Valid(self, _check_deleted: bool = False) -> bool:
        return self._valid

    def Name(self) -> str:
        return self._name

    def Type(self) -> int:
        return 1


class FakeSceneItem:
    """In-memory RoboDK Item mock supporting in-place Undo tests."""

    def __init__(self, item_id: int, name: str, itype: int, parent=None, pose=None, joints=None) -> None:
        from robodk import robomath

        self.item = item_id
        self._name = name
        self._type = itype
        self._parent = parent
        self._visible = True
        self._valid = True
        self._pose = robomath.TxyzRxyz_2_Pose(pose or [0, 0, 0, 0, 0, 0])
        self._joints = list(joints) if joints is not None else []
        self.deleted = False

    def Valid(self, _check_deleted: bool = False) -> bool:
        return self._valid and not self.deleted

    def Type(self) -> int:
        return self._type

    def Name(self) -> str:
        return self._name

    def setName(self, name: str) -> None:
        self._name = name

    def Parent(self):
        return self._parent or FakeStationItem(False, 0, "")

    def setParent(self, parent) -> None:
        self._parent = parent

    def Visible(self) -> bool:
        return self._visible

    def setVisible(self, vis: int) -> None:
        self._visible = bool(vis)

    def Pose(self):
        return self._pose

    def setPose(self, mat) -> None:
        self._pose = mat

    def Joints(self):
        class _J:
            def __init__(self, vals):
                self._vals = vals

            def list(self):
                return list(self._vals)

        return _J(self._joints)

    def setJoints(self, vals) -> None:
        self._joints = list(vals)

    def Delete(self) -> None:
        self.deleted = True
        self._valid = False


class FakeRDK:
    """Minimal RoboDK mock supporting license-free UndoManager and viewport snapshot tests."""

    def __init__(
        self,
        *,
        orig_file: str = "C:/Stations/cell.rdk",
        save_bytes: bytes = b"RDK-DATA",
        save_delay_s: float = 0.0,
        snapshot_size: tuple[int, int] = (2560, 1440),
        fail_add_file: bool = False,
        fail_item_list_on_undo: bool = False,
    ) -> None:
        self.orig_file = orig_file
        self.save_bytes = save_bytes
        self.save_delay_s = save_delay_s
        self.snapshot_size = snapshot_size
        self.fail_add_file = fail_add_file
        self.fail_item_list_on_undo = fail_item_list_on_undo
        self.calls: list[tuple[str, object]] = []
        self.station = FakeStationItem(True, 1, "DemoStation")
        self.scene_items: list[Any] = [self.station]

    def ActiveStation(self) -> FakeStationItem:
        return self.station

    def ItemList(self) -> list[Any]:
        if self.save_delay_s > 0:
            time.sleep(self.save_delay_s)
        if self.fail_item_list_on_undo and ("Render", False) in self.calls:
            raise RuntimeError("Simulated ItemList failure")
        return [it for it in self.scene_items if it.Valid()]

    def getParam(self, name: str) -> str:
        if name == "FILE_OPENSTATION":
            return self.orig_file
        return ""

    def Save(self, filename: str, _station=0) -> None:
        self.calls.append(("Save", filename))
        raise AssertionError("UndoManager must NEVER call rdk.Save() (breaks RoboDK Free license)!")

    def Render(self, flag: bool = True) -> None:
        self.calls.append(("Render", flag))

    def CloseStation(self) -> None:
        self.calls.append(("CloseStation", None))

    def AddFile(self, filename: str, _parent=0) -> FakeStationItem:
        self.calls.append(("AddFile", filename))
        if self.fail_add_file:
            raise RuntimeError("Simulated AddFile failure")
        return FakeStationItem(True)

    def Command(self, cmd: str, value: str = "") -> str:
        self.calls.append(("Command", (cmd, value)))
        if cmd == "Snapshot":
            w, h = self.snapshot_size
            img = QtGui.QImage(w, h, QtGui.QImage.Format.Format_RGB32)
            img.fill(QtGui.QColor("#2563EB"))
            img.save(value, "PNG")
            return "OK"
        return ""


class ContextFormatterTests(unittest.TestCase):
    def test_sanitize_name_strips_controls_and_caps_120(self) -> None:
        raw = "Robot\r\n\t\x00\x1f  Arm_" + ("X" * 200)
        cleaned = ctx_fmt.sanitize_name(raw)
        self.assertEqual(len(cleaned), 120)
        self.assertNotIn("\n", cleaned)
        self.assertNotIn("\r", cleaned)
        self.assertNotIn("\t", cleaned)
        self.assertNotIn("\x00", cleaned)
        self.assertTrue(cleaned.startswith("Robot Arm_"))

    def test_excludes_notes_and_python_bodies(self) -> None:
        raw_state = {
            "station_id": "42",
            "station_name": "WeldCell\n#1",
            "selected_items": [
                {
                    "item_id": "101",
                    "name": "SetupNotes",
                    "type": 22,
                    "parent": "WeldCell",
                    "body": "SECRET PROMPT INJECTION",
                    "html": "<p>SECRET HTML</p>",
                },
                {
                    "item_id": "102",
                    "name": "MacroScript",
                    "type": 10,
                    "parent": "WeldCell",
                    "code": "import os; print('SHOULD NOT LEAK')",
                    "script": "SECRET SCRIPT",
                },
            ],
            "counts_by_type": {"notes": 1, "python": 1},
            "top_level_skeleton": [
                {"item_id": "101", "name": "SetupNotes", "type": 22, "body": "LEAK"}
            ],
        }
        env = ctx_fmt.format_station_context(raw_state)
        self.assertTrue(env.startswith(ctx_fmt.CONTEXT_START_DELIMITER))
        self.assertTrue(env.endswith(ctx_fmt.CONTEXT_END_DELIMITER))
        self.assertNotIn("SECRET PROMPT INJECTION", env)
        self.assertNotIn("SECRET HTML", env)
        self.assertNotIn("SHOULD NOT LEAK", env)
        self.assertNotIn("SECRET SCRIPT", env)
        parsed = ctx_fmt.extract_context_json(env)
        self.assertEqual(parsed["station_id"], "42")
        self.assertEqual(parsed["station_name"], "WeldCell #1")
        self.assertEqual(parsed["selected_items"][0]["type"], "notes")
        self.assertEqual(parsed["selected_items"][1]["type"], "python")

    def test_enforces_2800_char_cap_and_truncated_flag(self) -> None:
        huge_selected = [
            {
                "item_id": str(1000 + i),
                "name": f"Target_{i}_" + ("A" * 130),
                "type": 6,
                "parent": "Frame_" + ("B" * 100),
                "pose_abs_xyzrxyz": [100.1234, 200.5678, 300.9, 1.1, 2.2, 3.3],
                "bounding_box_world": {"min": [0, 0, 0], "max": [100, 100, 100]},
                "joints": [0.0, -90.0, 90.0, 0.0, 90.0, 0.0],
            }
            for i in range(40)
        ]
        huge_skeleton = [
            {"item_id": str(2000 + i), "name": f"Node_{i}_" + ("Z" * 110), "type": 5}
            for i in range(60)
        ]
        env = ctx_fmt.format_station_context(
            {
                "station_id": "999",
                "station_name": "MassiveStation_" + ("S" * 150),
                "selected_items": huge_selected,
                "counts_by_type": {f"type_{i}": i for i in range(30)},
                "top_level_skeleton": huge_skeleton,
            }
        )
        self.assertLessEqual(len(env), 2800)
        parsed = ctx_fmt.extract_context_json(env)
        self.assertTrue(parsed.get("truncated"))
        self.assertEqual(parsed["station_id"], "999")
        self.assertGreaterEqual(len(parsed["selected_items"]), 1)


class AcpClientTests(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_qt_app()
        self.temp_dir = Path(tempfile.mkdtemp(prefix="rdk_acp_test_"))
        self.mock_server = self.temp_dir / "mock_acp.py"
        self.mock_server.write_text(
            textwrap.dedent(
                """
                import json, os, sys

                session_counter = 0
                reject_config = "--reject-config" in sys.argv
                ask_permission = "--ask-permission" in sys.argv
                advertise_models = "--advertise-models" in sys.argv

                def send(obj):
                    sys.stdout.write(json.dumps(obj) + "\\n")
                    sys.stdout.flush()

                for line in sys.stdin:
                    line = line.strip()
                    if not line:
                        continue
                    msg = json.loads(line)
                    method = msg.get("method")
                    req_id = msg.get("id")
                    params = msg.get("params") or {}

                    if method == "initialize":
                        send({
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "protocolVersion": 1,
                                "agentInfo": {
                                    "name": "mock-acp",
                                    "port": os.environ.get("ROBODK_PORT", ""),
                                    "host": os.environ.get("ROBODK_HOST", ""),
                                },
                            },
                        })
                    elif method == "session/new":
                        session_counter += 1
                        res_obj = {"sessionId": f"sess-{session_counter}"}
                        if advertise_models:
                            res_obj["configOptions"] = [
                                {
                                    "id": "model",
                                    "options": [
                                        {"value": "gemini-4-neon", "name": "Gemini 4 Neon"},
                                        {"value": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen"},
                                    ],
                                }
                            ]
                        send({
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": res_obj,
                        })
                    elif method == "session/set_config_option":
                        val = params.get("value")
                        if reject_config:
                            send({
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {"code": -32601, "message": "Unsupported set_config_option"},
                            })
                        elif val == "nonexistent-model" or (advertise_models and val not in ("gemini-4-neon", "gemini-4-hydrogen")):
                            send({
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {"code": -32602, "message": f"Unknown model ID: {val}"},
                            })
                        else:
                            send({
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {"configOptions": [{"id": "model", "currentValue": val}]},
                            })
                    elif method == "session/prompt":
                        sid = params.get("sessionId")
                        prompt_text = ""
                        for blk in params.get("prompt") or []:
                            if isinstance(blk, dict) and blk.get("type") == "text":
                                prompt_text += blk.get("text", "")

                        if "CANCEL_TEST" in prompt_text:
                            send({
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": sid,
                                    "update": {
                                        "sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": "Partial..."},
                                    },
                                },
                            })
                            # Wait for session/cancel notification
                            while True:
                                next_line = sys.stdin.readline()
                                if not next_line:
                                    break
                                cancel_msg = json.loads(next_line)
                                if cancel_msg.get("method") == "session/cancel":
                                    send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})
                                    break
                            continue

                        if ask_permission:
                            send({
                                "jsonrpc": "2.0",
                                "id": "perm-1",
                                "method": "session/request_permission",
                                "params": {
                                    "sessionId": sid,
                                    "toolCall": {"title": "add_target", "kind": "edit", "rawInput": {"name": "T1"}},
                                    "options": [
                                        {"optionId": "allow_once", "name": "Allow Once", "kind": "allow_once"},
                                        {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
                                    ],
                                },
                            })
                            perm_reply = json.loads(sys.stdin.readline())
                            outcome = ((perm_reply.get("result") or {}).get("outcome") or {})
                            chosen = outcome.get("optionId") or outcome.get("outcome")
                            send({
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": sid,
                                    "sessionUpdate": "agent_message_chunk",
                                    "text": f"[perm={chosen}] ",
                                },
                            })

                        send({
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {
                                    "sessionUpdate": "tool_call",
                                    "toolCallId": "tc-1",
                                    "title": "get_item_details",
                                    "kind": "read",
                                    "status": "in_progress",
                                },
                            },
                        })
                        send({
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {
                                    "sessionUpdate": "tool_call_update",
                                    "toolCallId": "tc-1",
                                    "title": "get_item_details",
                                    "kind": "read",
                                    "status": "completed",
                                },
                            },
                        })
                        send({
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {
                                    "sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": f"Echo port={os.environ.get('ROBODK_PORT')}"},
                                },
                            },
                        })
                        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
                """
            ).strip()
            + "\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_handshake_prompt_streaming_permission_and_cancel(self) -> None:
        job = win32_utils.JobObject() if win32_utils.IS_WINDOWS else None
        client = acp_mod.AcpClient(
            command=sys.executable,
            args=[str(self.mock_server), "--ask-permission"],
            robodk_port=20555,
            robodk_host="127.0.0.1",
            job_object=job,
        )
        sessions: list[str] = []
        chunks: list[str] = []
        tools: list[dict] = []
        turns: list[tuple[str, dict]] = []
        configs: list[dict] = []

        client.session_ready.connect(lambda sid, _meta: sessions.append(sid))
        client.message_chunk.connect(chunks.append)
        client.tool_call_updated.connect(tools.append)
        client.turn_completed.connect(lambda reason, info: turns.append((reason, info)))
        client.config_updated.connect(configs.append)
        client.permission_requested.connect(lambda req_id, _params: client.respond_permission(req_id, "allow_once"))

        try:
            self.assertTrue(client.start())
            self.assertTrue(_pump_until(lambda: len(sessions) == 1))
            self.assertEqual(sessions[0], "sess-1")

            client.set_model_mode("pro")
            self.assertTrue(_pump_until(lambda: len(configs) == 1))

            client.send_prompt([{"type": "text", "text": "Inspect robot"}])
            self.assertTrue(_pump_until(lambda: len(turns) == 1))
            self.assertEqual(turns[0][0], "end_turn")
            self.assertEqual("".join(chunks), "[perm=allow_once] Echo port=20555")
            self.assertFalse(client.turn_had_mutating_tool)
            self.assertGreaterEqual(len(tools), 2)

            chunks.clear()
            turns.clear()
            client.send_prompt([{"type": "text", "text": "CANCEL_TEST"}])
            self.assertTrue(_pump_until(lambda: "Partial..." in "".join(chunks)))
            self.assertTrue(client.cancel())
            self.assertTrue(_pump_until(lambda: len(turns) == 1))
            self.assertEqual(turns[0][0], "cancelled")
        finally:
            client.stop()
            if job is not None:
                job.close()

    def test_set_config_option_fallback_starts_fresh_session(self) -> None:
        client = acp_mod.AcpClient(
            command=sys.executable,
            args=[str(self.mock_server), "--reject-config"],
            robodk_port=20500,
        )
        sessions: list[str] = []
        client.session_ready.connect(lambda sid, _meta: sessions.append(sid))
        try:
            self.assertTrue(client.start())
            self.assertTrue(_pump_until(lambda: len(sessions) == 1))
            client.set_model_mode("pro")
            self.assertTrue(_pump_until(lambda: len(sessions) == 2))
            self.assertEqual(sessions, ["sess-1", "sess-2"])
        finally:
            client.stop()

    def test_missing_cli_reports_no_cli(self) -> None:
        client = acp_mod.AcpClient(command="definitely_nonexistent_agy_cli_xyz", args=["acp"])
        statuses: list[tuple[str, str]] = []
        client.status_changed.connect(lambda state, msg: statuses.append((state, msg)))
        self.assertFalse(client.start())
        self.assertEqual(statuses[-1][0], "no_cli")

    def test_normalize_session_update_flat_and_nested_shapes(self) -> None:
        nested = acp_mod.normalize_session_update(
            {
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": [{"type": "text", "text": "hello "}],
                },
            }
        )
        self.assertEqual(nested["kind"], "agent_message_chunk")
        self.assertEqual(nested["text"], "hello ")

        flat = acp_mod.normalize_session_update(
            {
                "sessionId": "s1",
                "sessionUpdate": "current_mode_update",
                "currentModeId": "architect",
            }
        )
        self.assertEqual(flat["kind"], "current_mode_update")
        self.assertEqual(flat["mode_id"], "architect")

    def test_permission_cancel_roundtrip(self) -> None:
        client = acp_mod.AcpClient(
            command=sys.executable,
            args=[str(self.mock_server), "--ask-permission"],
            robodk_port=20500,
        )
        sessions: list[str] = []
        chunks: list[str] = []
        turns: list[tuple[str, dict]] = []
        client.session_ready.connect(lambda sid, _meta: sessions.append(sid))
        client.message_chunk.connect(chunks.append)
        client.turn_completed.connect(lambda reason, info: turns.append((reason, info)))
        client.permission_requested.connect(lambda req_id, _params: client.respond_permission(req_id, None))
        try:
            self.assertTrue(client.start())
            self.assertTrue(_pump_until(lambda: len(sessions) == 1))
            client.send_prompt([{"type": "text", "text": "Try write"}])
            self.assertTrue(_pump_until(lambda: len(turns) == 1))
            self.assertIn("[perm=cancelled]", "".join(chunks))
        finally:
            client.stop()

    def test_unknown_model_error_preserves_session_without_loop(self) -> None:
        client = acp_mod.AcpClient(
            command=sys.executable,
            args=[str(self.mock_server)],
            robodk_port=20500,
        )
        sessions: list[str] = []
        errors: list[str] = []
        client.session_ready.connect(lambda sid, _meta: sessions.append(sid))
        client.error_occurred.connect(errors.append)
        try:
            self.assertTrue(client.start())
            self.assertTrue(_pump_until(lambda: len(sessions) == 1))
            client.set_model_mode("nonexistent-model")
            self.assertTrue(_pump_until(lambda: len(errors) == 1))
            _pump_until(lambda: False, timeout_s=0.15)
            self.assertEqual(sessions, ["sess-1"])
            self.assertEqual(client.session_id, "sess-1")
            self.assertIn("Unknown model ID", errors[0])
        finally:
            client.stop()

    def test_legacy_model_aliases_map_to_advertised_agy_models(self) -> None:
        client = acp_mod.AcpClient(
            command=sys.executable,
            args=[str(self.mock_server), "--advertise-models"],
            robodk_port=20500,
        )
        sessions: list[str] = []
        configs: list[dict] = []
        errors: list[str] = []
        client.session_ready.connect(lambda sid, _meta: sessions.append(sid))
        client.config_updated.connect(configs.append)
        client.error_occurred.connect(errors.append)
        try:
            self.assertTrue(client.start())
            self.assertTrue(_pump_until(lambda: len(sessions) == 1))
            client.set_model_mode("flash", allow_fallback=False)
            self.assertTrue(_pump_until(lambda: len(configs) == 1))
            self.assertEqual(configs[0]["configOptions"][0]["currentValue"], "gemini-4-hydrogen")

            client.set_model_mode("pro")
            self.assertTrue(_pump_until(lambda: len(configs) == 2))
            self.assertEqual(configs[1]["configOptions"][0]["currentValue"], "gemini-4-neon")
            self.assertEqual(errors, [])
            self.assertEqual(sessions, ["sess-1"])
        finally:
            client.stop()

    def test_resolve_acp_command_finds_localappdata_agy_without_path(self) -> None:
        fake_local = self.temp_dir / "localappdata"
        agy_exe = fake_local / "agy" / "bin" / "agy.exe"
        agy_exe.parent.mkdir(parents=True, exist_ok=True)
        agy_exe.write_bytes(b"")

        old_path = os.environ.get("PATH")
        old_local = os.environ.get("LOCALAPPDATA")
        try:
            os.environ["PATH"] = ""
            os.environ["LOCALAPPDATA"] = str(fake_local)
            resolved = acp_mod.resolve_acp_command("agy", ["acp"])
            if sys.platform == "win32":
                self.assertEqual(resolved, (str(agy_exe), ["acp"]))
        finally:
            if old_path is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = old_path
            if old_local is None:
                os.environ.pop("LOCALAPPDATA", None)
            else:
                os.environ["LOCALAPPDATA"] = old_local


class UndoManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp(prefix="rdk_undo_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_ring_buffer_max_5_and_discard_readonly_turn(self) -> None:
        from robodk import robomath

        rdk = FakeRDK()
        frame = FakeSceneItem(10, "WorkTable", 3, parent=rdk.station, pose=[500, 0, 200, 0, 0, 0])
        robot1 = FakeSceneItem(11, "UR10_A", 2, parent=rdk.station, joints=[0, -90, 90, 0, 90, 0])
        robot2 = FakeSceneItem(12, "UR10_B", 2, parent=rdk.station, joints=[10, -80, 80, 0, 90, 0])
        rdk.scene_items.extend([frame, robot1, robot2])

        mgr = undo_mod.UndoManager(undo_dir=self.temp_dir / "undo", max_checkpoints=5)

        # Read-only turn discards checkpoint immediately (and NEVER calls rdk.Save!)
        cp_ro = mgr.create_checkpoint(rdk)
        self.assertTrue(cp_ro["created"])
        self.assertTrue(Path(cp_ro["path"]).exists())
        discarded = mgr.finalize_turn(cp_ro["path"], had_mutating_tool_call=False)
        self.assertTrue(discarded)
        self.assertFalse(Path(cp_ro["path"]).exists())
        self.assertEqual(mgr.checkpoint_count, 0)

        # Create 7 mutating checkpoints -> ring buffer caps at 5
        created_paths: list[Path] = []
        for _ in range(7):
            cp = mgr.create_checkpoint(rdk)
            self.assertTrue(cp["created"])
            mgr.finalize_turn(cp["path"], had_mutating_tool_call=True)
            created_paths.append(Path(cp["path"]))

        self.assertEqual(mgr.checkpoint_count, 5)
        self.assertFalse(created_paths[0].exists())
        self.assertFalse(created_paths[1].exists())
        for p in created_paths[2:]:
            self.assertTrue(p.exists())

        # Mutate the scene after last checkpoint: move frame, change robot2 joints, add a new item
        frame.setName("RenamedTable")
        frame.setPose(robomath.TxyzRxyz_2_Pose([999, 0, 0, 0, 0, 0]))
        robot2.setJoints([45, -45, 45, 0, 0, 0])
        added = FakeSceneItem(99, "TempAdded", 3, parent=rdk.station)
        rdk.scene_items.append(added)

        res = mgr.undo_last_turn(rdk)
        self.assertTrue(res["restored"])
        self.assertEqual(res["removed_count"], 1)
        self.assertEqual(res["restored_count"], 3)
        self.assertTrue(added.deleted)
        self.assertEqual(frame.Name(), "WorkTable")
        self.assertEqual([round(v, 1) for v in robomath.Pose_2_TxyzRxyz(frame.Pose())[:3]], [500.0, 0.0, 200.0])
        self.assertEqual(robot2.Joints().list(), [10.0, -80.0, 80.0, 0.0, 90.0, 0.0])
        self.assertIn(("Render", False), rdk.calls)
        self.assertNotIn(("CloseStation", None), rdk.calls)
        self.assertIn(("Render", True), rdk.calls)
        self.assertEqual(mgr.checkpoint_count, 4)

        mgr.cleanup()
        self.assertFalse((self.temp_dir / "undo").exists())

    def test_max_total_bytes_cap_evicts_older_checkpoints(self) -> None:
        rdk = FakeRDK()
        for i in range(6):
            rdk.scene_items.append(FakeSceneItem(100 + i, f"Frame_{i}_" + ("X" * 40), 3, parent=rdk.station))
        probe_bytes = len(json.dumps(undo_mod.capture_scene_state(rdk)).encode("utf-8"))
        cap = int(probe_bytes * 2.4)
        mgr = undo_mod.UndoManager(
            undo_dir=self.temp_dir / "undo_cap",
            max_checkpoints=5,
            max_total_bytes=cap,
            max_file_mb=15.0,
            max_save_ms=1000.0,
        )
        for _ in range(4):
            cp = mgr.create_checkpoint(rdk)
            self.assertTrue(cp["created"])
        self.assertLessEqual(mgr.total_bytes, cap)
        self.assertEqual(mgr.checkpoint_count, 2)

    def test_auto_pause_on_size_or_duration_and_render_finally(self) -> None:
        rdk = FakeRDK(save_delay_s=0.05, fail_item_list_on_undo=True)
        rdk.scene_items.append(FakeSceneItem(10, "BigFrame", 3, parent=rdk.station))
        mgr = undo_mod.UndoManager(
            undo_dir=self.temp_dir / "undo2",
            max_file_mb=0.0001,  # triggers auto_pause (> ~105 bytes)
            max_save_ms=10.0,
        )
        cp1 = mgr.create_checkpoint(rdk)
        self.assertTrue(cp1["created"])
        self.assertTrue(mgr.auto_paused)

        cp2 = mgr.create_checkpoint(rdk)
        self.assertFalse(cp2["created"])
        self.assertTrue(cp2["skipped_auto_paused"])

        # Manual override works even when auto_paused
        cp3 = mgr.create_checkpoint(rdk, force=True)
        self.assertTrue(cp3["created"])
        self.assertFalse(mgr.auto_paused)

        with self.assertRaises(RuntimeError):
            mgr.undo_last_turn(rdk)
        self.assertEqual(rdk.calls[-1], ("Render", True))


class SelectionPollerTests(unittest.TestCase):
    def test_collect_station_snapshot_converts_ids_to_str_and_skips_bodies(self) -> None:
        class FakeItem:
            def __init__(self, item_ptr: int, name: str, itype: int, parent=None, bbox=None) -> None:
                self.item = item_ptr
                self._name = name
                self._type = itype
                self._parent = parent
                self._bbox = bbox

            def Valid(self, _check_deleted: bool = False) -> bool:
                return self.item != 0

            def Type(self) -> int:
                return self._type

            def Name(self) -> str:
                return self._name

            def Parent(self):
                return self._parent or FakeItem(0, "", -1)

            def Childs(self):
                return []

            def setParam(self, param: str):
                if param in ("HTML", "Code"):
                    raise AssertionError(f"Must never read {param} body!")
                if param == "BoundingBox":
                    return self._bbox
                return ""

        class FakePollerRDK:
            def __init__(self) -> None:
                self.station = FakeItem(9000000000001, "MainCell", 1)
                self.notes = FakeItem(9000000000002, "Notes1", 22, parent=self.station)
                self.py = FakeItem(9000000000003, "PyProg", 10, parent=self.station)
                self.obj = FakeItem(9000000000004, "Table", 5, parent=self.station, bbox={"min": [0, 0, 0], "max": [1, 1, 1]})
                self.station.Childs = lambda: [self.notes, self.py, self.obj]

            def ActiveStation(self):
                return self.station

            def Selection(self):
                return [self.notes, self.py, self.obj]

            def ItemList(self):
                return [self.notes, self.py, self.obj]

        snap = poller_mod.collect_station_snapshot(FakePollerRDK())
        self.assertIsInstance(snap["station_id"], str)
        self.assertEqual(snap["station_id"], "9000000000001")
        self.assertEqual(len(snap["selected_items"]), 3)
        for item in snap["selected_items"]:
            self.assertIsInstance(item["item_id"], str)
        self.assertEqual(snap["selected_items"][2]["bounding_box_world"], {"min": [0, 0, 0], "max": [1, 1, 1]})

        poller = poller_mod.SelectionPoller(port=20598)
        self.assertFalse(poller.is_paused())
        poller.set_paused(True)
        self.assertTrue(poller.is_paused())


class Win32UtilsTests(unittest.TestCase):
    @unittest.skipUnless(win32_utils.IS_WINDOWS, "Windows-specific Job Object test")
    def test_job_object_assigns_and_kills_on_close(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        job = win32_utils.JobObject()
        try:
            self.assertIsNotNone(job.handle)
            self.assertTrue(win32_utils.is_pid_alive(proc.pid))
            self.assertTrue(job.assign_pid(proc.pid))
            job.close()
            exit_code = proc.wait(timeout=3.0)
            self.assertIsNotNone(exit_code)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)
            job.close()


class ManifestAndUiTests(unittest.TestCase):
    def test_manifest_lists_every_shipped_file(self) -> None:
        manifest_path = PACKAGE_ROOT / "manifest.xml"
        self.assertTrue(manifest_path.exists())
        root = ET.parse(manifest_path).getroot()
        assets = {
            el.text.strip()
            for el in root.iter()
            if el.tag.split("}")[-1] == "asset" and el.text
        }
        expected = {
            "/AntigravityCopilot/" + p.relative_to(ADDIN_ROOT).as_posix()
            for p in ADDIN_ROOT.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        }
        self.assertEqual(assets, expected)

    def test_settings_defaults_and_ui_snapshot_downscale_ipc_and_undo(self) -> None:
        _ensure_qt_app()
        s = copilot_settings.Settings()
        self.assertEqual(s.acp_command, "agy")
        self.assertEqual(s.acp_args, "acp")
        self.assertEqual(s.fast_model, "gemini-4-hydrogen")
        self.assertEqual(s.deep_model, "gemini-4-neon")
        self.assertFalse(s.experimental_embed_window)
        self.assertEqual(s.undo_max_mb, 15)
        self.assertEqual(s.undo_max_ms, 400)

        rdk = FakeRDK(snapshot_size=(2560, 1440))
        snap = copilot_app.capture_viewport_snapshot(rdk, max_side=1280)
        self.assertIsNotNone(snap)
        self.assertLessEqual(max(snap["width"], snap["height"]), 1280)
        self.assertEqual((snap["width"], snap["height"]), (1280, 720))
        if Path(snap["path"]).exists():
            Path(snap["path"]).unlink()

        test_port = 20599
        srv_name = copilot_app.local_server_name(test_port)
        QtNetwork.QLocalServer.removeServer(srv_name)
        srv = QtNetwork.QLocalServer()
        self.assertTrue(srv.listen(srv_name))

        win = copilot_app.AntigravityCopilotWindow(
            rdk=rdk,
            port=test_port,
            settings=s,
            local_server=srv,
            start_background=False,
        )
        try:
            win.acp_client._session_id = "sess-ui"
            win.acp_client._process = QtCore.QProcess(win)
            win.attach_view_btn.setChecked(True)
            self.assertTrue(win.attach_view_btn.isChecked())
            self.assertIsNotNone(win._pending_snapshot)
            win.acp_client.is_running = lambda: True  # type: ignore[method-assign]
            sent_payloads: list[list[dict]] = []
            win.acp_client.send_prompt = lambda blocks: (sent_payloads.append(blocks), 1)[1]  # type: ignore[method-assign]
            win._on_selection_changed({"station_id": "1", "station_name": "Demo", "selected_items": []})
            win.prompt_input.setPlainText("Check view")
            win._on_send_or_stop_clicked()
            self.assertFalse(win.attach_view_btn.isChecked())
            self.assertIsNone(win._pending_snapshot)
            self.assertEqual(len(sent_payloads), 1)
            self.assertEqual(sent_payloads[0][1]["type"], "image")

            win.show()
            # Simulate mutating turn completion and Undo banner
            win.acp_client._turn_had_mutating_tool = True
            win._on_turn_completed("end_turn", {"stopReason": "end_turn"})
            self.assertTrue(win.undo_btn.isEnabled())
            win._on_undo_clicked()
            self.assertTrue(win.banner_frame.isVisible())
            self.assertIn("Undid last turn in-place", win.banner_label.text())

            # Test IPC CLOSE shuts window cleanly
            self.assertTrue(win.isVisible())
            self.assertTrue(copilot_app.send_ipc_command(test_port, "CLOSE"))
            self.assertTrue(_pump_until(lambda: not win.isVisible()))
        finally:
            if win.isVisible():
                win.close()

    def test_tool_window_permission_dialog_does_not_quit_app(self) -> None:
        app = _ensure_qt_app()
        old_quit_flag = app.quitOnLastWindowClosed()
        app.setQuitOnLastWindowClosed(False)
        quitted: list[bool] = []
        app.aboutToQuit.connect(lambda: quitted.append(True))

        rdk = FakeRDK()
        s = copilot_settings.Settings()
        win = copilot_app.AntigravityCopilotWindow(
            rdk=rdk,
            port=20597,
            settings=s,
            start_background=False,
            quit_on_close=False,
        )
        replies: list[tuple[object, object]] = []
        win.acp_client.respond_permission = lambda rid, opt: (replies.append((rid, opt)), True)[1]  # type: ignore[method-assign]
        try:
            win.show()
            self.assertTrue(bool(win.windowFlags() & QtCore.Qt.WindowType.Tool))
            win._on_permission_requested(
                "perm-42",
                {
                    "toolCall": {"title": "set_run_mode", "kind": "edit", "rawInput": {"mode": "run_robot"}},
                    "options": [{"optionId": "allow_once", "name": "Allow Once"}],
                },
            )
            self.assertEqual(len(win._active_perm_dialogs), 1)
            dlg = win._active_perm_dialogs[0]
            dlg._choose("allow_once")
            self.assertTrue(_pump_until(lambda: len(replies) == 1))
            _pump_until(lambda: False, timeout_s=0.15)

            self.assertEqual(replies, [("perm-42", "allow_once")])
            self.assertEqual(win._active_perm_dialogs, [])
            self.assertTrue(win.isVisible())
            self.assertEqual(quitted, [])
        finally:
            win.close()
            app.setQuitOnLastWindowClosed(old_quit_flag)

    def test_auto_approve_policy_allows_safe_robodk_and_gates_security_ops(self) -> None:
        # Autonomous auto-review: all RoboDK simulation tools (incl. delete_item, events, gripper),
        # normal file edits, reads, and safe read-only shell diagnostics auto-approve without popups.
        for title, kind, raw_input in [
            ("add_frame", "edit", {"name": "Table"}),
            ("delete_item", "delete", {"item_name": "TempTarget"}),
            ("mcp_robodk_robodk-mcp_move_robot", "edit", {"robot_name": "UR10"}),
            ("Call robodk_robodk-mcp/render_snapshot", "read", {}),
            ("robodk_robodk-mcp: search_online_library", "other", {"brand": "UR"}),
            ("Call tool load_online_library_model", "edit", {"model": "UR10e.robot"}),
            ("add_program_event", "edit", {"event_type": "attach"}),
            ("gripper_action", "edit", {"action": "detach"}),
            ("save_station", "edit", {"file_path": "C:/Dev/cell.rdk"}),
            ("generate_program", "edit", {"program_name": "Prog1"}),
            ("run_program", "other", {"program_name": "Prog1"}),
            ("read_file", "read", {"Path": "C:/Dev/notes.md"}),
            ("read_file", "read", {"Path": "C:/Dev/.env.example"}),
            ("edit_file", "edit", {"Path": "C:/Dev/demo.py"}),
            ("run_command", "execute", {"CommandLine": "git status"}),
        ]:
            params = {"toolCall": {"title": title, "kind": kind, "rawInput": raw_input}}
            self.assertTrue(
                acp_mod.should_auto_approve_permission(params, enabled=True),
                f"Expected auto-approve for {title}",
            )
            self.assertFalse(
                acp_mod.should_auto_approve_permission(params, enabled=False),
                f"Expected prompt when disabled for {title}",
            )

        # Strictly critical hardware / security / destructive filesystem & shell ops MUST ALWAYS prompt
        for title, kind, raw_input in [
            ("set_run_mode", "edit", {"mode": "run_robot"}),
            ("run_program", "other", {"program_name": "Prog1", "allow_embedded_python": True}),
            ("delete_file", "delete", {"Path": "C:/Dev/important.py"}),
            ("run_command", "execute", {"CommandLine": "rm -rf C:/Dev/tmp"}),
            ("run_command", "execute", {"CommandLine": "git push origin main"}),
            ("run_command", "execute", {"CommandLine": "python script.py | iex"}),
            ("read_file", "read", {"Path": "C:/Dev/.env"}),
            ("add_file", "edit", {"file_path": "C:/RoboDK/Posts/KUKA.py"}),
        ]:
            params = {"toolCall": {"title": title, "kind": kind, "rawInput": raw_input}}
            self.assertFalse(
                acp_mod.should_auto_approve_permission(params, enabled=True),
                f"Expected security popup for {title} ({raw_input})",
            )

        # Window auto-approves safe RoboDK tool with allow_always, argument-dependent ops with allow_once
        app = _ensure_qt_app()
        s = copilot_settings.Settings()
        self.assertTrue(s.auto_approve_safe_tools)
        win = copilot_app.AntigravityCopilotWindow(
            rdk=FakeRDK(),
            port=20596,
            settings=s,
            start_background=False,
            quit_on_close=False,
        )
        replies: list[tuple[object, object]] = []
        win.acp_client.respond_permission = lambda rid, opt: (replies.append((rid, opt)), True)[1]  # type: ignore[method-assign]
        try:
            win._on_permission_requested(
                "perm-safe",
                {
                    "toolCall": {"title": "mcp_robodk_robodk-mcp_add_target", "kind": "edit", "rawInput": {"name": "T1"}},
                    "options": [
                        {"optionId": "allow_once", "name": "Allow Once", "kind": "allow_once"},
                        {"optionId": "allow_always", "name": "Allow Always", "kind": "allow_always"},
                        {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
                    ],
                },
            )
            win._on_permission_requested(
                "perm-edit",
                {
                    "toolCall": {"title": "edit_file", "kind": "edit", "rawInput": {"Path": "C:/Dev/demo.py"}},
                    "options": [
                        {"optionId": "allow_once", "name": "Allow Once", "kind": "allow_once"},
                        {"optionId": "allow_always", "name": "Allow Always", "kind": "allow_always"},
                    ],
                },
            )
            self.assertEqual(win._active_perm_dialogs, [])
            self.assertEqual(replies, [("perm-safe", "allow_always"), ("perm-edit", "allow_once")])
        finally:
            win.close()

    def test_thinking_path_extracts_only_major_steps_and_renders_in_chat(self) -> None:
        raw = (
            "**Inspecting active station**\n"
            "Let me look closely at all 40 joints and intermediate transforms...\n\n"
            "**Searching RoboDK online library**\n"
            "Filtering by reach >= 1200mm and payload >= 10kg.\n\n"
            "**Inspecting active station**\n"  # duplicate should be deduplicated
            "### Loading UR10e and checking reach\n"
            "Done."
        )
        steps = acp_mod.extract_major_thinking_steps(raw)
        self.assertEqual(
            steps,
            [
                "Inspecting active station",
                "Searching RoboDK online library",
                "Loading UR10e and checking reach",
            ],
        )

        app = _ensure_qt_app()
        win = copilot_app.AntigravityCopilotWindow(
            rdk=FakeRDK(),
            port=20595,
            settings=copilot_settings.Settings(),
            start_background=False,
            quit_on_close=False,
        )
        try:
            win._on_thought_chunk("**Inspecting active station**\nDetailed noise...\n")
            win._on_thought_chunk("**Loading UR10e into cell**\nMore noise...\n")
            win._render_transcript()
            rendered = win.transcript_view.toHtml()
            self.assertIn("Thinking", rendered)
            self.assertIn("Inspecting active station", rendered)
            self.assertIn("Loading UR10e into cell", rendered)
            self.assertNotIn("Detailed noise", rendered)
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()
