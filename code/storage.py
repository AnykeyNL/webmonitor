"""JSON persistence for monitors and runtime state."""

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from .paths import DATA_DIR

MONITORS_PATH = DATA_DIR / "monitors.json"
STATE_PATH = DATA_DIR / "state.json"

io_lock = threading.RLock()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class MonitorConfig:
    id: str
    name: str
    url: str
    fetch_url: str = ""
    check_changes: bool = True
    check_health: bool = True
    interval_seconds: int = 300
    enabled: bool = True
    sms_on_change: bool = True
    sms_on_health_failure: bool = False
    verify_tls: bool = True
    openai_validate: bool = True
    monitor_kind: str = "page"
    include_subpages: bool = False
    subpages_max_pages: int = 500
    expand_linked_files: bool = False
    manifest_keys: str = ""
    linked_files_max: int = 500


@dataclass
class MonitorState:
    last_run_at: str | None = None
    last_hash: str | None = None
    baseline_ready: bool = False
    last_health_ok: bool | None = None
    last_status_code: int | None = None
    last_response_ms: float | None = None
    last_check_at: str | None = None
    last_error: str | None = None
    last_change_at: str | None = None
    last_change_summary: str | None = None
    last_snapshot_text: str | None = None
    rss_seen_ids: list[str] | None = None
    subpage_hashes: dict[str, str] | None = None


def _clamp_subpages_max(v: Any) -> int:
    return _clamp_linked_files_max(v)


def _clamp_linked_files_max(v: Any) -> int:
    try:
        n = int(v if v is not None else 500)
    except (TypeError, ValueError):
        n = 500
    return max(1, min(500, n))


def default_monitors_doc() -> dict[str, Any]:
    return {"monitors": []}


def _norm_kind(v: Any) -> str:
    s = str(v or "page").strip().lower()
    return s if s in ("page", "rss", "json") else "page"


def load_monitors() -> list[MonitorConfig]:
    with io_lock:
        if not MONITORS_PATH.is_file():
            return []
        with open(MONITORS_PATH, encoding="utf-8") as f:
            raw = json.load(f)
        items = raw.get("monitors") if isinstance(raw, dict) else []
        out: list[MonitorConfig] = []
        for m in items:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or "").strip() or str(uuid.uuid4())
            out.append(
                MonitorConfig(
                    id=mid,
                    name=str(m.get("name") or "Untitled").strip() or "Untitled",
                    url=str(m.get("url") or "").strip(),
                    fetch_url=str(m.get("fetch_url") or "").strip(),
                    check_changes=bool(m.get("check_changes", True)),
                    check_health=bool(m.get("check_health", True)),
                    interval_seconds=max(30, int(m.get("interval_seconds") or 300)),
                    enabled=bool(m.get("enabled", True)),
                    sms_on_change=bool(m.get("sms_on_change", True)),
                    sms_on_health_failure=bool(m.get("sms_on_health_failure", False)),
                    verify_tls=bool(m.get("verify_tls", True)),
                    openai_validate=bool(m.get("openai_validate", True)),
                    monitor_kind=_norm_kind(m.get("monitor_kind", "page")),
                    include_subpages=bool(m.get("include_subpages", False)),
                    subpages_max_pages=_clamp_subpages_max(m.get("subpages_max_pages")),
                    expand_linked_files=bool(m.get("expand_linked_files", False)),
                    manifest_keys=str(m.get("manifest_keys") or "").strip(),
                    linked_files_max=_clamp_linked_files_max(m.get("linked_files_max")),
                )
            )
        return out


def save_monitors(monitors: list[MonitorConfig]) -> None:
    with io_lock:
        doc = {"monitors": [asdict(m) for m in monitors]}
        MONITORS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(MONITORS_PATH, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2)


def load_state() -> dict[str, MonitorState]:
    with io_lock:
        if not STATE_PATH.is_file():
            return {}
        with open(STATE_PATH, encoding="utf-8") as f:
            raw = json.load(f)
        inner = raw.get("monitors") if isinstance(raw, dict) else {}
        out: dict[str, MonitorState] = {}
        if not isinstance(inner, dict):
            return out
        for mid, s in inner.items():
            if not isinstance(s, dict):
                continue
            out[str(mid)] = MonitorState(
                last_run_at=s.get("last_run_at"),
                last_hash=s.get("last_hash"),
                baseline_ready=bool(s.get("baseline_ready", False)),
                last_health_ok=s.get("last_health_ok"),
                last_status_code=s.get("last_status_code"),
                last_response_ms=s.get("last_response_ms"),
                last_check_at=s.get("last_check_at"),
                last_error=s.get("last_error"),
                last_change_at=s.get("last_change_at"),
                last_change_summary=s.get("last_change_summary"),
                last_snapshot_text=s.get("last_snapshot_text"),
                rss_seen_ids=s.get("rss_seen_ids") if isinstance(s.get("rss_seen_ids"), list) else None,
                subpage_hashes=(
                    {str(k): str(v) for k, v in s.get("subpage_hashes").items()}
                    if isinstance(s.get("subpage_hashes"), dict)
                    else None
                ),
            )
        return out


def save_state(state: dict[str, MonitorState]) -> None:
    with io_lock:
        doc = {
            "monitors": {
                k: {
                    "last_run_at": v.last_run_at,
                    "last_hash": v.last_hash,
                    "baseline_ready": v.baseline_ready,
                    "last_health_ok": v.last_health_ok,
                    "last_status_code": v.last_status_code,
                    "last_response_ms": v.last_response_ms,
                    "last_check_at": v.last_check_at,
                    "last_error": v.last_error,
                    "last_change_at": v.last_change_at,
                    "last_change_summary": v.last_change_summary,
                    "last_snapshot_text": v.last_snapshot_text,
                    "rss_seen_ids": v.rss_seen_ids,
                    "subpage_hashes": v.subpage_hashes,
                }
                for k, v in state.items()
            }
        }
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2)


def get_or_create_state(state: dict[str, MonitorState], monitor_id: str) -> MonitorState:
    if monitor_id not in state:
        state[monitor_id] = MonitorState()
    return state[monitor_id]
