"""Append-only log of detected content changes (local JSON)."""

from __future__ import annotations

import json
import logging
import threading

from .paths import DATA_DIR

log = logging.getLogger("webmonitor.change_log")

PATH = DATA_DIR / "change_log.json"
MAX_ENTRIES = 5000
_lock = threading.RLock()


def _load_entries() -> list[dict]:
    if not PATH.is_file():
        return []
    try:
        with open(PATH, encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("entries") if isinstance(data, dict) else []
        if not isinstance(raw, list):
            return []
        return [x for x in raw if isinstance(x, dict)]
    except (OSError, json.JSONDecodeError):
        return []


def _save_entries(entries: list[dict]) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(PATH, "w", encoding="utf-8") as f:
        json.dump({"entries": entries}, f, indent=2)


def append_change(
    monitor_id: str,
    site_name: str,
    summary: str,
    at_iso: str,
    *,
    detection_debug: str | None = None,
) -> None:
    with _lock:
        entries = _load_entries()
        row: dict = {
            "at": at_iso,
            "monitor_id": str(monitor_id),
            "name": str(site_name),
            "summary": str(summary)[:8000],
        }
        if detection_debug:
            row["detection_debug"] = str(detection_debug)[:12000]
        entries.append(row)
        if len(entries) > MAX_ENTRIES:
            entries = entries[-MAX_ENTRIES:]
        _save_entries(entries)


def list_changes(limit: int = 500) -> list[dict]:
    with _lock:
        entries = _load_entries()
    if limit <= 0:
        return []
    tail = entries[-limit:]
    return list(reversed(tail))
