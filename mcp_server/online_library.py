"""Official RoboDK Online Library catalog cache, engineering search, and CDN downloader.

Security & Performance:
- Fetches the public catalog index from https://cdn.robodk.com/library-robots/bundlerdklib.js
  and caches parsed JSON locally for 24h (search latency < 5 ms after warm-up).
- Downloads ONLY catalog-verified filenames from https://cdn.robodk.com/downloads-library/
  with strict filename sanitization, extension allowlist, HTTPS host check, streaming
  size cap (100 MB), and atomic local file caching.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

CATALOG_BUNDLE_URL = "https://cdn.robodk.com/library-robots/bundlerdklib.js"
CDN_DOWNLOAD_BASE = "https://cdn.robodk.com/downloads-library"
ALLOWED_DOWNLOAD_HOST = "cdn.robodk.com"
ALLOWED_EXTENSIONS = frozenset({".robot", ".tool", ".sld", ".rdk"})
CATALOG_TTL_SECONDS = 24 * 3600
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
HTTP_TIMEOUT_SECONDS = 30
USER_AGENT = "RoboDK-MCP-OnlineLibrary/1.0"

MT_TO_TYPE: dict[str, str] = {
    "R": "robot",
    "E": "external_axis",
    "T": "tool",
}

MT_TO_CDN_DIR: dict[str, str] = {
    "R": "library-robots",
    "E": "library-robots",
    "T": "library-tools",
}

# Match each catalog entry: "<id>":{MT:"R", ...}
_ENTRY_START_RE = re.compile(r'"([^"\\]+)":\{MT:"([A-Z])",')
_JS_KEY_RE = re.compile(r'([,{])([A-Za-z_][A-Za-z0-9_]*):')
_LEADING_DOT_NUM_RE = re.compile(r'(?<=[:\[,])(\.\d+)')


def get_cache_dir() -> Path:
    """Return local cache directory for RoboDK online library catalog & models."""
    override = os.environ.get("ROBODK_ONLINE_CACHE_DIR", "").strip()
    if override:
        base = Path(override).expanduser().resolve()
    else:
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            base = Path(local_app) / "robodk_mcp_cache"
        else:
            base = Path(tempfile.gettempdir()) / "robodk_mcp_cache"
    base.mkdir(parents=True, exist_ok=True)
    return base


def get_models_cache_dir() -> Path:
    models_dir = get_cache_dir() / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    return models_dir


def _is_safe_filename(filename: str) -> bool:
    if not filename or "\x00" in filename:
        return False
    if "/" in filename or "\\" in filename or ".." in filename:
        return False
    p = Path(filename)
    return p.name == filename and p.suffix.lower() in ALLOWED_EXTENSIONS


def _extract_balanced_braces(text: str, open_brace_idx: int) -> str | None:
    depth = 0
    in_str = False
    escaped = False
    for idx in range(open_brace_idx, len(text)):
        ch = text[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx : idx + 1]
    return None


def _js_object_to_dict(js_obj: str) -> dict[str, Any] | None:
    """Convert a simple minified JS object literal (double-quoted strings) to a Python dict."""
    out: list[str] = []
    i = 0
    n = len(js_obj)
    in_str = False
    escaped = False
    buf: list[str] = []

    def _flush_unquoted() -> None:
        if not buf:
            return
        chunk = "".join(buf)
        buf.clear()
        chunk = _JS_KEY_RE.sub(r'\1"\2":', chunk)
        chunk = _LEADING_DOT_NUM_RE.sub(r"0\1", chunk)
        chunk = chunk.replace("!0", "true").replace("!1", "false")
        out.append(chunk)

    while i < n:
        ch = js_obj[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                _flush_unquoted()
                in_str = True
                out.append(ch)
            else:
                buf.append(ch)
        i += 1
    _flush_unquoted()

    try:
        parsed = json.loads("".join(out))
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _opt_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _opt_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def parse_catalog_bundle(js_text: str) -> list[dict[str, Any]]:
    """Parse RoboDK's bundlerdklib.js into normalized catalog entry dicts."""
    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for match in _ENTRY_START_RE.finditer(js_text):
        entry_id = match.group(1)
        mt = match.group(2)
        if entry_id in seen_ids or mt not in MT_TO_TYPE:
            continue
        brace_idx = match.start() + len(entry_id) + 3  # "<id>":{
        raw_obj = _extract_balanced_braces(js_text, brace_idx)
        if not raw_obj:
            continue
        data = _js_object_to_dict(raw_obj)
        if not data:
            continue

        filename = str(data.get("F") or "").strip()
        if not _is_safe_filename(filename):
            continue

        cdn_dir = MT_TO_CDN_DIR[mt]
        download_url = f"{CDN_DOWNLOAD_BASE}/{cdn_dir}/{urllib.parse.quote(filename)}"
        apps_raw = data.get("AP")
        apps = [str(a) for a in apps_raw if isinstance(a, str)] if isinstance(apps_raw, list) else []

        entries.append(
            {
                "id": entry_id,
                "name": str(data.get("N") or entry_id),
                "filename": filename,
                "model_type": MT_TO_TYPE[mt],
                "brand": str(data.get("B") or ""),
                "model": str(data.get("M") or ""),
                "subtype": str(data.get("T") or ""),
                "axes": _opt_int(data.get("A")),
                "reach_mm": _opt_float(data.get("R")),
                "payload_kg": _opt_float(data.get("P")),
                "weight_kg": _opt_float(data.get("W")),
                "repeatability_mm": _opt_float(data.get("E")),
                "applications": apps,
                "download_url": download_url,
            }
        )
        seen_ids.add(entry_id)

    entries.sort(key=lambda e: (e["model_type"], e["brand"].lower(), e["name"].lower()))
    return entries


def _fetch_catalog_from_cdn() -> list[dict[str, Any]]:
    req = urllib.request.Request(CATALOG_BUNDLE_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
        js_bytes = resp.read()
    js_text = js_bytes.decode("utf-8", errors="replace")
    entries = parse_catalog_bundle(js_text)
    if not entries:
        raise RuntimeError("Parsed 0 entries from RoboDK online library bundle.")
    return entries


def load_catalog(*, force_refresh: bool = False) -> tuple[list[dict[str, Any]], float]:
    """Load the RoboDK online library catalog from local 24h cache or fetch from CDN.

    Returns ``(entries, cache_age_seconds)``.
    """
    cache_file = get_cache_dir() / "online_catalog.json"
    now = time.time()

    if not force_refresh and cache_file.exists():
        try:
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
            fetched_at = float(payload.get("fetched_at", 0))
            entries = payload.get("entries")
            age = max(0.0, now - fetched_at)
            if isinstance(entries, list) and entries and age < CATALOG_TTL_SECONDS:
                return entries, round(age, 1)
        except Exception:
            pass

    entries = _fetch_catalog_from_cdn()
    tmp_path = cache_file.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps({"fetched_at": now, "count": len(entries), "entries": entries}, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp_path, cache_file)
    return entries, 0.0


def search_catalog(
    *,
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
    """Filter RoboDK's online catalog using engineering constraints and text search."""
    entries, cache_age = load_catalog(force_refresh=force_refresh)

    q_tokens = [tok for tok in query.strip().lower().split() if tok]
    brand_q = brand.strip().lower()
    mtype_q = model_type.strip().lower()
    if mtype_q in {"axis", "positioner", "rail", "ext_axis"}:
        mtype_q = "external_axis"
    subtype_q = subtype.strip().lower()
    app_q = application.strip().lower()

    matched: list[tuple[int, dict[str, Any]]] = []
    for entry in entries:
        if mtype_q and entry["model_type"] != mtype_q:
            continue
        if brand_q and brand_q not in entry["brand"].lower():
            continue
        if subtype_q and subtype_q not in entry["subtype"].lower():
            continue
        if dof is not None and entry["axes"] != int(dof):
            continue
        if min_reach_mm is not None:
            if entry["reach_mm"] is None or entry["reach_mm"] < float(min_reach_mm):
                continue
        if max_reach_mm is not None:
            if entry["reach_mm"] is None or entry["reach_mm"] > float(max_reach_mm):
                continue
        if min_payload_kg is not None:
            if entry["payload_kg"] is None or entry["payload_kg"] < float(min_payload_kg):
                continue
        if max_payload_kg is not None:
            if entry["payload_kg"] is None or entry["payload_kg"] > float(max_payload_kg):
                continue
        if app_q and not any(app_q in a.lower() for a in entry["applications"]):
            continue

        score = 0
        if q_tokens:
            haystack = " ".join(
                [
                    entry["name"],
                    entry["brand"],
                    entry["model"],
                    entry["filename"],
                    entry["subtype"],
                    " ".join(entry["applications"]),
                ]
            ).lower()
            if not all(tok in haystack for tok in q_tokens):
                continue
            q_full = " ".join(q_tokens)
            name_low = entry["name"].lower()
            if name_low == q_full or entry["filename"].lower() == q_full:
                score = 3
            elif name_low.startswith(q_full):
                score = 2
            elif q_full in name_low:
                score = 1

        matched.append((score, entry))

    matched.sort(key=lambda pair: (-pair[0], pair[1]["brand"].lower(), pair[1]["name"].lower()))
    capped = max(1, min(int(limit), 100))
    results = [e for _, e in matched[:capped]]

    return {
        "total_catalog_count": len(entries),
        "matched_count": len(matched),
        "count": len(results),
        "cache_age_seconds": cache_age,
        "results": results,
    }


def resolve_catalog_entry(identifier_or_filename: str, entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Resolve an exact filename, catalog ID, or model name against the verified catalog."""
    raw = (identifier_or_filename or "").strip()
    if not raw:
        raise ValueError("model identifier or filename must not be empty.")
    if "\x00" in raw or "/" in raw or "\\" in raw or ".." in raw:
        raise PermissionError("Invalid model identifier: path separators or traversal are forbidden.")

    low = raw.lower()
    for entry in entries:
        if entry["filename"].lower() == low or entry["id"].lower() == low or entry["name"].lower() == low:
            return entry
    raise ValueError(
        f"Model '{raw}' not found in RoboDK online library catalog. "
        "Call search_online_library() first to get an exact filename or id."
    )


def download_model(
    identifier_or_filename: str,
    *,
    force_refresh: bool = False,
) -> tuple[dict[str, Any], Path, bool]:
    """Download a catalog-verified model from cdn.robodk.com into the local model cache.

    Returns ``(catalog_entry, local_file_path, cache_hit)``.
    """
    entries, _ = load_catalog(force_refresh=False)
    entry = resolve_catalog_entry(identifier_or_filename, entries)

    filename = entry["filename"]
    if not _is_safe_filename(filename):
        raise PermissionError(f"Unsafe catalog filename blocked: '{filename}'")

    url = entry["download_url"]
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.netloc.lower() != ALLOWED_DOWNLOAD_HOST:
        raise PermissionError(f"Blocked download URL outside {ALLOWED_DOWNLOAD_HOST}: {url}")

    local_path = (get_models_cache_dir() / filename).resolve()
    if not force_refresh and local_path.exists() and local_path.stat().st_size > 0:
        return entry, local_path, True

    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    tmp_path = local_path.with_name(f"{filename}.{os.getpid()}.tmp")
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            with tmp_path.open("wb") as fh:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise RuntimeError(
                            f"Download aborted: '{filename}' exceeded {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB limit."
                        )
                    fh.write(chunk)
        if total == 0:
            raise RuntimeError(f"Downloaded empty file for '{filename}' from {url}")
        os.replace(tmp_path, local_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return entry, local_path, False
