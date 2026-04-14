"""Format stored UTC ISO timestamps for UI (default: Europe/CET+CEST)."""

from __future__ import annotations

import os
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None  # type: ignore[misc, assignment]

# IANA zone that follows CET (UTC+1) and CEST (UTC+2); same offset rules as "CET"
_DEFAULT_TZ = "Europe/Amsterdam"


def display_timezone_name() -> str:
    return os.environ.get("WEBMONITOR_DISPLAY_TZ", _DEFAULT_TZ)


def format_cet(iso_str: str | None) -> str:
    """Parse UTC ISO string from storage; return local time in configured zone."""
    if not iso_str or not str(iso_str).strip():
        return ""
    s = str(iso_str).strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return s
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if ZoneInfo is None:
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    tz_name = display_timezone_name()
    try:
        local = dt.astimezone(ZoneInfo(tz_name))
    except Exception:
        local = dt.astimezone(ZoneInfo(_DEFAULT_TZ))
    abbr = local.tzname() or ""
    return local.strftime(f"%Y-%m-%d %H:%M:%S {abbr}")
