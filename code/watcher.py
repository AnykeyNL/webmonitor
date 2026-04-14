"""Fetch URLs, detect content changes, and assess health."""

from __future__ import annotations

import hashlib
import time
import re
from dataclasses import dataclass

import requests

requests.packages.urllib3.disable_warnings(
    category=requests.packages.urllib3.exceptions.InsecureRequestWarning
)

DEFAULT_TIMEOUT = 25
USER_AGENT = "WebMonitor/1.0 (+https://github.com/local/webmonitor)"
MAX_SNAPSHOT_CHARS = 16000


def normalize_body_for_hash(raw: bytes) -> bytes:
    """Reduce noisy diffs from timestamps, whitespace-only changes."""
    try:
        text = raw.decode("utf-8", errors="replace")
    except Exception:
        return raw
    # Collapse whitespace; strip script/style blocks roughly for fewer volatile diffs
    text = re.sub(r"(?is)<script[^>]*>.*?</script>", "", text)
    text = re.sub(r"(?is)<style[^>]*>.*?</style>", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text.encode("utf-8", errors="replace")


def visible_snapshot_hash(visible_text: str) -> str:
    """Hash of the same truncated visible text used for comparison — not the full HTML."""
    return hashlib.sha256(visible_text.encode("utf-8", errors="replace")).hexdigest()


def normalized_visible_text(body: bytes) -> str:
    """Plain text used for AI comparison and stored snapshots (truncated)."""
    raw = normalize_body_for_hash(body)
    try:
        t = raw.decode("utf-8", errors="replace")
    except Exception:
        t = ""
    if len(t) > MAX_SNAPSHOT_CHARS:
        return t[:MAX_SNAPSHOT_CHARS]
    return t


@dataclass
class CheckResult:
    ok: bool
    status_code: int | None
    response_ms: float | None
    body: bytes | None
    error: str | None
    plain_snapshot: str | None = None
    rss_items: list[tuple[str, str]] | None = None
    rss_item_records: list[dict] | None = None


def fetch_url(url: str, timeout: float = DEFAULT_TIMEOUT, verify_tls: bool = True) -> CheckResult:
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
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
        body = resp.content
        ok = 200 <= resp.status_code < 400
        return CheckResult(
            ok=ok,
            status_code=resp.status_code,
            response_ms=round(elapsed, 1),
            body=body,
            error=None if ok else f"HTTP {resp.status_code}",
        )
    except requests.exceptions.SSLError as e:
        elapsed = (time.perf_counter() - start) * 1000.0
        return CheckResult(
            ok=False,
            status_code=None,
            response_ms=round(elapsed, 1),
            body=None,
            error=f"SSL error: {e}",
        )
    except requests.exceptions.RequestException as e:
        elapsed = (time.perf_counter() - start) * 1000.0
        return CheckResult(
            ok=False,
            status_code=None,
            response_ms=round(elapsed, 1),
            body=None,
            error=str(e),
        )
