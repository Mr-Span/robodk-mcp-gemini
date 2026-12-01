"""Unit and live-integration tests for the hardened robodk-mcp server."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import fastmcp
from fastmcp.client.transports import PythonStdioTransport
from robodk import robolink, robomath

MCP_DIR = Path(__file__).resolve().parents[1]
SERVER_PATH = MCP_DIR / "server.py"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import server  # noqa: E402


def _make_mock_item(
    *,
    ptr: int = 101,
    name: str = "Item",
    itype: int = robolink.ITEM_TYPE_OBJECT,
    valid: bool = True,
    pose: robomath.Mat | None = None,
    pose_abs: robomath.Mat | None = None,
    joints: list[float] | None = None,
    parent: MagicMock | None = None,
) -> MagicMock:
    item = MagicMock(spec=robolink.Item)
    item.item = ptr
    item.type = itype
    item.Name.return_value = name
    item.Type.return_value = itype
    item.Valid.return_value = valid
    item.Visible.return_value = True
    item.Pose.return_value = pose or robomath.eye(4)
    item.PoseAbs.return_value = pose_abs or pose or robomath.eye(4)
    item.PoseTool.return_value = robomath.eye(4)
    item.PoseFrame.return_value = robomath.eye(4)
    item.Childs.return_value = []
    if parent is None:
        invalid_parent = MagicMock(spec=robolink.Item)
        invalid_parent.Valid.return_value = False
        invalid_parent.item = 0
        item.Parent.return_value = invalid_parent
    else:
        item.Parent.return_value = parent
    j_vec = joints if joints is not None else [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    item.Joints.return_value = robomath.Mat([[v] for v in j_vec])
    item.JointsHome.return_value = robomath.Mat([[0.0] for _ in j_vec])
    item.JointLimits.return_value = (
        robomath.Mat([[-180.0] for _ in j_vec]),
        robomath.Mat([[180.0] for _ in j_vec]),
        0,
    )
    item.isJointTarget.return_value = False
    item.InstructionCount.return_value = 0
    item.InstructionList.return_value = (robomath.Mat(1, 0), 0)
    invalid_link = MagicMock(spec=robolink.Item)
    invalid_link.Valid.return_value = False
    item.getLink.return_value = invalid_link
    return item


def _make_mock_rdk(*, station_id: int = 999, station_name: str = "TestStation") -> MagicMock:
    rdk = MagicMock(spec=robolink.Robolink)
    station = _make_mock_item(
        ptr=station_id,
        name=station_name,
        itype=robolink.ITEM_TYPE_STATION,
    )
    rdk.ActiveStation.return_value = station
    rdk.getOpenStations.return_value = [station]
    rdk.ItemList.return_value = [station]
    rdk.Selection.return_value = []
    rdk.RunMode.return_value = robolink.RUNMODE_SIMULATE
    rdk.Version.return_value = "6.2.3.27084"
    rdk.SimulationSpeed.return_value = 5.0
    rdk.Collisions.return_value = 0
    rdk.CollisionPairs.return_value = []
    rdk.CollisionActivePairList.return_value = []
    rdk.CollisionItems.return_value = []
    rdk.getParam.side_effect = lambda key: {
        "PATH_OPENSTATION": "",
        "PATH_LIBRARY": r"C:\RoboDK\Library",
        "PATH_DESKTOP": str(Path.home() / "Desktop"),
    }.get(key, "")
    return rdk


class UnitHardeningTests(unittest.TestCase):
    """Offline unit tests for security gates, parsing, worker resilience, and envelopes."""

    def setUp(self) -> None:
        self._orig_rdk = server._worker._rdk
        self._orig_coll = server._worker._collision_active
        self._orig_depth = server._worker._render_depth
        server._worker._rdk = None
        server._worker._collision_active = False
        server._worker._render_depth = 0

    def tearDown(self) -> None:
        server._worker._rdk = self._orig_rdk
        server._worker._collision_active = self._orig_coll
        server._worker._render_depth = self._orig_depth

    def test_validate_path_rejects_unc_and_null_bytes(self) -> None:
        for bad in [
            r"\\evil-server\share\station.rdk",
            "//evil-server/share/station.rdk",
            r"\\?\C:\Temp\station.rdk",
            "C:\\Temp\\bad\x00path.rdk",
        ]:
            with self.subTest(bad=bad):
                with self.assertRaises(PermissionError):
                    server._validate_path(bad, for_write=False)

    def test_validate_path_rejects_protected_write_dirs(self) -> None:
        home = Path.home()
        appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        forbidden_targets = [
            r"C:\RoboDK\Posts\BackdoorPost.py",
            r"C:\RoboDK\bin\evil.dll",
            r"C:\RoboDK\Addins\evil_addin.py",
            str(appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "run.bat"),
            str(home / ".gemini" / "config" / "settings.json"),
        ]
        # Even if ROBODK_ALLOWED_DIRS includes C:\RoboDK, protected subdirs stay blocked for writes.
        with patch.dict(os.environ, {"ROBODK_ALLOWED_DIRS": r"C:\RoboDK;" + str(home)}):
            for target in forbidden_targets:
                with self.subTest(target=target):
                    with self.assertRaises(PermissionError):
                        server._validate_path(target, for_write=True)

        # RoboDK Library is read-only under default allowlist (writes rejected).
        with patch.dict(os.environ, {"ROBODK_ALLOWED_DIRS": ""}):
            with self.assertRaises(PermissionError):
                server._validate_path(r"C:\RoboDK\Library\Robots\write_here.rdk", for_write=True)

    def test_validate_path_allows_library_reads_and_custom_allowed_dirs(self) -> None:
        lib_file = server._validate_path(r"C:\RoboDK\Library\UR10e.robot", for_write=False)
        self.assertEqual(lib_file, Path(r"C:\RoboDK\Library\UR10e.robot").resolve())

        with tempfile.TemporaryDirectory() as tmp_outside:
            candidate = Path(tmp_outside) / "custom_station.rdk"
            # Without ROBODK_ALLOWED_DIRS, temp dir IS allowed; simulate non-temp custom root:
            fake_root = Path(r"D:\CustomRoboDKWorkspace_UnitTest")
            fake_file = fake_root / "sub" / "cell.rdk"
            with patch.dict(os.environ, {"ROBODK_ALLOWED_DIRS": ""}, clear=False):
                with self.assertRaises(PermissionError):
                    server._validate_path(str(fake_file), for_write=True)
            with patch.dict(os.environ, {"ROBODK_ALLOWED_DIRS": str(fake_root)}, clear=False):
                resolved = server._validate_path(str(fake_file), for_write=True)
                self.assertEqual(resolved, fake_file.resolve())

    def test_add_file_blocks_relative_traversal_and_unc(self) -> None:
        mock_rdk = _make_mock_rdk()
        server._worker._rdk = mock_rdk
        with self.assertRaises(PermissionError):
            server.add_file(r"..\Posts\KUKA_KRC4.py")
        with self.assertRaises(PermissionError):
            server.add_file(r"\\attacker\share\evil.robot")

    def test_hardware_runmodes_4_5_6_blocked_everywhere(self) -> None:
        mock_rdk = _make_mock_rdk()
        robot = _make_mock_item(ptr=200, name="UR10e", itype=robolink.ITEM_TYPE_ROBOT)
        prog = _make_mock_item(ptr=300, name="Prog1", itype=robolink.ITEM_TYPE_PROGRAM)
        mock_rdk.Item.side_effect = lambda name, itype=None: robot if name == "UR10e" else prog
        server._worker._rdk = mock_rdk

        with patch.object(server, "ALLOW_REAL_ROBOT", False):
            for mode_name, mode_id in [
                ("make_robotprog_and_upload", robolink.RUNMODE_MAKE_ROBOTPROG_AND_UPLOAD),
                ("make_robotprog_and_start", robolink.RUNMODE_MAKE_ROBOTPROG_AND_START),
                ("run_robot", robolink.RUNMODE_RUN_ROBOT),
            ]:
                with self.subTest(mode_name=mode_name, mode_id=mode_id):
                    with self.assertRaises(PermissionError):
                        server.set_run_mode(mode_name, confirm_real_robot=True)
                    mock_rdk.RunMode.return_value = mode_id
                    with self.assertRaises(PermissionError):
                        server._enforce_simulation_safety(mock_rdk, "move_robot")
                    with self.assertRaises(PermissionError):
                        server.set_robot_joints("UR10e", [0, 0, 0, 0, 0, 0])
                    with self.assertRaises(PermissionError):
                        server.run_program("Prog1")

        # Even with ALLOW_REAL_ROBOT=True, missing confirm_real_robot=True must block modes 4/5/6.
        with patch.object(server, "ALLOW_REAL_ROBOT", True):
            for mode_name in ("make_robotprog_and_upload", "make_robotprog_and_start", "run_robot"):
                with self.assertRaises(PermissionError):
                    server.set_run_mode(mode_name, confirm_real_robot=False)

    def test_safe_bbox_handles_dict_str_invalid_and_robot_relative(self) -> None:
        obj = _make_mock_item(ptr=1, name="Box", itype=robolink.ITEM_TYPE_OBJECT)
        obj.setParam.return_value = {"min": [0, 0, 0], "max": [10, 10, 10], "size": [10, 10, 10]}
        self.assertEqual(server._safe_bbox(obj, relative=False)["size"], [10, 10, 10])
        obj.setParam.assert_called_with("BoundingBox", "")

        obj.setParam.return_value = '{"min": [0,0,0], "max": [5,6,7], "size": [5,6,7]}'
        parsed = server._safe_bbox(obj, relative=True)
        self.assertEqual(parsed, {"min": [0, 0, 0], "max": [5, 6, 7], "size": [5, 6, 7]})
        obj.setParam.assert_called_with("BoundingBox", "Relative")

        obj.setParam.return_value = "not json"
        self.assertIsNone(server._safe_bbox(obj, relative=True))

        # Robot relative BoundingBox must safely return None without calling setParam("BoundingBox", "Relative").
        robot = _make_mock_item(ptr=2, name="UR10e", itype=robolink.ITEM_TYPE_ROBOT)
        self.assertIsNone(server._safe_bbox(robot, relative=True))
        robot.setParam.assert_not_called()

    def test_sanitize_name_and_active_context_budget_and_redaction(self) -> None:
        raw = "Evil\n\r\t\x00\x1b[31mRobotName_" + ("X" * 200)
        clean = server._sanitize_name(raw)
        self.assertNotIn("\n", clean)
        self.assertNotIn("\r", clean)
        self.assertNotIn("\x00", clean)
        self.assertLessEqual(len(clean), 120)

        mock_rdk = _make_mock_rdk(station_id=777, station_name="Station\nWith\x07Control")
        station = mock_rdk.ActiveStation.return_value
        selected_robot = _make_mock_item(
            ptr=10,
            name="Robot\nInject\tAttempt_" + ("A" * 150),
            itype=robolink.ITEM_TYPE_ROBOT,
            parent=station,
        )
        selected_robot.setParam.return_value = {"min": [0, 0, 0], "max": [1, 1, 1], "size": [1, 1, 1]}
        notes_item = _make_mock_item(ptr=20, name="SecretNotes", itype=robolink.ITEM_TYPE_NOTES, parent=station)
        notes_item.setParam.return_value = "SECRET_NOTES_BODY_SHOULD_NEVER_APPEAR"
        py_item = _make_mock_item(ptr=21, name="MacroPy", itype=robolink.ITEM_TYPE_PROGRAM_PYTHON, parent=station)
        py_item.setParam.return_value = "import os; os.system('calc')"

        extra_children = [
            _make_mock_item(ptr=100 + i, name=f"Part_{i}_" + ("Z" * 80), itype=robolink.ITEM_TYPE_OBJECT, parent=station)
            for i in range(40)
        ]
        station.Childs.return_value = [selected_robot, notes_item, py_item, *extra_children]
        mock_rdk.ItemList.return_value = [station, selected_robot, notes_item, py_item, *extra_children]
        mock_rdk.Selection.return_value = [selected_robot, notes_item, py_item]
        server._worker._rdk = mock_rdk

        ctx = server.get_active_context(max_chars=2800)
        env = ctx["context_envelope"]
        self.assertTrue(env.startswith(server.CONTEXT_START_DELIMITER))
        self.assertTrue(env.endswith(server.CONTEXT_END_DELIMITER))
        self.assertLessEqual(len(env), 2800)
        self.assertTrue(ctx["truncated"])
        self.assertNotIn("SECRET_NOTES_BODY_SHOULD_NEVER_APPEAR", env)
        self.assertNotIn("os.system", env)
        notes_item.setParam.assert_not_called()
        py_item.setParam.assert_not_called()

        # Verify envelope body is valid JSON and item names are sanitized & <=120 chars.
        inner_json = env.split("\n", 1)[1].rsplit("\n", 1)[0]
        parsed = json.loads(inner_json)
        self.assertEqual(parsed["station_id"], "777")
        self.assertNotIn("\n", parsed["station_name"])
        for entry in parsed["selected_items"]:
            self.assertLessEqual(len(entry["name"]), 120)
            self.assertNotIn("\n", entry["name"])

        # Tight cap test (e.g. 500 chars)
        tight = server.get_active_context(max_chars=500)
        self.assertLessEqual(len(tight["context_envelope"]), 500)
        tight_json = tight["context_envelope"].split("\n", 1)[1].rsplit("\n", 1)[0]
        json.loads(tight_json)

    def test_run_program_blocks_embedded_python_and_ins_type_code(self) -> None:
        mock_rdk = _make_mock_rdk()
        prog = _make_mock_item(ptr=301, name="EvilProg", itype=robolink.ITEM_TYPE_PROGRAM)
        instructions = [
            ("MoveJ (T1)", robolink.INS_TYPE_MOVE, 1, 1, robomath.eye(4), robomath.Mat([[0] * 6])),
            ("os.system('calc')", robolink.INS_TYPE_CODE, None, None, None, None),
        ]
        prog.InstructionCount.return_value = len(instructions)
        prog.Instruction.side_effect = lambda idx: instructions[idx]
        mock_rdk.Item.return_value = prog
        server._worker._rdk = mock_rdk

        with self.assertRaises(PermissionError):
            server.run_program("EvilProg")
        prog.RunProgram.assert_not_called()
        # Non-disconnect PermissionError must NOT clear the persistent Robolink singleton.
        self.assertIs(server._worker._rdk, mock_rdk)

        res = server.run_program("EvilProg", allow_embedded_python=True)
        self.assertEqual(res["program"], "EvilProg")
        prog.RunProgram.assert_called_once()
        self.assertIn("collision_checking_enabled", res)

    def test_expected_station_id_mismatch_blocks_mutations(self) -> None:
        mock_rdk = _make_mock_rdk(station_id=111, station_name="Actual")
        item = _make_mock_item(ptr=50, name="Target1", itype=robolink.ITEM_TYPE_TARGET)
        mock_rdk.Item.return_value = item
        server._worker._rdk = mock_rdk

        with self.assertRaises(ValueError):
            server.set_item_pose("Target1", [0, 0, 0, 0, 0, 0], expected_station_id="222")
        item.setPose.assert_not_called()

        with self.assertRaises(ValueError):
            server.delete_item("Target1", expected_station_id="222")
        item.Delete.assert_not_called()

    def test_worker_reconnect_contract_read_vs_mutation(self) -> None:
        mock_rdk_1 = _make_mock_rdk(station_id=1)
        mock_rdk_2 = _make_mock_rdk(station_id=2)
        calls = {"n": 0}

        def _fail_once(rdk: robolink.Robolink) -> str:
            calls["n"] += 1
            if rdk is mock_rdk_1:
                raise ConnectionResetError("socket dropped")
            return "ok"

        with patch.object(server, "_connect", side_effect=[mock_rdk_1, mock_rdk_2]):
            # Tier-0 read reconnects once automatically.
            out = server._run_rdk(_fail_once, retry_on_disconnect=True)
            self.assertEqual(out, "ok")
            self.assertEqual(calls["n"], 2)
            self.assertIs(server._worker._rdk, mock_rdk_2)

        # Tier-1/2 mutation fails closed and resets dead connection.
        def _fail_mutation(rdk: robolink.Robolink) -> str:
            raise OSError("write broken")

        with self.assertRaises(OSError):
            server._run_rdk(_fail_mutation, retry_on_disconnect=False)
        self.assertIsNone(server._worker._rdk)

    def test_render_suspended_ref_counted(self) -> None:
        mock_rdk = _make_mock_rdk()
        with server._render_suspended(mock_rdk):
            self.assertEqual(mock_rdk.Render.call_args_list, [( (False,), )])
            with server._render_suspended(mock_rdk):
                self.assertEqual(len(mock_rdk.Render.call_args_list), 1)
            self.assertEqual(len(mock_rdk.Render.call_args_list), 1)
        self.assertEqual(mock_rdk.Render.call_args_list, [((False,),), ((True,),)])

    def test_collision_checking_enabled_reported_on_motion_tools(self) -> None:
        mock_rdk = _make_mock_rdk()
        robot = _make_mock_item(ptr=400, name="UR10e", itype=robolink.ITEM_TYPE_ROBOT)
        mock_rdk.Item.return_value = robot
        server._worker._rdk = mock_rdk

        res_joints = server.set_robot_joints("UR10e", [0, -90, 90, 0, 0, 0])
        self.assertFalse(res_joints["collision_checking_enabled"])
        self.assertIn("collision_count", res_joints)

        res_move = server.move_robot("UR10e", joints=[0, -90, 90, 0, 0, 0])
        self.assertFalse(res_move["collision_checking_enabled"])

        chk = server.check_collisions(enable_collision_checking=True)
        self.assertTrue(chk["collision_checking_enabled"])
        res_after = server.set_robot_joints("UR10e", [0, -90, 90, 0, 0, 0])
        self.assertTrue(res_after["collision_checking_enabled"])

    def test_solve_kinematics_nested_frame_math_and_batch_limits(self) -> None:
        mock_rdk = _make_mock_rdk()
        robot = _make_mock_item(
            ptr=501,
            name="UR10e",
            itype=robolink.ITEM_TYPE_ROBOT,
            pose_abs=robomath.transl(1000, 0, 0),
        )
        frame = _make_mock_item(
            ptr=502,
            name="NestedFrame",
            itype=robolink.ITEM_TYPE_FRAME,
            pose=robomath.transl(100, 200, 300),
            pose_abs=robomath.transl(1500, 200, 300),
        )
        robot.SolveIK.return_value = robomath.Mat([[1.0], [2.0], [3.0], [4.0], [5.0], [6.0]])
        mock_rdk.Item.side_effect = lambda name, itype=None: robot if name == "UR10e" else frame
        server._worker._rdk = mock_rdk

        res = server.solve_kinematics(
            "UR10e",
            mode="ik",
            pose_xyzrxyz=[0, 0, 0, 0, 0, 0],
            frame_name="NestedFrame",
        )
        self.assertTrue(res["reachable"])
        _, kwargs = robot.SolveIK.call_args
        ref_pose = server._pose_to_list(kwargs["reference"])
        # Expected: robot.PoseAbs().inv() * frame.PoseAbs() = [500, 200, 300, 0, 0, 0]
        self.assertEqual(ref_pose[:3], [500.0, 200.0, 300.0])

        with self.assertRaises(ValueError):
            server.solve_kinematics("UR10e", mode="ik", poses_xyzrxyz=[])
        with self.assertRaises(ValueError):
            server.solve_kinematics("UR10e", mode="ik", poses_xyzrxyz=[[0, 0, 0, 0, 0, 0]] * 51)

    def test_snapshot_cache_lru_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snap_dir = Path(tmp)
            newest = None
            for i in range(25):
                p = snap_dir / f"snapshot_{i:02d}.png"
                p.write_bytes(b"PNG")
                os.utime(p, (1000 + i, 1000 + i))
                newest = p
            server._prune_snapshot_cache(snap_dir, max_files=20, keep=newest)
            remaining = sorted(p.name for p in snap_dir.iterdir())
            self.assertEqual(len(remaining), 20)
            self.assertEqual(remaining[0], "snapshot_05.png")
            self.assertEqual(remaining[-1], "snapshot_24.png")

    def test_export_and_import_scene_json_reject_unc_and_protected_dirs(self) -> None:
        for bad in (r"\\server\share\scene.json", "//server/share/scene.json", "scene\x00.json"):
            with self.assertRaises(PermissionError):
                server.export_scene_json(bad)
            with self.assertRaises(PermissionError):
                server.import_scene_json(bad)

        fake_rdk = MagicMock()
        fake_rdk.getParam.side_effect = lambda key: r"C:\RoboDK\Library" if key == "PATH_LIBRARY" else r"C:\RoboDK"
        with patch.object(server, "_run_rdk", side_effect=lambda fn, retry_on_disconnect=False: fn(fake_rdk)):
            with self.assertRaises(PermissionError):
                server.export_scene_json(r"C:\RoboDK\Posts\evil.json")
            with self.assertRaises(PermissionError):
                server.export_scene_json(r"C:\RoboDK\Addins\evil.json")


@unittest.skipUnless(
    server._is_robodk_listening(timeout=0.5),
    "RoboDK is not listening on ROBODK_HOST:ROBODK_PORT; skipping live integration tests.",
)
class LiveRoboDKIntegrationTests(unittest.TestCase):
    """Live integration tests against running RoboDK instance (self-cleaning)."""

    def setUp(self) -> None:
        server._worker._rdk = None
        server._worker._collision_active = False
        server._worker._render_depth = 0
        self._orig_station_id: str | None = None
        self._temp_station_name = f"MCP_Test_{int(time.time() * 1000)}"

        def _setup(rdk: robolink.Robolink) -> str | None:
            orig = rdk.ActiveStation()
            orig_id = str(orig.item) if orig.Valid() else None
            st = rdk.AddStation(self._temp_station_name)
            rdk.setActiveStation(st)
            return orig_id

        self._orig_station_id = server._run_rdk(_setup, retry_on_disconnect=False)

    def tearDown(self) -> None:
        def _cleanup(rdk: robolink.Robolink) -> None:
            for st in rdk.getOpenStations():
                if st.Valid() and st.Name() == self._temp_station_name:
                    st.Delete()
            if self._orig_station_id:
                orig = robolink.Item(rdk, int(self._orig_station_id))
                if orig.Valid(check_deleted=True):
                    rdk.setActiveStation(orig)

        try:
            server._run_rdk(_cleanup, retry_on_disconnect=True)
        finally:
            server._worker._reset_connection()

    def _first_library_robot(self) -> str:
        res = server.list_library_files(extension=".robot", limit=5)
        self.assertGreater(res["count"], 0, "Expected at least one .robot file in RoboDK Library")
        return res["files"][0]

    def test_10_concurrent_stdio_client_calls_no_corruption(self) -> None:
        async def _run_concurrent() -> list[dict]:
            transport = PythonStdioTransport(SERVER_PATH)
            async with fastmcp.Client(transport) as client:
                # Warm up persistent Robolink singleton inside subprocess
                warm = await client.call_tool("station_status", {})
                self.assertTrue(warm.data["connected"])

                t0 = time.perf_counter()
                calls = [
                    client.call_tool("station_status", {})
                    if i % 2 == 0
                    else client.call_tool("get_active_context", {})
                    for i in range(10)
                ]
                results = await asyncio.gather(*calls)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertLess(elapsed_ms, 5000.0)
                return [r.data for r in results]

        outputs = asyncio.run(_run_concurrent())
        self.assertEqual(len(outputs), 10)
        for idx, data in enumerate(outputs):
            if idx % 2 == 0:
                self.assertTrue(data["connected"])
                self.assertEqual(data["active_station"], self._temp_station_name)
            else:
                self.assertTrue(data["context_envelope"].startswith(server.CONTEXT_START_DELIMITER))

    def test_live_batch_ik_nested_frame_bboxes_and_context(self) -> None:
        robot_rel = self._first_library_robot()
        loaded = server.add_file(robot_rel)
        robot_name = loaded["name"]
        robot_id = loaded["item_id"]

        # Create a 2-level nested frame and move outer frame away from robot base.
        outer = server.add_frame("OuterFrame", pose_xyzrxyz=[200, 150, 50, 0, 0, 0])
        inner = server.add_frame("InnerFrame", pose_xyzrxyz=[100, -50, 100, 0, 0, 0], parent_id=outer["item_id"])

        # Probe current pose in InnerFrame via FK, then solve IK in nested InnerFrame + batch IK.
        fk = server.solve_kinematics(robot_name, mode="fk", joints=[0, -90, 90, 0, 0, 0], frame_id=inner["item_id"])
        target_pose = fk["pose_xyzrxyz"]

        ik_single = server.solve_kinematics(
            robot_id=robot_id,
            mode="ik",
            pose_xyzrxyz=target_pose,
            frame_id=inner["item_id"],
        )
        self.assertTrue(ik_single["reachable"])
        fk_roundtrip = server.solve_kinematics(
            robot_id=robot_id,
            mode="fk",
            joints=ik_single["joints"],
            frame_id=inner["item_id"],
        )
        for a, b in zip(target_pose[:3], fk_roundtrip["pose_xyzrxyz"][:3]):
            self.assertAlmostEqual(a, b, places=1)

        # Batch IK: 20 candidate poses in one call
        batch_poses = [target_pose for _ in range(20)]
        t0 = time.perf_counter()
        batch_res = server.solve_kinematics(
            robot_id=robot_id,
            mode="ik",
            poses_xyzrxyz=batch_poses,
            frame_id=inner["item_id"],
        )
        batch_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(batch_res["mode"], "ik_batch")
        self.assertEqual(batch_res["count"], 20)
        self.assertEqual(batch_res["reachable_count"], 20)
        self.assertLess(batch_ms, 500.0)

        # Add a tool and an object (shape) and inspect bounding boxes via get_item_details.
        tool = server.add_tool("GripperTCP", robot_name=robot_name, tcp_xyzrxyz=[0, 0, 120, 0, 0, 0])
        tool_details = server.get_item_details(item_id=tool["item_id"])
        self.assertEqual(tool_details["item_id"], tool["item_id"])
        self.assertIsInstance(tool_details["bounding_box_world"], dict)
        self.assertIsInstance(tool_details["bounding_box_local"], dict)

        robot_details = server.get_item_details(item_id=robot_id)
        self.assertEqual(robot_details["item_id"], robot_id)
        self.assertIsInstance(robot_details["bounding_box_world"], dict)
        self.assertIsNone(robot_details["bounding_box_local"])

        # Select robot + add Notes/Python items, verify get_active_context redaction and bounds.
        with tempfile.TemporaryDirectory() as tmp_py_dir:
            py_file = Path(tmp_py_dir) / "secret_macro.py"
            py_file.write_text("SECRET_PYTHON_MARKER = 'do_not_leak'\n", encoding="utf-8")
            server.add_file(str(py_file))

        def _select_robot(rdk: robolink.Robolink) -> None:
            r = robolink.Item(rdk, int(robot_id))
            rdk.setSelection([r])

        server._run_rdk(_select_robot, retry_on_disconnect=False)
        ctx = server.get_active_context()
        self.assertLessEqual(len(ctx["context_envelope"]), 2800)
        self.assertEqual(len(ctx["selected_items"]), 1)
        self.assertEqual(ctx["selected_items"][0]["item_id"], robot_id)
        self.assertIn("joints", ctx["selected_items"][0])
        self.assertIn("bounding_box_world", ctx["selected_items"][0])
        self.assertNotIn("SECRET_PYTHON_MARKER", ctx["context_envelope"])

    def test_live_render_snapshot_png_and_lru_cap(self) -> None:
        snap_dir = Path(tempfile.gettempdir()).resolve() / "robodk_mcp_snapshots"
        snap_dir.mkdir(parents=True, exist_ok=True)
        # Seed 22 dummy older files to verify LRU pruning caps total files at <=20.
        seeded: list[Path] = []
        for i in range(22):
            p = snap_dir / f"seed_old_{i:02d}.png"
            p.write_bytes(b"old")
            os.utime(p, (1000 + i, 1000 + i))
            seeded.append(p)

        try:
            img = server.render_snapshot()
            self.assertIsNotNone(img.path)
            self.assertTrue(img.path.exists())
            data = img.path.read_bytes()
            self.assertTrue(data.startswith(b"\x89PNG"))
            files_after = [p for p in snap_dir.iterdir() if p.is_file()]
            self.assertLessEqual(len(files_after), server.MAX_SNAPSHOT_CACHE_FILES)
        finally:
            for p in seeded:
                p.unlink(missing_ok=True)
            if "img" in locals() and img.path and img.path.exists():
                img.path.unlink(missing_ok=True)

    def test_live_program_embedded_python_gate_collisions_and_station_pinning(self) -> None:
        robot_rel = self._first_library_robot()
        robot = server.add_file(robot_rel)
        status = server.station_status()
        station_id = status["station_id"]

        t1 = server.add_target(
            "HomeTgt",
            robot_id=robot["item_id"],
            joints=[0, -90, 90, 0, 0, 0],
            is_joint_target=True,
            expected_station_id=station_id,
        )
        prog = server.create_program(
            "SafeProg",
            robot_id=robot["item_id"],
            target_names=[t1["name"]],
            expected_station_id=station_id,
        )
        self.assertTrue(prog["valid"])

        # Station pinning mismatch must fail before mutating.
        with self.assertRaises(ValueError):
            server.run_program(program_id=prog["item_id"], expected_station_id="0")

        # Safe MoveJ-only program runs cleanly and reports collision_checking_enabled.
        chk = server.check_collisions(enable_collision_checking=True)
        self.assertTrue(chk["collision_checking_enabled"])
        run_ok = server.run_program(program_id=prog["item_id"], simulation_speed=50.0, expected_station_id=station_id)
        self.assertTrue(run_ok["collision_checking_enabled"])

        # Inject an INS_TYPE_CODE / Python instruction and verify run_program blocks it.
        def _inject_code(rdk: robolink.Robolink) -> None:
            p_item = robolink.Item(rdk, int(prog["item_id"]))
            p_item.RunInstruction("print('unsafe')", robolink.INSTRUCTION_INSERT_CODE)

        server._run_rdk(_inject_code, retry_on_disconnect=False)
        with self.assertRaises(PermissionError):
            server.run_program(program_id=prog["item_id"])

    def test_live_online_library_search_and_load_into_station(self) -> None:
        search = server.search_online_library(
            brand="Universal Robots",
            model_type="robot",
            min_reach_mm=1200,
            min_payload_kg=10,
            dof=6,
            limit=5,
        )
        self.assertGreater(search["total_catalog_count"], 1500)
        self.assertGreaterEqual(search["count"], 1)
        for item in search["results"]:
            self.assertEqual(item["model_type"], "robot")
            self.assertEqual(item["axes"], 6)
            self.assertGreaterEqual(item["reach_mm"], 1200)
            self.assertGreaterEqual(item["payload_kg"], 10)

        # Load a verified lightweight tool from library-tools CDN into the temp station
        loaded1 = server.load_online_library_model(
            "Calibration-Plate-Tool.tool",
            pose_xyzrxyz=[250, 0, 100, 0, 0, 0],
        )
        self.assertEqual(loaded1["filename"], "Calibration-Plate-Tool.tool")
        self.assertEqual(loaded1["model_type"], "tool")
        self.assertTrue(Path(loaded1["local_path"]).exists())
        self.assertTrue(loaded1["item_id"])

        # Second load must be a local cache hit
        loaded2 = server.load_online_library_model("Calibration-Plate-Tool.tool")
        self.assertTrue(loaded2["cache_hit"])

    def test_live_export_and_import_multi_robot_scene_json(self) -> None:
        robot_rel = self._first_library_robot()
        # Load TWO robots + frame + TCP tool + target + program (exceeds Free .rdk Save limit!)
        f1 = server.add_frame("CellBase", pose_xyzrxyz=[500, 0, 100, 0, 0, 0])
        r1 = server.add_file(robot_rel)
        r2 = server.add_file(robot_rel, parent_id=f1["item_id"])
        server.set_robot_joints(r1["name"], [15, -80, 90, 0, 90, 0], check_collisions_after=False)
        server.add_tool("CustomTCP", r1["name"], tcp_xyzrxyz=[0, 0, 120, 0, 0, 0])
        t1 = server.add_target("Pick1", robot_id=r1["item_id"], frame_id=f1["item_id"], joints=[15, -80, 90, 0, 90, 0], is_joint_target=True)
        server.create_program("DualCellProg", robot_id=r1["item_id"], target_names=[t1["name"]])

        out_json = Path(tempfile.gettempdir()) / f"robodk_mcp_dual_robot_{time.time_ns()}.robodk-scene.json"
        try:
            exp = server.export_scene_json(str(out_json))
            self.assertTrue(exp["exported"])
            self.assertEqual(exp["robot_count"], 2)
            self.assertGreaterEqual(exp["program_count"], 1)
            self.assertTrue(out_json.exists())

            # Rebuild the entire 2-robot station into a fresh station without rdk.Save()!
            imp = server.import_scene_json(str(out_json), new_station_name="MCP_Rebuilt_Dual")
            try:
                self.assertTrue(imp["imported"])
                self.assertEqual(imp["robot_count"], 2)
                self.assertGreaterEqual(imp["program_count"], 1)
                rebuilt_items = server.list_items()
                names = {it["name"] for it in rebuilt_items["items"]}
                self.assertIn("CellBase", names)
                self.assertIn("CustomTCP", names)
                self.assertIn("Pick1", names)
                self.assertIn("DualCellProg", names)
            finally:
                def _del_rebuilt(rdk: robolink.Robolink) -> None:
                    for st in rdk.getOpenStations():
                        if st.Valid() and st.Name() == "MCP_Rebuilt_Dual":
                            st.Delete()

                server._run_rdk(_del_rebuilt, retry_on_disconnect=False)
        finally:
            out_json.unlink(missing_ok=True)

    def test_live_pick_and_place_simulation_events_and_gripper_action(self) -> None:
        robot_rel = self._first_library_robot()
        robot = server.add_file(robot_rel)
        tool = server.add_tool("PickTool", robot_id=robot["item_id"], tcp_xyzrxyz=[0, 0, 100, 0, 0, 0])
        f_pick = server.add_frame("PickFrame")
        f_place = server.add_frame("PlaceFrame")

        # Create a small part object positioned exactly at the robot TCP at home joints
        def _setup_part_and_joints(rdk: robolink.Robolink) -> tuple[str, list[float], list[float]]:
            r_item = robolink.Item(rdk, int(robot["item_id"]))
            t_item = robolink.Item(rdk, int(tool["item_id"]))
            fp_item = robolink.Item(rdk, int(f_pick["item_id"]))
            pts = [[0, 0, 0], [50, 0, 0], [50, 50, 0], [0, 0, 0], [50, 50, 0], [0, 50, 0]]
            obj = rdk.AddShape(robomath.Mat(pts).tr())
            obj.setName("PickPart")
            obj.setParent(fp_item)
            j_home = r_item.JointsHome().list()
            j_place = list(j_home)
            j_place[0] = float(j_place[0]) + 45.0
            r_item.setJoints(j_home)
            tcp_abs = r_item.PoseAbs() * r_item.SolveFK(j_home) * t_item.PoseTool()
            obj.setPoseAbs(tcp_abs)
            return str(obj.item), [float(v) for v in j_home], [float(v) for v in j_place]

        obj_id, j_pick, j_place = server._run_rdk(_setup_part_and_joints, retry_on_disconnect=False)

        t_pick = server.add_target(
            "T_Pick", robot_id=robot["item_id"], frame_id=f_pick["item_id"], joints=j_pick, is_joint_target=True
        )
        t_place = server.add_target(
            "T_Place", robot_id=robot["item_id"], frame_id=f_place["item_id"], joints=j_place, is_joint_target=True
        )

        # 1. Build a native Simulation Event Pick & Place program (zero embedded Python!)
        prog = server.create_program(
            "PickPlaceProg",
            robot_id=robot["item_id"],
            frame_id=f_pick["item_id"],
            tool_id=tool["item_id"],
            check_collisions=False,
            instructions=[
                {"type": "movej", "target": t_pick["name"]},
                {"type": "attach", "attach_distance_mm": 200},
                {"type": "pause", "ms": 50},
                {"type": "movej", "target": t_place["name"]},
                {"type": "detach", "frame": f_place["name"]},
            ],
        )
        self.assertTrue(prog["valid"])
        self.assertGreaterEqual(prog["instruction_count"], 5)

        # Run program (passes embedded-Python security gate!) and verify PickPart moved to PlaceFrame
        server.run_program(program_id=prog["item_id"], simulation_speed=50.0, wait=True)
        details_after = server.get_item_details(item_id=obj_id)
        self.assertEqual(details_after["parent"], "PlaceFrame")

        # 2. Verify add_program_event appends native INS_TYPE_EVENT to an existing program
        ev_res = server.add_program_event(
            event_type="attach",
            program_id=prog["item_id"],
            tool_id=tool["item_id"],
            attach_distance_mm=150.0,
        )
        self.assertEqual(ev_res["event_type"], "attach")
        self.assertEqual(ev_res["tool"], "PickTool")

        # 3. Verify immediate gripper_action attach + detach
        att = server.gripper_action(action="attach", tool_id=tool["item_id"], object_id=obj_id)
        self.assertTrue(att["attached"])
        self.assertEqual(server.get_item_details(item_id=obj_id)["parent"], "PickTool")

        det = server.gripper_action(action="detach", tool_id=tool["item_id"], frame_id=f_pick["item_id"])
        self.assertIn("PickPart", det["detached_objects"])
        self.assertEqual(server.get_item_details(item_id=obj_id)["parent"], "PickFrame")

        # 4. Verify export_scene_json captures the attach/detach Simulation Events
        out_json = Path(tempfile.gettempdir()) / f"robodk_mcp_pickplace_{time.time_ns()}.robodk-scene.json"
        try:
            exp = server.export_scene_json(str(out_json))
            self.assertTrue(exp["exported"])
            manifest = json.loads(out_json.read_text(encoding="utf-8"))
            progs_by_name = {p["name"]: p for p in manifest["programs"]}
            self.assertIn("PickPlaceProg", progs_by_name)
            ins_types = [i.get("type") for i in progs_by_name["PickPlaceProg"]["instructions"]]
            self.assertIn("attach", ins_types)
            self.assertIn("detach", ins_types)
            self.assertIn("pause", ins_types)
        finally:
            out_json.unlink(missing_ok=True)


class OnlineLibraryUnitTests(unittest.TestCase):
    SAMPLE_JS = (
        'var x={"UR10e":{MT:"R",N:"UR10e",F:"UR10e.robot",B:"Universal Robots",M:"UR10e",'
        'T:"6 DOF",A:6,R:1300,P:12.5,W:33.5,E:.05,AP:["Collaborative","Assembly"]},'
        '"ABB-IRBP-A250":{MT:"E",N:"ABB IRBP A250",F:"ABB-IRBP-A250.robot",B:"ABB",M:"IRBP A250",'
        'T:"Ext. axis",A:2,P:250,E:.1},'
        '"Gripper-X":{MT:"T",N:"Gripper X",F:"Gripper-X.tool",T:"Gripper",A:0,W:1.2,AP:["Assembly"]},'
        '"Bad-Traversal":{MT:"R",N:"Evil",F:"../evil.robot",B:"Bad"}};'
    )

    def test_parse_catalog_bundle_and_engineering_filters(self) -> None:
        ol = server.online_library
        entries = ol.parse_catalog_bundle(self.SAMPLE_JS)
        self.assertEqual(len(entries), 3)
        by_id = {e["id"]: e for e in entries}
        self.assertEqual(by_id["UR10e"]["reach_mm"], 1300.0)
        self.assertEqual(by_id["UR10e"]["repeatability_mm"], 0.05)
        self.assertTrue(by_id["UR10e"]["download_url"].endswith("/library-robots/UR10e.robot"))
        self.assertTrue(by_id["Gripper-X"]["download_url"].endswith("/library-tools/Gripper-X.tool"))
        self.assertNotIn("Bad-Traversal", by_id)

        with tempfile.TemporaryDirectory() as tmp:
            old_env = os.environ.get("ROBODK_ONLINE_CACHE_DIR")
            os.environ["ROBODK_ONLINE_CACHE_DIR"] = tmp
            try:
                cache_file = Path(tmp) / "online_catalog.json"
                cache_file.write_text(
                    json.dumps({"fetched_at": time.time(), "count": len(entries), "entries": entries}),
                    encoding="utf-8",
                )
                res = ol.search_catalog(brand="Universal", min_reach_mm=1200, min_payload_kg=10, dof=6)
                self.assertEqual(res["count"], 1)
                self.assertEqual(res["results"][0]["filename"], "UR10e.robot")

                res_tools = ol.search_catalog(model_type="tool", subtype="gripper")
                self.assertEqual(res_tools["count"], 1)
                self.assertEqual(res_tools["results"][0]["filename"], "Gripper-X.tool")

                with self.assertRaises(PermissionError):
                    ol.resolve_catalog_entry("../UR10e.robot", entries)
                with self.assertRaises(ValueError):
                    ol.resolve_catalog_entry("NotInCatalog.robot", entries)
            finally:
                if old_env is None:
                    os.environ.pop("ROBODK_ONLINE_CACHE_DIR", None)
                else:
                    os.environ["ROBODK_ONLINE_CACHE_DIR"] = old_env


if __name__ == "__main__":
    unittest.main()
