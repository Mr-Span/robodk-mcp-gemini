"""Pure-Python context sanitizer and budget formatter for RoboDK station selections."""

from __future__ import annotations

import json
import re
from typing import Any

CONTEXT_START_DELIMITER = "<<<ROBODK_STATION_CONTEXT_UNTRUSTED_DATA>>>"
CONTEXT_END_DELIMITER = "<<<END_ROBODK_STATION_CONTEXT>>>"
MAX_CONTEXT_CHARS = 2800
MAX_NAME_CHARS = 120

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")

_ITEM_TYPE_NAMES: dict[int, str] = {
    1: "station",
    2: "robot",
    3: "frame",
    4: "tool",
    5: "object",
    6: "target",
    7: "curve",
    8: "program",
    9: "instruction",
    10: "python",
    11: "machining",
    12: "ballbarvalidation",
    13: "calibproject",
    14: "valid_iso9283",
    17: "folder",
    18: "robot_arm",
    19: "camera",
    20: "generic",
    21: "robot_axes",
    22: "notes",
}

_EXCLUDED_BODY_KEYS = frozenset({"body", "code", "html", "content", "script", "source", "notes_text", "text"})


def sanitize_name(value: Any, max_len: int = MAX_NAME_CHARS) -> str:
    """Strip control chars/newlines, collapse whitespace, and cap length."""
    if value is None:
        return ""
    cleaned = _CONTROL_CHAR_RE.sub(" ", str(value))
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if max_len > 0 and len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


def canonical_type_name(item_type: Any) -> str:
    """Normalize RoboDK integer or string item type into a concise label."""
    if isinstance(item_type, int):
        return _ITEM_TYPE_NAMES.get(item_type, f"type_{item_type}")
    if isinstance(item_type, str):
        stripped = sanitize_name(item_type, 32).lower()
        if stripped.isdigit():
            return _ITEM_TYPE_NAMES.get(int(stripped), f"type_{stripped}")
        return stripped or "unknown"
    return "unknown"


def _round_numbers(values: Any, digits: int = 3) -> list[float] | None:
    if not isinstance(values, (list, tuple)):
        return None
    out: list[float] = []
    for v in values:
        try:
            out.append(round(float(v), digits))
        except (TypeError, ValueError):
            return None
    return out


def _sanitize_bbox(raw_bbox: Any) -> dict[str, Any] | None:
    if not isinstance(raw_bbox, dict) or not raw_bbox:
        return None
    out: dict[str, Any] = {}
    for k, v in raw_bbox.items():
        key = sanitize_name(k, 32)
        if not key or key in _EXCLUDED_BODY_KEYS:
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[key] = round(float(v), 2)
        elif isinstance(v, (list, tuple)):
            nums = _round_numbers(v, 2)
            if nums is not None:
                out[key] = nums
        elif isinstance(v, str):
            out[key] = sanitize_name(v, 48)
    return out or None


def sanitize_item_record(raw: dict[str, Any], name_limit: int = MAX_NAME_CHARS) -> dict[str, Any]:
    """Sanitize one selected item dict, strictly omitting Notes/Python bodies."""
    type_name = canonical_type_name(raw.get("type"))
    record: dict[str, Any] = {
        "item_id": str(sanitize_name(raw.get("item_id", ""), 64)),
        "name": sanitize_name(raw.get("name", ""), name_limit),
        "type": type_name,
        "parent": sanitize_name(raw.get("parent"), name_limit) if raw.get("parent") else None,
    }
    pose = _round_numbers(raw.get("pose_abs_xyzrxyz"), 3)
    if pose and len(pose) == 6:
        record["pose_abs_xyzrxyz"] = pose

    bbox = _sanitize_bbox(raw.get("bounding_box_world"))
    if bbox:
        record["bounding_box_world"] = bbox

    if type_name in ("robot", "target", "robot_arm", "robot_axes"):
        joints = _round_numbers(raw.get("joints"), 3)
        if joints:
            record["joints"] = joints

    return record


def _sanitize_skeleton(raw_skeleton: Any, name_limit: int = MAX_NAME_CHARS) -> list[dict[str, Any]]:
    if not isinstance(raw_skeleton, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in raw_skeleton:
        if not isinstance(entry, dict):
            continue
        out.append(
            {
                "item_id": str(sanitize_name(entry.get("item_id", ""), 64)),
                "name": sanitize_name(entry.get("name", ""), name_limit),
                "type": canonical_type_name(entry.get("type")),
            }
        )
    return out


def _sanitize_counts(raw_counts: Any) -> dict[str, int]:
    if not isinstance(raw_counts, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in raw_counts.items():
        key = sanitize_name(k, 32)
        if not key:
            continue
        try:
            out[key] = int(v)
        except (TypeError, ValueError):
            continue
    return out


def _render_envelope(payload: dict[str, Any]) -> str:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"{CONTEXT_START_DELIMITER}\n{body}\n{CONTEXT_END_DELIMITER}"


def format_station_context(raw_state: dict[str, Any], max_chars: int = MAX_CONTEXT_CHARS) -> str:
    """Build a bounded, sanitized JSON context envelope wrapped in untrusted delimiters."""
    station_id = str(sanitize_name(raw_state.get("station_id", "0"), 64) or "0")
    station_name = sanitize_name(raw_state.get("station_name", ""), MAX_NAME_CHARS)

    raw_selected = raw_state.get("selected_items") or []
    selected = [sanitize_item_record(item) for item in raw_selected if isinstance(item, dict)]
    counts = _sanitize_counts(raw_state.get("counts_by_type"))
    skeleton = _sanitize_skeleton(raw_state.get("top_level_skeleton"))

    payload: dict[str, Any] = {
        "station_id": station_id,
        "station_name": station_name,
        "selected_items": selected,
        "counts_by_type": counts,
        "top_level_skeleton": skeleton,
    }

    envelope = _render_envelope(payload)
    if len(envelope) <= max_chars:
        return envelope

    payload["truncated"] = True

    # 1. Trim top-level skeleton entries from the tail.
    while payload["top_level_skeleton"]:
        drop = max(1, len(payload["top_level_skeleton"]) // 2)
        payload["top_level_skeleton"] = payload["top_level_skeleton"][:-drop]
        envelope = _render_envelope(payload)
        if len(envelope) <= max_chars:
            return envelope

    # 2. Drop counts_by_type and empty skeleton if still over budget.
    payload.pop("top_level_skeleton", None)
    payload.pop("counts_by_type", None)
    envelope = _render_envelope(payload)
    if len(envelope) <= max_chars:
        return envelope

    # 3. Shed optional per-item fields on selected items from tail to head.
    for idx in range(len(payload["selected_items"]) - 1, -1, -1):
        item = payload["selected_items"][idx]
        for optional_key in ("bounding_box_world", "joints", "pose_abs_xyzrxyz", "parent"):
            if optional_key in item:
                item.pop(optional_key, None)
                envelope = _render_envelope(payload)
                if len(envelope) <= max_chars:
                    return envelope

    # 4. Drop trailing selected items while keeping at least the primary item.
    omitted = 0
    while len(payload["selected_items"]) > 1:
        payload["selected_items"].pop()
        omitted += 1
        payload["selected_omitted"] = omitted
        envelope = _render_envelope(payload)
        if len(envelope) <= max_chars:
            return envelope

    # 5. Last-resort name truncation to strictly satisfy max_chars.
    for cap in (60, 32, 16, 8):
        payload["station_name"] = sanitize_name(payload["station_name"], cap)
        for item in payload["selected_items"]:
            item["name"] = sanitize_name(item["name"], cap)
        envelope = _render_envelope(payload)
        if len(envelope) <= max_chars:
            return envelope

    if payload["selected_items"]:
        payload["selected_items"] = []
        payload["selected_omitted"] = omitted + len(raw_selected)
        envelope = _render_envelope(payload)
    return envelope[:max_chars]


def extract_context_json(envelope: str) -> dict[str, Any]:
    """Parse JSON back out of a formatted context envelope."""
    text = envelope.strip()
    if not text.startswith(CONTEXT_START_DELIMITER) or not text.endswith(CONTEXT_END_DELIMITER):
        raise ValueError("Missing required untrusted context delimiters")
    inner = text[len(CONTEXT_START_DELIMITER) : -len(CONTEXT_END_DELIMITER)].strip()
    return json.loads(inner)
