"""URL helpers for the dashboard (favicon resolution)."""

from __future__ import annotations

from urllib.parse import urlparse


def hostname_from_url(url: str | None) -> str:
    if not url or not str(url).strip():
        return ""
    try:
        p = urlparse(str(url).strip())
        return (p.hostname or "").strip()
    except Exception:
        return ""


def favicon_url_for_site(url: str | None) -> str:
    """
    Resolve a favicon URL for display. Uses DuckDuckGo's icon host (by hostname).
    Returns "" if no hostname can be parsed.
    """
    h = hostname_from_url(url)
    if not h:
        return ""
    return f"https://icons.duckduckgo.com/ip3/{h}.ico"
