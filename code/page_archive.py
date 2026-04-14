"""Mini Wayback-style HTML editions: data/sites/<site_slug>/<edition>/index.html + localized assets."""

from __future__ import annotations

import logging
import re
import shutil
import secrets
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from .paths import DATA_DIR
from .storage import MonitorConfig
from .urlutil import hostname_from_url
from .watcher import USER_AGENT

log = logging.getLogger("webmonitor.page_archive")

SITES_ROOT = DATA_DIR / "sites"
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_ASSETS = 100


def site_slug(m: MonitorConfig) -> str:
    h = hostname_from_url((m.fetch_url or m.url or "").strip()) or ""
    if h:
        safe = re.sub(r"[^\w\-.]+", "_", h, flags=re.I).strip("_")[:120]
        if safe:
            return safe
    safe_id = re.sub(r"[^\w\-.]+", "_", m.id)[:120]
    return safe_id or "site"


def _edition_name(now_iso: str) -> str:
    try:
        t = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        else:
            t = t.astimezone(timezone.utc)
    except ValueError:
        t = datetime.now(timezone.utc)
    base = t.strftime("%Y-%m-%d_%H-%M-%S")
    return f"{base}_{secrets.token_hex(3)}"


def _is_http(u: str) -> bool:
    try:
        p = urlparse(u)
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def _ext_from_ct_or_url(ct: str | None, url: str) -> str:
    c = (ct or "").split(";")[0].strip().lower()
    if "svg" in c:
        return ".svg"
    if "png" in c:
        return ".png"
    if "jpeg" in c or "jpg" in c:
        return ".jpg"
    if "gif" in c:
        return ".gif"
    if "webp" in c:
        return ".webp"
    if "icon" in c or "x-icon" in c:
        return ".ico"
    path = urlparse(url).path
    ext = Path(path).suffix.lower()
    if ext and 1 < len(ext) <= 8:
        return ext
    return ".bin"


def _download_stream(
    session: requests.Session,
    abs_url: str,
    dest: Path,
    verify_tls: bool,
) -> tuple[bool, str | None]:
    """Download to dest; return (ok, Content-Type or None)."""
    try:
        r = session.get(abs_url, timeout=25, verify=verify_tls, stream=True)
        if r.status_code != 200:
            return False, None
        ct = r.headers.get("Content-Type")
        total = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    return False, None
                f.write(chunk)
        ok = dest.is_file() and dest.stat().st_size > 0
        return ok, (ct.split(";")[0].strip() if ct else None) if ok else None
    except Exception as e:
        log.debug("Asset fetch failed %s: %s", abs_url, e)
        return False, None


def _urls_from_srcset(srcset: str) -> list[str]:
    out: list[str] = []
    for part in srcset.split(","):
        u = part.strip().split()[0].strip() if part.strip() else ""
        if u:
            out.append(u)
    return out


def save_page_archive_edition(
    m: MonitorConfig,
    html_body: bytes,
    base_url: str,
    verify_tls: bool,
    now_iso: str,
) -> str | None:
    """
    Write index.html and localized image-related assets under data/sites/<slug>/<edition>/.
    Returns edition folder name or None.
    """
    if not html_body or not (base_url or "").strip():
        return None
    text = html_body.decode("utf-8", errors="replace")
    base_url = base_url.strip()

    edition = _edition_name(now_iso)
    site = site_slug(m)
    root = SITES_ROOT / site / edition
    root.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "image/*,*/*;q=0.8"})

    soup = BeautifulSoup(text, "html.parser")
    asset_i = 0

    def localize(abs_u: str) -> str | None:
        nonlocal asset_i
        if asset_i >= MAX_ASSETS:
            return None
        asset_i += 1
        tmp = root / f"_tmp_{asset_i}"
        ok, ct = _download_stream(session, abs_u, tmp, verify_tls)
        if not ok:
            asset_i -= 1
            try:
                if tmp.is_file():
                    tmp.unlink()
            except OSError:
                pass
            return None
        ext = _ext_from_ct_or_url(ct, abs_u)
        name = f"asset_{asset_i:04d}{ext}"
        final = root / name
        try:
            if final.is_file():
                final.unlink()
            shutil.move(str(tmp), str(final))
        except OSError:
            try:
                if tmp.is_file():
                    tmp.unlink()
            except OSError:
                pass
            asset_i -= 1
            return None
        return name

    for tag in soup.find_all("img"):
        href = tag.get("src")
        if not href or str(href).startswith("data:"):
            continue
        abs_u = urljoin(base_url, str(href).strip())
        if not _is_http(abs_u):
            continue
        n = localize(abs_u)
        if n:
            tag["src"] = n

    for tag in soup.find_all("source"):
        srcset = tag.get("srcset")
        if not srcset:
            continue
        urls = _urls_from_srcset(srcset)
        if not urls:
            continue
        abs_u = urljoin(base_url, urls[0])
        if not _is_http(abs_u):
            continue
        n = localize(abs_u)
        if n:
            tag["srcset"] = n

    for tag in soup.find_all("link"):
        rel = str(tag.get("rel") or "").lower()
        if "icon" not in rel and "apple-touch-icon" not in rel:
            continue
        href = tag.get("href")
        if not href or str(href).startswith("data:"):
            continue
        abs_u = urljoin(base_url, str(href).strip())
        if not _is_http(abs_u):
            continue
        n = localize(abs_u)
        if n:
            tag["href"] = n

    (root / "index.html").write_text(str(soup), encoding="utf-8")
    log.info("Saved page archive edition %s/%s", site, edition)
    return edition


def list_editions(m: MonitorConfig) -> list[str]:
    root = SITES_ROOT / site_slug(m)
    if not root.is_dir():
        return []
    names = [p.name for p in root.iterdir() if p.is_dir() and (p / "index.html").is_file()]
    names.sort(reverse=True)
    return names


def edition_directory(m: MonitorConfig, edition: str) -> Path | None:
    if not edition or ".." in edition or "/" in edition or "\\" in edition:
        return None
    root = SITES_ROOT / site_slug(m) / edition
    if root.is_dir() and (root / "index.html").is_file():
        return root
    return None


def force_page_snapshot(m: MonitorConfig) -> tuple[str | None, str | None]:
    """
    Fetch the monitor URL and save a new archive edition (same pipeline as on content change),
    without requiring a detected change. Returns (edition_folder_name, error_message).
    """
    from .storage import utc_now_iso
    from .watcher import fetch_url

    kind = (m.monitor_kind or "page").strip().lower()
    if kind == "rss":
        return None, "RSS feeds use the feed archive, not page snapshots"

    target = (m.fetch_url or "").strip() or (m.url or "").strip()
    if not target:
        return None, "Missing URL"

    result = fetch_url(target, verify_tls=m.verify_tls)
    if not result.body:
        return None, result.error or "Empty response body"
    if not result.ok:
        return None, result.error or f"HTTP {result.status_code}"

    now = utc_now_iso()
    try:
        edition = save_page_archive_edition(m, result.body, target, m.verify_tls, now)
    except Exception as e:
        log.exception("force_page_snapshot save failed")
        return None, str(e)
    if not edition:
        return None, "Could not write snapshot"
    return edition, None


def delete_site_archives(m: MonitorConfig) -> None:
    root = SITES_ROOT / site_slug(m)
    try:
        if root.is_dir():
            import shutil

            shutil.rmtree(root, ignore_errors=True)
    except Exception as e:
        log.warning("Site archive delete failed %s: %s", root, e)
