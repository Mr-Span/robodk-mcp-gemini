"""Dedicated QThread poller for RoboDK active station and selection state."""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Optional

from PySide6 import QtCore
from robodk import robolink, robomath

import _context_formatter as ctx_fmt
import _win32_utils as win32_utils

_POSE_TYPES = frozenset(
    {
        robolink.ITEM_TYPE_ROBOT,
        robolink.ITEM_TYPE_FRAME,
        robolink.ITEM_TYPE_TOOL,
        robolink.ITEM_TYPE_OBJECT,
        robolink.ITEM_TYPE_TARGET,
        robolink.ITEM_TYPE_CAMERA,
    }
)
_BBOX_TYPES = frozenset(
    {
        robolink.ITEM_TYPE_ROBOT,
        robolink.ITEM_TYPE_TOOL,
        robolink.ITEM_TYPE_OBJECT,
    }
)
_JOINTS_TYPES = frozenset(
    {
        robolink.ITEM_TYPE_ROBOT,
        robolink.ITEM_TYPE_TARGET,
    }
)


def _safe_bbox(item: robolink.Item) -> dict[str, Any] | None:
    try:
        raw = item.setParam("BoundingBox")
    except Exception:
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
    return None


def _extract_item_dict(item: robolink.Item) -> dict[str, Any]:
    itype = item.Type()
    parent_name = None
    try:
        parent = item.Parent()
        if parent.Valid():
            parent_name = parent.Name()
    except Exception:
        parent_name = None

    record: dict[str, Any] = {
        "item_id": str(item.item),
        "name": item.Name(),
        "type": ctx_fmt.canonical_type_name(itype),
        "parent": parent_name,
    }
    if itype in _POSE_TYPES:
        try:
            pose_abs = item.PoseAbs()
            record["pose_abs_xyzrxyz"] = [round(float(v), 4) for v in robomath.Pose_2_TxyzRxyz(pose_abs)]
        except Exception:
            pass
    if itype in _BBOX_TYPES:
        bbox = _safe_bbox(item)
        if bbox:
            record["bounding_box_world"] = bbox
    if itype in _JOINTS_TYPES:
        try:
            joints = item.Joints().list()
            if joints:
                record["joints"] = [round(float(v), 4) for v in joints]
        except Exception:
            pass
    return record


def collect_station_snapshot(rdk: robolink.Robolink) -> dict[str, Any]:
    """Read compact station, selection, counts, and top-level skeleton as plain Python dicts."""
    station = rdk.ActiveStation()
    if not station.Valid():
        return {
            "station_id": "0",
            "station_name": "",
            "selected_items": [],
            "counts_by_type": {},
            "top_level_skeleton": [],
        }

    station_id = str(station.item)
    station_name = station.Name()

    selected_items: list[dict[str, Any]] = []
    for item in rdk.Selection():
        try:
            if item.Valid(True):
                selected_items.append(_extract_item_dict(item))
        except Exception:
            continue

    counts_by_type: dict[str, int] = {}
    try:
        for item in rdk.ItemList():
            tname = ctx_fmt.canonical_type_name(item.Type())
            counts_by_type[tname] = counts_by_type.get(tname, 0) + 1
    except Exception:
        counts_by_type = {}

    skeleton: list[dict[str, Any]] = []
    try:
        for child in station.Childs()[:25]:
            skeleton.append(
                {
                    "item_id": str(child.item),
                    "name": child.Name(),
                    "type": ctx_fmt.canonical_type_name(child.Type()),
                }
            )
    except Exception:
        skeleton = []

    return {
        "station_id": station_id,
        "station_name": station_name,
        "selected_items": selected_items,
        "counts_by_type": counts_by_type,
        "top_level_skeleton": skeleton,
    }


class SelectionPoller(QtCore.QThread):
    """Adaptive background poller emitting plain-Python RoboDK selection snapshots."""

    selection_changed = QtCore.Signal(dict)
    connection_state_changed = QtCore.Signal(bool, str)

    ACTIVE_POLL_S = 0.10
    BACKGROUND_POLL_S = 1.50
    SLEEP_STEP_S = 0.05

    def __init__(
        self,
        host: str = "localhost",
        port: int = 20500,
        robodk_pid: Optional[int] = None,
        parent: Optional[QtCore.QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._host = host or "localhost"
        self._port = int(port)
        self._robodk_pid = robodk_pid
        self._own_pid = os.getpid()
        self._lock = threading.Lock()
        self._paused = False

    def set_paused(self, paused: bool) -> None:
        """Pause or resume polling (e.g. while an ACP prompt turn is active)."""
        with self._lock:
            self._paused = bool(paused)

    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    def _sleep_interruptible(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while not self.isInterruptionRequested():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(self.SLEEP_STEP_S, remaining))

    def _is_focused(self) -> bool:
        fg_pid = win32_utils.get_foreground_pid()
        if not fg_pid:
            return True
        if fg_pid == self._own_pid:
            return True
        return bool(self._robodk_pid and fg_pid == self._robodk_pid)

    def run(self) -> None:
        rdk: Optional[robolink.Robolink] = None
        last_snapshot: Optional[dict[str, Any]] = None
        last_connected: Optional[bool] = None

        while not self.isInterruptionRequested():
            if self.is_paused():
                self._sleep_interruptible(self.SLEEP_STEP_S)
                continue

            if rdk is None:
                try:
                    rdk = robolink.Robolink(robodk_ip=self._host, port=self._port, robodk_path="")
                except Exception:
                    rdk = None

            if rdk is None or not rdk._is_connected():
                if last_connected is not False:
                    last_connected = False
                    self.connection_state_changed.emit(False, "RoboDK disconnected")
                rdk = None
                self._sleep_interruptible(self.BACKGROUND_POLL_S)
                continue

            if last_connected is not True:
                last_connected = True
                self.connection_state_changed.emit(True, f"Connected ({self._port})")

            try:
                snapshot = collect_station_snapshot(rdk)
                if snapshot != last_snapshot:
                    last_snapshot = snapshot
                    self.selection_changed.emit(snapshot)
            except Exception as exc:
                rdk = None
                if last_connected is not False:
                    last_connected = False
                    self.connection_state_changed.emit(False, str(exc))

            interval = self.ACTIVE_POLL_S if self._is_focused() else self.BACKGROUND_POLL_S
            self._sleep_interruptible(interval)

        if rdk is not None:
            try:
                rdk.Disconnect()
            except Exception:
                pass
