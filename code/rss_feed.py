"""Fetch and parse RSS/Atom feeds into a stable text snapshot for hashing."""

from __future__ import annotations

import html
import re
import time

import feedparser
import requests

from .watcher import DEFAULT_TIMEOUT, USER_AGENT, CheckResult

requests.packages.urllib3.disable_warnings(
    category=requests.packages.urllib3.exceptions.InsecureRequestWarning
)

MAX_ITEMS = 100
_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(s: str) -> str:
    if not s:
        return ""
    t = _TAG_RE.sub(" ", html.unescape(s))
    return re.sub(r"\s+", " ", t).strip()


def _eget(entry: object, key: str):
    if isinstance(entry, dict):
        return entry.get(key)
    return getattr(entry, key, None)


def entry_fingerprint(entry: object) -> str:
    """Stable id for an item: prefer id/guid/link, else title-based fallback."""
    for k in ("id", "guid", "link"):
        v = _eget(entry, k)
        if v:
            s = str(v).strip()
            if s:
                return s
    t = _strip_html(str(_eget(entry, "title") or ""))
    if t:
        return f"title:{t}"
    return ""


def extract_rss_item_records(parsed: object) -> list[dict]:
    """Structured rows for archive JSON (max MAX_ITEMS, deduped by fingerprint)."""
    entries = list(getattr(parsed, "entries", None) or [])[:MAX_ITEMS]
    out: list[dict] = []
    seen: set[str] = set()
    for e in entries:
        fp = entry_fingerprint(e)
        if not fp or fp in seen:
            continue
        seen.add(fp)
        link = str(_eget(e, "link") or _eget(e, "id") or "").strip()
        pub = str(
            _eget(e, "published")
            or _eget(e, "updated")
            or _eget(e, "pubDate")
            or ""
        ).strip()[:200]
        summ = _strip_html(str(_eget(e, "summary") or _eget(e, "description") or ""))[:500]
        out.append(
            {
                "id": fp,
                "title": _strip_html(str(_eget(e, "title") or "")) or "(no title)",
                "link": link,
                "published": pub,
                "summary": summ,
            }
        )
    return out


def extract_rss_items(parsed: object) -> list[tuple[str, str]]:
    """(fingerprint, title) in feed order, deduped by fingerprint."""
    entries = list(getattr(parsed, "entries", None) or [])[:MAX_ITEMS]
    out: list[tuple[str, str]] = []
    seen_fp: set[str] = set()
    for e in entries:
        fp = entry_fingerprint(e)
        if not fp or fp in seen_fp:
            continue
        seen_fp.add(fp)
        title = _strip_html(str(_eget(e, "title") or "")) or "(no title)"
        out.append((fp, title))
    return out


def format_feed_snapshot(parsed: object) -> str:
    """Human-readable lines for hashing, OpenAI, and SMS context."""
    entries = list(getattr(parsed, "entries", None) or [])[:MAX_ITEMS]
    if not entries:
        return "(empty feed)"

    blocks: list[str] = []
    for i, e in enumerate(entries):
        title = _strip_html(str(e.get("title") or ""))
        link = str(e.get("link") or e.get("id") or "").strip()
        pub = str(
            e.get("published")
            or e.get("updated")
            or e.get("pubDate")
            or ""
        ).strip()
        summ = _strip_html(str(e.get("summary") or e.get("description") or ""))[:400]
        line = f"{i + 1}. {title}"
        if link:
            line += f"\n   {link}"
        if pub:
            line += f"\n   {pub}"
        if summ:
            line += f"\n   {summ}"
        blocks.append(line)
    return "\n\n".join(blocks)


def fetch_rss_feed(url: str, timeout: float = DEFAULT_TIMEOUT, verify_tls: bool = True) -> CheckResult:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
    }
    start = time.perf_counter()
    try:
        resp = requests.get(
            url,
            headers=headers,
            timeout=timeout,
            allow_redirects=True,
            verify=verify_tls,
        )
        elapsed = (time.perf_counter() - start) * 1000.0
        raw = resp.content
        status = resp.status_code
        if not (200 <= status < 400):
            return CheckResult(
                ok=False,
                status_code=status,
                response_ms=round(elapsed, 1),
                body=raw,
                error=f"HTTP {status}",
                plain_snapshot=None,
                rss_items=None,
                rss_item_records=None,
            )

        parsed = feedparser.parse(raw)
        bozo = bool(getattr(parsed, "bozo", False))
        entries = list(parsed.entries or [])

        if not entries and bozo:
            exc = getattr(parsed, "bozo_exception", None)
            err = f"Feed parse error: {exc}" if exc else "Invalid or empty feed"
            return CheckResult(
                ok=False,
                status_code=status,
                response_ms=round(elapsed, 1),
                body=raw,
                error=err,
                plain_snapshot=None,
                rss_items=None,
                rss_item_records=None,
            )

        snap = format_feed_snapshot(parsed)
        rss_items = extract_rss_items(parsed)
        rss_item_records = extract_rss_item_records(parsed)
        ok = True
        err: str | None = None
        if not entries:
            err = None
        return CheckResult(
            ok=ok,
            status_code=status,
            response_ms=round(elapsed, 1),
            body=raw,
            error=err,
            plain_snapshot=snap,
            rss_items=rss_items,
            rss_item_records=rss_item_records,
        )
    except requests.exceptions.SSLError as e:
        elapsed = (time.perf_counter() - start) * 1000.0
        return CheckResult(
            ok=False,
            status_code=None,
            response_ms=round(elapsed, 1),
            body=None,
            error=f"SSL error: {e}",
            plain_snapshot=None,
            rss_items=None,
            rss_item_records=None,
        )
    except requests.exceptions.RequestException as e:
        elapsed = (time.perf_counter() - start) * 1000.0
        return CheckResult(
            ok=False,
            status_code=None,
            response_ms=round(elapsed, 1),
            body=None,
            error=str(e),
            plain_snapshot=None,
            rss_items=None,
            rss_item_records=None,
        )
