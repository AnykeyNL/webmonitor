"""Per-feed JSON archive of the last N RSS/Atom items."""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path

from .paths import DATA_DIR

log = logging.getLogger("webmonitor.rss_archive")

RSS_FEEDS_DIR = DATA_DIR / "rss_feeds"
MAX_STORED_ITEMS = 100
_lock = threading.RLock()


def _safe_monitor_file_id(monitor_id: str) -> str:
    s = re.sub(r"[^\w\-.]", "_", monitor_id.strip())[:200]
    return s or "unknown"


def archive_path(monitor_id: str) -> Path:
    return RSS_FEEDS_DIR / f"{_safe_monitor_file_id(monitor_id)}.json"


def load_archive(monitor_id: str) -> tuple[list[dict], str | None]:
    """Return (items newest-first merged list, updated_at iso or None)."""
    path = archive_path(monitor_id)
    if not path.is_file():
        return [], None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return [], None
        raw = data.get("items")
        if not isinstance(raw, list):
            return [], None
        items = [x for x in raw if isinstance(x, dict) and x.get("id")]
        ua = data.get("updated_at")
        return items, str(ua) if ua else None
    except (OSError, json.JSONDecodeError) as e:
        log.warning("RSS archive read failed %s: %s", path, e)
        return [], None


def merge_and_save(monitor_id: str, current_fetch: list[dict], updated_at: str) -> None:
    """
    Merge current feed parse with stored items; keep up to MAX_STORED_ITEMS unique by id.
    current_fetch is ordered as returned by the feed (typically newest first).
    """
    if not current_fetch:
        return
    with _lock:
        previous, _ = load_archive(monitor_id)
        by_id: dict[str, dict] = {}
        order: list[str] = []

        for it in current_fetch:
            iid = str(it.get("id") or "").strip()
            if not iid or iid in by_id:
                continue
            by_id[iid] = {
                "id": iid,
                "title": str(it.get("title") or "")[:2000],
                "link": str(it.get("link") or "")[:4000],
                "published": str(it.get("published") or "")[:300],
                "summary": str(it.get("summary") or "")[:2000],
            }
            order.append(iid)

        for it in previous:
            iid = str(it.get("id") or "").strip()
            if not iid or iid in by_id:
                continue
            if len(order) >= MAX_STORED_ITEMS:
                break
            by_id[iid] = it
            order.append(iid)

        items = [by_id[i] for i in order[:MAX_STORED_ITEMS]]

        path = archive_path(monitor_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "monitor_id": monitor_id,
                    "updated_at": updated_at,
                    "items": items,
                },
                f,
                indent=2,
            )


def delete_archive(monitor_id: str) -> None:
    path = archive_path(monitor_id)
    try:
        if path.is_file():
            path.unlink()
    except OSError as e:
        log.warning("RSS archive delete failed %s: %s", path, e)
