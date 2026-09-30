"""One monitoring pass: update state, optionally send SMS."""

from __future__ import annotations

import copy
import hashlib
import logging
from collections.abc import Callable
from datetime import datetime, timezone

from .change_log import append_change
from .openai_validate import openai_configured, validate_meaningful_change
from .rss_feed import fetch_rss_feed
from .snapshot_diff import build_detection_debug
from .sms_client import send_sms_notification, sms_configured
from .storage import (
    MonitorConfig,
    MonitorState,
    get_or_create_state,
    io_lock,
    load_monitors,
    load_state,
    save_state,
    utc_now_iso,
)
from .data_manifest import (
    DataFileItem,
    build_combined_data_snapshot_text,
    build_data_hash_map,
    build_url_list_for_json_monitor,
    fetch_data_bundle,
)
from .site_crawl import (
    FetchedPage,
    build_combined_snapshot_text,
    build_subpage_hash_map,
    changed_urls,
    crawl_and_fetch_subpages,
    extract_url_sections,
    hash_maps_equal,
)
from .watcher import (
    MAX_SNAPSHOT_CHARS,
    CheckResult,
    fetch_url,
    normalized_visible_text,
    visible_snapshot_hash,
)

log = logging.getLogger("webmonitor.engine")

RSS_SEEN_CAP = 5000


def _merge_rss_seen(prev: list[str] | None, current_fps: list[str]) -> list[str]:
    """Keep insertion order, dedupe, cap length so persisted state stays bounded."""
    merged = list(dict.fromkeys((prev or []) + current_fps))
    if len(merged) > RSS_SEEN_CAP:
        merged = merged[-RSS_SEEN_CAP:]
    return merged


def _process_monitor_rss(
    m: MonitorConfig,
    st: MonitorState,
    result: CheckResult,
    messages: list[str],
    now: str,
) -> list[str]:
    """Detect changes by new feed item fingerprints, not snapshot hash."""
    try:
        items = result.rss_items or []
        fps = [fp for fp, _ in items]
        fp_to_title = dict(items)
        new_text = (
            (result.plain_snapshot or "")[:MAX_SNAPSHOT_CHARS]
            if result.plain_snapshot
            else ""
        )

        st.last_hash = None

        if not st.baseline_ready or st.rss_seen_ids is None:
            st.baseline_ready = True
            st.rss_seen_ids = _merge_rss_seen(None, fps)
            st.last_snapshot_text = new_text
            return messages

        seen = set(st.rss_seen_ids or [])
        new_fps = [fp for fp in fps if fp and fp not in seen]

        st.last_snapshot_text = new_text
        st.rss_seen_ids = _merge_rss_seen(st.rss_seen_ids, fps)

        if not new_fps:
            return messages

        titles = [fp_to_title.get(fp, fp) for fp in new_fps[:30]]
        detail = "New RSS item(s): " + " · ".join(titles)
        if len(new_fps) > 30:
            detail += f" (+{len(new_fps) - 30} more)"

        st.last_change_at = now
        st.last_change_summary = detail[:4000]

        debug_lines = [
            f"Detection: RSS new items ({len(new_fps)} new of {len(fps)} in feed)",
        ]
        for fp in new_fps[:80]:
            debug_lines.append(f"  + {fp}")
            debug_lines.append(f"      {fp_to_title.get(fp, '')}")
        det = "\n".join(debug_lines)[:12000]

        try:
            append_change(m.id, m.name, detail, now, detection_debug=det)
        except Exception as e:
            log.warning("Change log failed: %s", e)

        if m.sms_on_change and sms_configured():
            messages.append(_format_change_sms(m.name, detail))

        return messages
    finally:
        rec = result.rss_item_records
        if rec:
            try:
                from .rss_archive import merge_and_save

                merge_and_save(m.id, rec, now)
            except Exception as e:
                log.warning("RSS feed archive save failed: %s", e)


def effective_fetch_url(m: MonitorConfig) -> str:
    """URL used for HTTP fetches; optional per-monitor inner/initial page."""
    fu = (m.fetch_url or "").strip()
    return fu or (m.url or "").strip()


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return t
    except ValueError:
        return None


def _seconds_since(ts: str | None) -> float | None:
    dt = _parse_iso(ts)
    if dt is None:
        return None
    return (datetime.now(timezone.utc) - dt).total_seconds()


def _sms_fallback_preview(body: bytes, plain: str | None) -> str:
    if plain and plain.strip():
        t = plain.replace("\n", " ").strip()
    else:
        t = body[:400].decode("utf-8", errors="replace").replace("\n", " ").strip()
    if not t:
        return "Content updated"
    return (t[:156] + "…") if len(t) > 159 else t


def _format_change_sms(site_name: str, detail: str) -> str:
    """Single SMS line, total length capped at 160 (GSM single segment)."""
    s = f"{site_name}: {detail}".strip()
    return s[:160]


def _combined_unit_hash(hash_map: dict[str, str]) -> str:
    parts = [f"{u}\n{h}\n" for u, h in sorted(hash_map.items())]
    return hashlib.sha256("".join(parts).encode("utf-8")).hexdigest()


def _apply_health_from_seed(
    m: MonitorConfig,
    st: MonitorState,
    seed: CheckResult,
    messages: list[str],
) -> None:
    prev_health = st.last_health_ok
    health_ok = (
        seed.ok
        and seed.status_code is not None
        and 200 <= seed.status_code < 400
    )
    if m.check_health:
        st.last_health_ok = health_ok
        if (
            m.sms_on_health_failure
            and sms_configured()
            and prev_health is not False
            and not health_ok
        ):
            messages.append(
                f"[WebMonitor] DOWN: {m.name}\n{seed.error or seed.status_code or 'unreachable'}"
            )
    else:
        st.last_health_ok = None


def _process_monitor_file_bundle(
    m: MonitorConfig,
    st: MonitorState,
    seed: CheckResult,
    messages: list[str],
    now: str,
    *,
    hash_map: dict[str, str],
    combined: str,
    empty_error: str,
    change_noun: str,
    new_partial_for_changed: Callable[[set[str]], str],
    save_archive: Callable[[], None],
) -> list[str]:
    st.last_check_at = now
    st.last_error = seed.error
    st.last_status_code = seed.status_code
    st.last_response_ms = seed.response_ms
    _apply_health_from_seed(m, st, seed, messages)

    if not m.check_changes:
        return messages

    if not hash_map:
        st.last_error = st.last_error or empty_error
        return messages

    unit_hash = _combined_unit_hash(hash_map)

    if not st.baseline_ready:
        st.baseline_ready = True
        st.subpage_hashes = dict(hash_map)
        st.last_hash = unit_hash
        st.last_snapshot_text = combined
        return messages

    if hash_maps_equal(st.subpage_hashes, hash_map):
        st.subpage_hashes = dict(hash_map)
        st.last_hash = unit_hash
        st.last_snapshot_text = combined
        return messages

    changed = changed_urls(st.subpage_hashes, hash_map)
    prev_snapshot_raw = st.last_snapshot_text or ""
    prev_hash_val = st.last_hash
    old_partial = extract_url_sections(prev_snapshot_raw, changed)
    new_partial = new_partial_for_changed(changed)

    meaningful = True
    summary: str | None = None
    if m.openai_validate and openai_configured() and (old_partial or new_partial):
        meaningful, summary = validate_meaningful_change(
            old_partial or f"(no prior text for changed {change_noun})",
            new_partial,
            m.name,
        )

    st.subpage_hashes = dict(hash_map)
    st.last_hash = unit_hash
    st.last_snapshot_text = combined

    if not meaningful:
        return messages

    st.last_change_at = now
    n = len(changed)
    if summary and summary.strip():
        detail = summary.strip()
    else:
        sample = sorted(changed)[:3]
        detail = f"{n} {change_noun} changed"
        if sample:
            detail += ": " + ", ".join(sample)
        if n > 3:
            detail += f" (+{n - 3} more)"
    st.last_change_summary = detail[:4000]

    try:
        detection_debug = build_detection_debug(
            old_partial,
            new_partial,
            prev_hash_val,
            unit_hash,
        )
        append_change(
            m.id,
            m.name,
            detail,
            now,
            detection_debug=detection_debug,
        )
    except Exception as e:
        log.warning("Change log failed: %s", e)

    try:
        save_archive()
    except Exception as e:
        log.warning("Archive save failed: %s", e)

    if m.sms_on_change and sms_configured():
        messages.append(_format_change_sms(m.name, detail))

    return messages


def process_monitor_subpages(
    m: MonitorConfig,
    st: MonitorState,
    seed: CheckResult,
    pages: list[FetchedPage],
    messages: list[str],
    now: str,
) -> list[str]:
    hash_map = build_subpage_hash_map(pages)
    combined = build_combined_snapshot_text(pages)
    page_bodies = [
        (fp.url, fp.result.body)
        for fp in pages
        if fp.html and fp.result.body
    ]

    def save() -> None:
        if not page_bodies:
            return
        from .page_archive import save_multi_page_edition

        save_multi_page_edition(
            m,
            page_bodies,
            effective_fetch_url(m),
            m.verify_tls,
            now,
        )

    return _process_monitor_file_bundle(
        m,
        st,
        seed,
        messages,
        now,
        hash_map=hash_map,
        combined=combined,
        empty_error="No HTML pages under URL prefix",
        change_noun="page(s)",
        new_partial_for_changed=lambda ch: build_combined_snapshot_text(
            pages, urls_filter=ch
        ),
        save_archive=save,
    )


def tick_monitor_json(m: MonitorConfig, st: MonitorState) -> list[str]:
    target = effective_fetch_url(m)
    messages: list[str] = []
    now = utc_now_iso()

    seed = fetch_url(target, verify_tls=m.verify_tls)
    if not m.check_changes:
        st.last_check_at = now
        st.last_error = seed.error
        st.last_status_code = seed.status_code
        st.last_response_ms = seed.response_ms
        _apply_health_from_seed(m, st, seed, messages)
        return messages

    urls, list_err = build_url_list_for_json_monitor(
        target,
        m.expand_linked_files,
        m.manifest_keys,
        m.linked_files_max,
        seed,
    )
    if list_err:
        st.last_check_at = now
        st.last_error = list_err
        st.last_status_code = seed.status_code
        st.last_response_ms = seed.response_ms
        _apply_health_from_seed(m, st, seed, messages)
        return messages

    items: list[DataFileItem] = fetch_data_bundle(urls, m.verify_tls)
    hash_map = build_data_hash_map(items)
    combined = build_combined_data_snapshot_text(items)
    file_bodies = [
        (it.url, it.result.body)
        for it in items
        if it.has_content and it.result.body
    ]

    def save() -> None:
        if not file_bodies:
            return
        from .page_archive import save_multi_file_edition

        save_multi_file_edition(m, file_bodies, target, now)

    return _process_monitor_file_bundle(
        m,
        st,
        seed,
        messages,
        now,
        hash_map=hash_map,
        combined=combined,
        empty_error="No JSON/YAML content fetched",
        change_noun="file(s)",
        new_partial_for_changed=lambda ch: build_combined_data_snapshot_text(
            items, urls_filter=ch
        ),
        save_archive=save,
    )


def tick_monitor_subpages(m: MonitorConfig, st: MonitorState) -> list[str]:
    target = effective_fetch_url(m)
    messages: list[str] = []
    now = utc_now_iso()

    seed = fetch_url(target, verify_tls=m.verify_tls)
    if not m.check_changes:
        st.last_check_at = now
        st.last_error = seed.error
        st.last_status_code = seed.status_code
        st.last_response_ms = seed.response_ms
        _apply_health_from_seed(m, st, seed, messages)
        return messages

    _, pages = crawl_and_fetch_subpages(
        target,
        target,
        m.subpages_max_pages,
        m.verify_tls,
        seed_result=seed,
    )
    return process_monitor_subpages(m, st, seed, pages, messages, now)


def process_monitor(
    m: MonitorConfig,
    st: MonitorState,
    result: CheckResult,
) -> list[str]:
    """Apply check result to state; return list of SMS messages to send."""
    messages: list[str] = []
    now = utc_now_iso()

    st.last_check_at = now
    st.last_error = result.error
    st.last_status_code = result.status_code
    st.last_response_ms = result.response_ms

    prev_health = st.last_health_ok
    health_ok = result.ok and result.status_code is not None and 200 <= result.status_code < 400
    if m.check_health:
        st.last_health_ok = health_ok
        if (
            m.sms_on_health_failure
            and sms_configured()
            and prev_health is not False
            and not health_ok
        ):
            messages.append(
                f"[WebMonitor] DOWN: {m.name}\n{result.error or result.status_code or 'unreachable'}"
            )
    else:
        st.last_health_ok = None

    if not m.check_changes:
        return messages

    kind = (m.monitor_kind or "page").strip().lower()

    if kind == "rss":
        if result.rss_items is not None:
            return _process_monitor_rss(m, st, result, messages, now)
        return messages

    if result.body is not None:
        new_text = normalized_visible_text(result.body)
        h = visible_snapshot_hash(new_text)
    else:
        return messages

    if not st.baseline_ready:
        st.last_hash = h
        st.baseline_ready = True
        st.last_snapshot_text = new_text
        return messages

    # Authoritative: same visible snapshot means no change (hash alone can disagree if
    # legacy state used a full-body hash or normalization differed).
    if new_text == (st.last_snapshot_text or ""):
        st.last_hash = h
        st.last_snapshot_text = new_text
        return messages

    if st.last_hash == h:
        st.last_snapshot_text = new_text
        return messages

    old_snap = (st.last_snapshot_text or "").strip()
    prev_snapshot_raw = st.last_snapshot_text or ""
    prev_hash_val = st.last_hash
    meaningful = True
    summary: str | None = None
    if m.openai_validate and openai_configured() and old_snap:
        meaningful, summary = validate_meaningful_change(old_snap, new_text, m.name)

    st.last_hash = h
    st.last_snapshot_text = new_text

    if not meaningful:
        return messages

    st.last_change_at = now
    if summary and summary.strip():
        detail = summary.strip()
    else:
        detail = _sms_fallback_preview(result.body or b"", result.plain_snapshot)
    st.last_change_summary = detail[:4000]
    try:
        detection_debug = build_detection_debug(
            prev_snapshot_raw,
            new_text,
            prev_hash_val,
            h,
        )
        append_change(
            m.id,
            m.name,
            detail,
            now,
            detection_debug=detection_debug,
        )
    except Exception as e:
        log.warning("Change log failed: %s", e)

    if result.body:
        try:
            from .page_archive import save_page_archive_edition

            save_page_archive_edition(
                m,
                result.body,
                effective_fetch_url(m),
                m.verify_tls,
                now,
            )
        except Exception as e:
            log.warning("Page archive failed: %s", e)

    if m.sms_on_change and sms_configured():
        messages.append(_format_change_sms(m.name, detail))

    return messages


def tick_monitor(m: MonitorConfig, st: MonitorState) -> list[str]:
    """Fetch URL and return SMS messages."""
    target = effective_fetch_url(m)
    if not target:
        st.last_error = "Missing URL"
        st.last_check_at = utc_now_iso()
        return []

    if not m.check_changes and not m.check_health:
        st.last_check_at = utc_now_iso()
        st.last_error = "Nothing to check (enable changes or health)"
        return []

    kind = (m.monitor_kind or "page").strip().lower()
    if kind == "rss":
        result = fetch_rss_feed(target, verify_tls=m.verify_tls)
        return process_monitor(m, st, result)
    if kind == "json":
        return tick_monitor_json(m, st)
    if m.include_subpages:
        return tick_monitor_subpages(m, st)
    result = fetch_url(target, verify_tls=m.verify_tls)
    return process_monitor(m, st, result)


def run_due_monitors() -> None:
    """Load config/state, run due monitors, persist state, send SMS."""
    with io_lock:
        monitors = load_monitors()
        state = load_state()

    to_send: list[str] = []
    pending: dict[str, MonitorState] = {}

    for m in monitors:
        if not m.enabled:
            continue
        st = get_or_create_state(state, m.id)
        elapsed = _seconds_since(st.last_run_at)
        if elapsed is not None and elapsed < m.interval_seconds:
            continue

        st.last_run_at = utc_now_iso()
        try:
            msgs = tick_monitor(m, st)
            to_send.extend(msgs)
        except Exception as e:
            log.exception("Monitor %s failed", m.id)
            st.last_error = str(e)
            st.last_check_at = utc_now_iso()
        pending[m.id] = st

    if pending:
        with io_lock:
            merged = load_state()
            for mid, st in pending.items():
                merged[mid] = st
            save_state(merged)

    for msg in to_send:
        try:
            if not send_sms_notification(msg):
                log.warning("SMS skipped (hourly limit or gateway)")
        except Exception as e:
            log.warning("SMS failed: %s", e)


def run_one_monitor(monitor_id: str) -> tuple[str, str | None]:
    """Run a single check immediately (manual or post-save). Returns (result, detail)."""
    with io_lock:
        monitors = load_monitors()
        state = load_state()

    m = next((x for x in monitors if x.id == monitor_id), None)
    if m is None:
        return "missing", None

    st = get_or_create_state(state, monitor_id)
    before = copy.copy(st)
    last_change_before = before.last_change_at

    st.last_run_at = utc_now_iso()
    to_send: list[str] = []
    try:
        to_send = tick_monitor(m, st)
    except Exception as e:
        log.exception("Manual check failed for %s", monitor_id)
        st.last_error = str(e)
        st.last_check_at = utc_now_iso()

    with io_lock:
        merged = load_state()
        merged[monitor_id] = st
        save_state(merged)

    for msg in to_send:
        try:
            if not send_sms_notification(msg):
                log.warning("SMS skipped (hourly limit or gateway)")
        except Exception as e:
            log.warning("SMS failed: %s", e)

    if st.last_error:
        return "error", st.last_error

    if m.check_changes:
        if not before.baseline_ready and st.baseline_ready:
            return "baseline", None
        if before.baseline_ready and st.last_change_at and st.last_change_at != last_change_before:
            return "changed", None
        if st.baseline_ready:
            return "same", None
        return "pending", None

    return "ok", None
