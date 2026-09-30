#!/usr/bin/env python3
"""Web UI and background scheduler for WebMonitor."""

from __future__ import annotations

import json
import logging
import os
import uuid

from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, abort, redirect, render_template, request, send_from_directory, url_for
from pathlib import Path

from code.change_log import list_changes
from code.display_time import display_timezone_name, format_cet
from code.engine import run_due_monitors, run_one_monitor
from code.openai_validate import openai_configured as openai_ready, test_openai_connection
from code.sms_client import send_sms_notification, sms_configured
from code.sms_rate import MAX_SMS_PER_HOUR
from code.page_archive import (
    content_type_for_archive_file,
    delete_site_archives,
    edition_directory,
    force_page_snapshot,
    format_archived_file_for_display,
    list_editions,
    resolve_edition_file,
)
from code.rss_archive import delete_archive as delete_rss_archive, load_archive as load_rss_archive
from code.storage import (
    MonitorConfig,
    _clamp_linked_files_max,
    _clamp_subpages_max,
    load_monitors,
    load_state,
    save_monitors,
    save_state,
)
from code.urlutil import favicon_url_for_site, hostname_from_url

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("webmonitor")

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("FLASK_SECRET_KEY", "dev-change-me")
if app.config["SECRET_KEY"] == "dev-change-me":
    log.warning(
        "FLASK_SECRET_KEY is unset; using insecure default. Set FLASK_SECRET_KEY in production."
    )

_scheduler: BackgroundScheduler | None = None


@app.template_filter("cet")
def _jinja_cet(iso_value: str | None) -> str:
    return format_cet(iso_value) if iso_value else ""


@app.template_filter("hostname")
def _jinja_hostname(url: str | None) -> str:
    return hostname_from_url(url)


@app.template_filter("favicon_url")
def _jinja_favicon_url(url: str | None) -> str:
    return favicon_url_for_site(url)


def _parse_checkbox(name: str, default: bool) -> bool:
    """Hidden '0' + optional checkbox '1' — use getlist because duplicate keys exist when checked."""
    vals = request.form.getlist(name)
    if not vals:
        return default
    return any(v in ("1", "on", "true", "yes") for v in vals)


def _redirect_after_check(site_name: str, result: str, detail: str | None):
    args: dict[str, str] = {"check": result, "site": site_name}
    if result == "error" and detail:
        args["reason"] = detail[:400]
    return redirect(url_for("index", **args))


def _parse_monitor_kind() -> str:
    v = (request.form.get("monitor_kind") or "page").strip().lower()
    return v if v in ("page", "rss", "json") else "page"


def _parse_int(name: str, default: int) -> int:
    try:
        return max(30, int(request.form.get(name) or default))
    except (TypeError, ValueError):
        return default


@app.route("/")
def index():
    monitors = load_monitors()
    state = load_state()
    return render_template(
        "index.html",
        monitors=monitors,
        state=state,
        sms_ok=sms_configured(),
        openai_ok=openai_ready(),
        display_tz=display_timezone_name(),
        sms_hourly_limit=MAX_SMS_PER_HOUR,
    )


@app.route("/add", methods=["GET", "POST"])
def add_monitor():
    if request.method == "POST":
        m = MonitorConfig(
            id=str(uuid.uuid4()),
            name=(request.form.get("name") or "").strip() or "Untitled",
            url=(request.form.get("url") or "").strip(),
            fetch_url=(request.form.get("fetch_url") or "").strip(),
            check_changes=_parse_checkbox("check_changes", True),
            check_health=_parse_checkbox("check_health", True),
            interval_seconds=_parse_int("interval_seconds", 300),
            enabled=_parse_checkbox("enabled", True),
            sms_on_change=_parse_checkbox("sms_on_change", True),
            sms_on_health_failure=_parse_checkbox("sms_on_health_failure", False),
            verify_tls=_parse_checkbox("verify_tls", True),
            openai_validate=_parse_checkbox("openai_validate", True),
            monitor_kind=_parse_monitor_kind(),
            include_subpages=_parse_checkbox("include_subpages", False),
            subpages_max_pages=_clamp_subpages_max(request.form.get("subpages_max_pages")),
            expand_linked_files=_parse_checkbox("expand_linked_files", False),
            manifest_keys=(request.form.get("manifest_keys") or "").strip(),
            linked_files_max=_clamp_linked_files_max(request.form.get("linked_files_max")),
        )
        all_m = load_monitors()
        all_m.append(m)
        save_monitors(all_m)
        if _parse_checkbox("initial_check_now", True):
            r, d = run_one_monitor(m.id)
            return _redirect_after_check(m.name, r, d)
        return redirect(url_for("index"))
    return render_template("form.html", monitor=None, title="Add monitor", is_edit=False)


@app.route("/edit/<mid>", methods=["GET", "POST"])
def edit_monitor(mid: str):
    monitors = load_monitors()
    m = next((x for x in monitors if x.id == mid), None)
    if m is None:
        return redirect(url_for("index"))
    if request.method == "POST":
        old_url = m.url
        old_fetch = (m.fetch_url or "").strip()
        old_kind = (m.monitor_kind or "page").strip().lower()
        old_subpages = m.include_subpages
        old_subpages_max = m.subpages_max_pages
        old_expand = m.expand_linked_files
        old_manifest_keys = (m.manifest_keys or "").strip()
        old_linked_max = m.linked_files_max
        m.name = (request.form.get("name") or "").strip() or "Untitled"
        m.url = (request.form.get("url") or "").strip()
        m.fetch_url = (request.form.get("fetch_url") or "").strip()
        m.check_changes = _parse_checkbox("check_changes", True)
        m.check_health = _parse_checkbox("check_health", True)
        m.interval_seconds = _parse_int("interval_seconds", 300)
        m.enabled = _parse_checkbox("enabled", True)
        m.sms_on_change = _parse_checkbox("sms_on_change", True)
        m.sms_on_health_failure = _parse_checkbox("sms_on_health_failure", False)
        m.verify_tls = _parse_checkbox("verify_tls", True)
        m.openai_validate = _parse_checkbox("openai_validate", True)
        m.monitor_kind = _parse_monitor_kind()
        m.include_subpages = _parse_checkbox("include_subpages", False)
        m.subpages_max_pages = _clamp_subpages_max(request.form.get("subpages_max_pages"))
        m.expand_linked_files = _parse_checkbox("expand_linked_files", False)
        m.manifest_keys = (request.form.get("manifest_keys") or "").strip()
        m.linked_files_max = _clamp_linked_files_max(request.form.get("linked_files_max"))
        save_monitors(monitors)
        if (
            old_url != m.url
            or old_fetch != m.fetch_url
            or old_kind != m.monitor_kind
            or old_subpages != m.include_subpages
            or old_subpages_max != m.subpages_max_pages
            or old_expand != m.expand_linked_files
            or old_manifest_keys != (m.manifest_keys or "").strip()
            or old_linked_max != m.linked_files_max
        ):
            st = load_state()
            st.pop(mid, None)
            save_state(st)
        if _parse_checkbox("initial_check_now", False):
            r, d = run_one_monitor(m.id)
            return _redirect_after_check(m.name, r, d)
        return redirect(url_for("index"))
    return render_template("form.html", monitor=m, title="Edit monitor", is_edit=True)


@app.route("/delete/<mid>", methods=["POST"])
def delete_monitor(mid: str):
    all_m = load_monitors()
    victim = next((x for x in all_m if x.id == mid), None)
    monitors = [m for m in all_m if m.id != mid]
    save_monitors(monitors)
    st = load_state()
    st.pop(mid, None)
    save_state(st)
    delete_rss_archive(mid)
    if victim:
        delete_site_archives(victim)
    return redirect(url_for("index"))


@app.route("/check-now/<mid>", methods=["POST"])
def check_now(mid: str):
    monitors = load_monitors()
    m = next((x for x in monitors if x.id == mid), None)
    if m is None:
        return redirect(url_for("index"))
    r, d = run_one_monitor(mid)
    return _redirect_after_check(m.name, r, d)


@app.route("/force-snapshot/<mid>", methods=["POST"])
def force_snapshot(mid: str):
    monitors = load_monitors()
    m = next((x for x in monitors if x.id == mid), None)
    if m is None:
        return redirect(url_for("index", check="missing"))
    edition, err = force_page_snapshot(m)
    if err:
        return redirect(
            url_for(
                "index",
                check="snapshot_err",
                site=m.name,
                reason=err[:400],
            )
        )
    return redirect(
        url_for(
            "index",
            check="snapshot_ok",
            site=m.name,
            edition=edition or "",
        )
    )


@app.route("/test-sms", methods=["POST"])
def test_sms():
    try:
        if send_sms_notification("WebMonitor test: SMS gateway OK."):
            return redirect(url_for("index", msg="sms_ok"))
        return redirect(
            url_for(
                "index",
                err=f"SMS rate limit: maximum {MAX_SMS_PER_HOUR} messages per hour",
            )
        )
    except Exception as e:
        log.warning("Test SMS failed: %s", e)
        return redirect(url_for("index", err=str(e)))


@app.route("/feed/<mid>")
def rss_articles(mid: str):
    monitors = load_monitors()
    m = next((x for x in monitors if x.id == mid), None)
    if m is None or (m.monitor_kind or "page").strip().lower() != "rss":
        abort(404)
    items, updated_at = load_rss_archive(mid)
    return render_template(
        "rss_articles.html",
        monitor=m,
        items=items,
        updated_at=updated_at,
        display_tz=display_timezone_name(),
    )


@app.route("/archive/<mid>/")
def site_archive_index(mid: str):
    monitors = load_monitors()
    m = next((x for x in monitors if x.id == mid), None)
    kind = (m.monitor_kind or "page").strip().lower()
    if m is None or kind == "rss":
        abort(404)
    editions = list_editions(m)
    return render_template(
        "site_archive.html",
        monitor=m,
        editions=editions,
        display_tz=display_timezone_name(),
    )


@app.route("/archive/<mid>/<edition>/")
def site_archive_html(mid: str, edition: str):
    monitors = load_monitors()
    m = next((x for x in monitors if x.id == mid), None)
    if m is None:
        abort(404)
    root = edition_directory(m, edition)
    if not root:
        abort(404)
    return send_from_directory(str(root), "index.html")


@app.route("/archive/<mid>/<edition>/view")
def site_archive_snapshot_view(mid: str, edition: str):
    """Snapshot inside layout (iframe); must be registered before /<path:fname>."""
    monitors = load_monitors()
    m = next((x for x in monitors if x.id == mid), None)
    if m is None:
        abort(404)
    root = edition_directory(m, edition)
    if not root:
        abort(404)
    snapshot_url = url_for("site_archive_html", mid=mid, edition=edition)
    return render_template(
        "snapshot_view.html",
        monitor=m,
        edition=edition,
        snapshot_url=snapshot_url,
    )


def _edition_manifest_source_url(root: Path, rel_path: str) -> str | None:
    """Original URL for a archived file path from manifest.json if present."""
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return None
        for entry in data:
            if isinstance(entry, dict) and entry.get("path") == rel_path:
                u = entry.get("url")
                return str(u) if u else None
    except (OSError, json.JSONDecodeError, TypeError):
        return None
    return None


@app.route("/archive/<mid>/<edition>/browse/<path:fname>")
def site_archive_browse_file(mid: str, edition: str, fname: str):
    """Render JSON/YAML snapshot files in the browser (pretty-printed)."""
    monitors = load_monitors()
    m = next((x for x in monitors if x.id == mid), None)
    if m is None:
        abort(404)
    root = edition_directory(m, edition)
    if not root:
        abort(404)
    file_path = resolve_edition_file(root, fname)
    if not file_path:
        abort(404)
    lower = fname.lower()
    if not lower.endswith((".json", ".yaml", ".yml")):
        abort(404)
    body = file_path.read_bytes()
    content = format_archived_file_for_display(body, fname)
    return render_template(
        "archive_file_view.html",
        title=f"{fname} · {m.name}",
        fname=fname,
        content=content,
        source_url=_edition_manifest_source_url(root, fname.replace("\\", "/")),
        back_url=url_for("site_archive_html", mid=mid, edition=edition),
        raw_url=url_for("site_archive_file", mid=mid, edition=edition, fname=fname),
    )


@app.route("/archive/<mid>/<edition>/<path:fname>")
def site_archive_file(mid: str, edition: str, fname: str):
    monitors = load_monitors()
    m = next((x for x in monitors if x.id == mid), None)
    if m is None:
        abort(404)
    root = edition_directory(m, edition)
    if not root:
        abort(404)
    if fname == "index.html":
        return send_from_directory(str(root), "index.html")
    if not resolve_edition_file(root, fname):
        abort(404)
    mimetype = content_type_for_archive_file(fname)
    if mimetype:
        resp = send_from_directory(str(root), fname, mimetype=mimetype)
        resp.headers["Content-Disposition"] = "inline"
        return resp
    return send_from_directory(str(root), fname)


@app.route("/log")
def view_change_log():
    raw_limit = request.args.get("limit", "500")
    try:
        lim = max(1, min(2000, int(raw_limit)))
    except (TypeError, ValueError):
        lim = 500
    entries = list_changes(limit=lim)
    return render_template(
        "change_log.html",
        entries=entries,
        display_tz=display_timezone_name(),
        sms_limit=MAX_SMS_PER_HOUR,
        limit=lim,
    )


@app.route("/test-openai", methods=["POST"])
def test_openai():
    try:
        note = test_openai_connection()
        return redirect(url_for("index", msg="openai_ok", oinfo=note[:220]))
    except Exception as e:
        log.warning("Test OpenAI failed: %s", e)
        return redirect(url_for("index", oerr=str(e)))


def init_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        return
    interval = int(os.environ.get("MONITOR_TICK_SECONDS", "30"))
    _scheduler = BackgroundScheduler(daemon=True)
    _scheduler.add_job(
        run_due_monitors,
        "interval",
        seconds=max(15, interval),
        id="webmonitor_tick",
        max_instances=1,
        coalesce=True,
    )
    _scheduler.start()


init_scheduler()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)
