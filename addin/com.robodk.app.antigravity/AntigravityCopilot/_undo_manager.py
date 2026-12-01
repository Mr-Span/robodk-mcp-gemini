"""License-free JSON scene-state snapshot undo manager (zero rdk.Save() calls).

Works on RoboDK Free licenses with unlimited robots/mechanisms by capturing
lightweight scene state snapshots (item IDs, hierarchy, poses, joints, names,
visibility) and reverting turns in-place without invoking rdk.Save() or
CloseStation().
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import tempfile
import time
from typing import Any, Optional

from robodk import robolink, robomath

READ_ONLY_TOOLS = frozenset(
    {
        "station_status",
        "list_items",
        "get_item_details",
        "list_library_files",
        "search_online_library",
        "list_post_processors",
        "render_snapshot",
        "solve_kinematics",
        "check_collisions",
        "get_active_context",
        "export_scene_json",
        "read_file",
        "view_file",
        "list_dir",
        "find_by_name",
        "grep_search",
    }
)
READ_ONLY_ACP_KINDS = frozenset({"read", "search", "think", "fetch"})

_POSE_TYPES = frozenset(
    {
        robolink.ITEM_TYPE_FRAME,
        robolink.ITEM_TYPE_TOOL,
        robolink.ITEM_TYPE_OBJECT,
        robolink.ITEM_TYPE_TARGET,
        robolink.ITEM_TYPE_CAMERA,
    }
)
_JOINTS_TYPES = frozenset(
    {
        robolink.ITEM_TYPE_ROBOT,
        robolink.ITEM_TYPE_TARGET,
    }
)


def _normalize_tool_name(tool_name: str) -> str:
    name = (tool_name or "").strip().lower()
    if "__" in name:
        name = name.rsplit("__", 1)[-1]
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    return name


def is_mutating_tool_call(tool_name: str, kind: str = "") -> bool:
    """Return True unless the tool call is strictly known to be read-only."""
    if kind and kind.strip().lower() in READ_ONLY_ACP_KINDS:
        return False
    norm = _normalize_tool_name(tool_name)
    if norm in READ_ONLY_TOOLS:
        return False
    return True


def _safe_pose_list(item: Any) -> Optional[list[float]]:
    try:
        pose = item.Pose()
        return [round(float(v), 4) for v in robomath.Pose_2_TxyzRxyz(pose)]
    except Exception:
        return None


def _safe_joints_list(item: Any) -> Optional[list[float]]:
    try:
        mat = item.Joints()
        vals = mat.list() if hasattr(mat, "list") else list(mat)
        return [round(float(v), 4) for v in vals] if vals else None
    except Exception:
        return None


def capture_scene_state(rdk: Any) -> dict[str, Any]:
    """Capture a lightweight JSON-serializable snapshot of the active RoboDK station."""
    station = rdk.ActiveStation()
    station_id = str(getattr(station, "item", 0)) if station and station.Valid() else "0"
    station_name = str(station.Name()) if station and station.Valid() else ""

    items_out: list[dict[str, Any]] = []
    raw_items = rdk.ItemList() if hasattr(rdk, "ItemList") else []
    for it in raw_items:
        try:
            if not it.Valid():
                continue
            itype = int(it.Type())
            if itype == robolink.ITEM_TYPE_STATION:
                continue
            parent = it.Parent() if hasattr(it, "Parent") else None
            parent_id = (
                str(getattr(parent, "item", 0))
                if parent is not None and parent.Valid()
                else None
            )
            entry: dict[str, Any] = {
                "item_id": str(getattr(it, "item", 0)),
                "name": str(it.Name()),
                "type": itype,
                "parent_id": parent_id,
                "visible": bool(it.Visible()) if hasattr(it, "Visible") else True,
            }
            if itype in _POSE_TYPES:
                pose = _safe_pose_list(it)
                if pose is not None:
                    entry["pose_local"] = pose
            if itype in _JOINTS_TYPES:
                joints = _safe_joints_list(it)
                if joints is not None:
                    entry["joints"] = joints
            if itype == robolink.ITEM_TYPE_TARGET and hasattr(it, "isJointTarget"):
                try:
                    entry["is_joint_target"] = bool(it.isJointTarget())
                except Exception:
                    pass
            items_out.append(entry)
        except Exception:
            continue

    return {
        "station_id": station_id,
        "station_name": station_name,
        "items": items_out,
    }


@dataclass
class UndoCheckpoint:
    turn_number: int
    path: Path
    orig_file: str
    size_bytes: int
    elapsed_ms: float


class UndoManager:
    """Ring-buffer of license-free JSON scene checkpoints for single-click in-place undo."""

    def __init__(
        self,
        undo_dir: Optional[Path | str] = None,
        max_checkpoints: int = 10,
        max_total_bytes: int = 50 * 1024 * 1024,
        max_file_mb: float = 15.0,
        max_save_ms: float = 400.0,
    ) -> None:
        self.undo_dir = Path(undo_dir) if undo_dir else Path(tempfile.gettempdir()) / "robodk_copilot_undo"
        self.max_checkpoints = max(1, int(max_checkpoints))
        self.max_total_bytes = max(1, int(max_total_bytes))
        self.max_file_bytes = int(max(0.0001, float(max_file_mb)) * 1024 * 1024)
        self.max_save_ms = float(max(10.0, float(max_save_ms)))

        self._checkpoints: list[UndoCheckpoint] = []
        self._turn_counter = 0
        self.auto_paused = False
        self.auto_pause_reason = ""

    def set_limits(self, max_file_mb: float, max_save_ms: float) -> None:
        """Update auto-pause thresholds from user settings."""
        self.max_file_bytes = int(max(0.0001, float(max_file_mb)) * 1024 * 1024)
        self.max_save_ms = float(max(10.0, float(max_save_ms)))

    def reset_auto_pause(self) -> None:
        """Clear auto-pause state."""
        self.auto_paused = False
        self.auto_pause_reason = ""

    @property
    def checkpoint_count(self) -> int:
        return len(self._checkpoints)

    @property
    def total_bytes(self) -> int:
        return sum(cp.size_bytes for cp in self._checkpoints)

    def _delete_checkpoint_file(self, cp: UndoCheckpoint) -> None:
        try:
            if cp.path.exists():
                cp.path.unlink()
        except OSError:
            pass

    def _enforce_limits(self) -> None:
        while len(self._checkpoints) > self.max_checkpoints:
            oldest = self._checkpoints.pop(0)
            self._delete_checkpoint_file(oldest)
        while self._checkpoints and self.total_bytes > self.max_total_bytes:
            oldest = self._checkpoints.pop(0)
            self._delete_checkpoint_file(oldest)

    def create_checkpoint(self, rdk: Any, *, force: bool = False) -> dict[str, Any]:
        """Capture a license-free JSON scene snapshot before a turn (never calls rdk.Save)."""
        if self.auto_paused and not force:
            return {
                "created": False,
                "skipped_auto_paused": True,
                "reason": self.auto_pause_reason,
            }

        station = rdk.ActiveStation()
        if not station or not station.Valid():
            return {"created": False, "skipped_auto_paused": False, "reason": "no_active_station"}

        self.undo_dir.mkdir(parents=True, exist_ok=True)
        orig_file = str(rdk.getParam("FILE_OPENSTATION") or "")
        self._turn_counter += 1
        cp_path = self.undo_dir / f"turn_{self._turn_counter}.json"

        t0 = time.perf_counter()
        snapshot = capture_scene_state(rdk)
        raw_bytes = json.dumps(snapshot, ensure_ascii=False).encode("utf-8")
        cp_path.write_bytes(raw_bytes)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        size_bytes = len(raw_bytes)

        if not force and (elapsed_ms > self.max_save_ms or size_bytes > self.max_file_bytes):
            self.auto_paused = True
            self.auto_pause_reason = (
                f"Snapshot took {elapsed_ms:.0f} ms / {size_bytes / 1024:.1f} KB"
            )
        elif force:
            self.reset_auto_pause()

        cp = UndoCheckpoint(
            turn_number=self._turn_counter,
            path=cp_path,
            orig_file=orig_file,
            size_bytes=size_bytes,
            elapsed_ms=elapsed_ms,
        )
        self._checkpoints.append(cp)
        self._enforce_limits()

        kept = cp in self._checkpoints
        return {
            "created": kept,
            "path": str(cp_path) if kept else None,
            "orig_file": orig_file,
            "bytes": size_bytes,
            "elapsed_ms": round(elapsed_ms, 2),
            "auto_paused": self.auto_paused,
            "auto_pause_reason": self.auto_pause_reason,
        }

    def finalize_turn(self, checkpoint_path: Optional[str], had_mutating_tool_call: bool) -> bool:
        """Discard the checkpoint immediately if no mutating tool calls occurred."""
        if not checkpoint_path or had_mutating_tool_call:
            return False
        target = Path(checkpoint_path)
        for idx, cp in enumerate(self._checkpoints):
            if cp.path == target:
                removed = self._checkpoints.pop(idx)
                self._delete_checkpoint_file(removed)
                return True
        return False

    def undo_last_turn(self, rdk: Any) -> dict[str, Any]:
        """Revert the active RoboDK station in-place to the most recent JSON snapshot."""
        if not self._checkpoints:
            return {"restored": False, "reason": "no_checkpoints"}

        cp = self._checkpoints.pop()
        if not cp.path.exists():
            return {"restored": False, "reason": "checkpoint_missing"}

        snapshot = json.loads(cp.path.read_text(encoding="utf-8"))
        saved_items = snapshot.get("items") or []
        saved_by_id: dict[str, dict[str, Any]] = {
            str(entry["item_id"]): entry for entry in saved_items if entry.get("item_id")
        }

        removed_count = 0
        restored_count = 0
        missing_count = 0

        rdk.Render(False)
        try:
            current_items = rdk.ItemList() if hasattr(rdk, "ItemList") else []
            current_by_id: dict[str, Any] = {}
            to_delete: list[Any] = []

            for it in current_items:
                try:
                    if not it.Valid():
                        continue
                    if int(it.Type()) == robolink.ITEM_TYPE_STATION:
                        current_by_id[str(getattr(it, "item", 0))] = it
                        continue
                    iid = str(getattr(it, "item", 0))
                    if iid not in saved_by_id:
                        to_delete.append(it)
                    else:
                        current_by_id[iid] = it
                except Exception:
                    continue

            # Delete newly added items (reverse order deletes children before parents).
            for it in reversed(to_delete):
                try:
                    still_valid = it.Valid(True) if hasattr(it, "Valid") else True
                    if still_valid:
                        it.Delete()
                        removed_count += 1
                except Exception:
                    pass

            # Restore surviving items' parent, name, visibility, joints, and local pose.
            for iid, saved in saved_by_id.items():
                it = current_by_id.get(iid)
                if it is None:
                    missing_count += 1
                    continue
                try:
                    if not it.Valid():
                        missing_count += 1
                        continue
                    parent_id = saved.get("parent_id")
                    if parent_id and parent_id in current_by_id and hasattr(it, "setParent"):
                        cur_parent = it.Parent() if hasattr(it, "Parent") else None
                        cur_pid = str(getattr(cur_parent, "item", 0)) if cur_parent and cur_parent.Valid() else None
                        if cur_pid != parent_id:
                            it.setParent(current_by_id[parent_id])
                    if hasattr(it, "setName") and str(it.Name()) != str(saved["name"]):
                        it.setName(str(saved["name"]))
                    if hasattr(it, "setVisible") and hasattr(it, "Visible"):
                        if bool(it.Visible()) != bool(saved.get("visible", True)):
                            it.setVisible(int(bool(saved.get("visible", True))))
                    if saved.get("joints") and hasattr(it, "setJoints"):
                        it.setJoints([float(j) for j in saved["joints"]])
                    if saved.get("pose_local") and hasattr(it, "setPose"):
                        it.setPose(robomath.TxyzRxyz_2_Pose([float(v) for v in saved["pose_local"]]))
                    restored_count += 1
                except Exception:
                    continue
        finally:
            rdk.Render(True)

        self._delete_checkpoint_file(cp)
        return {
            "restored": True,
            "orig_file": cp.orig_file,
            "checkpoint_path": str(cp.path),
            "removed_count": removed_count,
            "restored_count": restored_count,
            "missing_deleted_count": missing_count,
        }

    def cleanup(self) -> None:
        """Remove all temporary undo checkpoints on graceful shutdown."""
        self._checkpoints.clear()
        shutil.rmtree(self.undo_dir, ignore_errors=True)
