"""Track SMS sends for hourly rate limiting (max 5 per rolling hour)."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone

from .paths import DATA_DIR
from .storage import utc_now_iso

log = logging.getLogger("webmonitor.sms_rate")

PATH = DATA_DIR / "sms_rate.json"
MAX_SMS_PER_HOUR = 5
_WINDOW = timedelta(hours=1)
_lock = threading.RLock()


def _parse_iso(ts: str) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return t
    except ValueError:
        return None


def _load_sent_times() -> list[str]:
    if not PATH.is_file():
        return []
    try:
        with open(PATH, encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("sent_at") if isinstance(data, dict) else []
        if not isinstance(raw, list):
            return []
        return [str(x) for x in raw]
    except (OSError, json.JSONDecodeError):
        return []


def _save_sent_times(times: list[str]) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(PATH, "w", encoding="utf-8") as f:
        json.dump({"sent_at": times}, f, indent=2)


def _prune_and_count_recent() -> tuple[list[str], int]:
    """Return (recent timestamps in window, count)."""
    cutoff = datetime.now(timezone.utc) - _WINDOW
    times = _load_sent_times()
    recent: list[str] = []
    for t in times:
        dt = _parse_iso(t)
        if dt and dt > cutoff:
            recent.append(t)
    if len(recent) != len(times):
        _save_sent_times(recent)
    return recent, len(recent)


def can_send_sms() -> bool:
    with _lock:
        recent, n = _prune_and_count_recent()
        return n < MAX_SMS_PER_HOUR


def record_sms_sent() -> None:
    with _lock:
        recent, _ = _prune_and_count_recent()
        recent.append(utc_now_iso())
        _save_sent_times(recent)
