"""Mini Wayback-style HTML editions: data/sites/<site_slug>/<edition>/index.html + localized assets."""

from __future__ import annotations

import hashlib
import html
import json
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
MULTI_PAGE_MAX_ASSETS = 200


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


def _localize_soup_assets(
    soup: BeautifulSoup,
    base_url: str,
    asset_dir: Path,
    session: requests.Session,
    verify_tls: bool,
    asset_counter: list[int],
    max_assets: int,
    asset_href_prefix: str,
) -> None:
    """Mutate soup in place; write assets under asset_dir."""

    def localize(abs_u: str) -> str | None:
        if asset_counter[0] >= max_assets:
            return None
        asset_counter[0] += 1
        i = asset_counter[0]
        tmp = asset_dir / f"_tmp_{i}"
        ok, ct = _download_stream(session, abs_u, tmp, verify_tls)
        if not ok:
            asset_counter[0] -= 1
            try:
                if tmp.is_file():
                    tmp.unlink()
            except OSError:
                pass
            return None
        ext = _ext_from_ct_or_url(ct, abs_u)
        name = f"asset_{i:04d}{ext}"
        final = asset_dir / name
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
            asset_counter[0] -= 1
            return None
        return f"{asset_href_prefix}{name}" if asset_href_prefix else name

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


def _write_localized_html(
    html_body: bytes,
    base_url: str,
    dest_file: Path,
    asset_dir: Path,
    session: requests.Session,
    verify_tls: bool,
    asset_counter: list[int],
    max_assets: int,
    asset_href_prefix: str = "",
) -> None:
    text = html_body.decode("utf-8", errors="replace")
    soup = BeautifulSoup(text, "html.parser")
    _localize_soup_assets(
        soup,
        base_url.strip(),
        asset_dir,
        session,
        verify_tls,
        asset_counter,
        max_assets,
        asset_href_prefix,
    )
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    dest_file.write_text(str(soup), encoding="utf-8")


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

    edition = _edition_name(now_iso)
    site = site_slug(m)
    root = SITES_ROOT / site / edition
    root.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "image/*,*/*;q=0.8"})
    counter = [0]
    _write_localized_html(
        html_body,
        base_url,
        root / "index.html",
        root,
        session,
        verify_tls,
        counter,
        MAX_ASSETS,
        "",
    )
    log.info("Saved page archive edition %s/%s", site, edition)
    return edition


def _page_file_slug(url: str, index: int) -> str:
    h = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    return f"page_{index:04d}_{h}.html"


def _file_ext_from_url(url: str) -> str:
    path = urlparse(url).path.lower()
    for ext in (".json", ".yaml", ".yml"):
        if path.endswith(ext):
            return ext
    return ".bin"


def _data_file_slug(url: str, index: int) -> str:
    h = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    ext = _file_ext_from_url(url)
    return f"file_{index:04d}_{h}{ext}"


def _content_type_for_ext(ext: str) -> str:
    e = ext.lower()
    if e == ".json":
        return "application/json"
    if e in (".yaml", ".yml"):
        return "text/yaml"
    return "application/octet-stream"


def resolve_edition_file(root: Path, fname: str) -> Path | None:
    """Safe path under edition root; None if missing or escapes root."""
    if not fname or ".." in fname.replace("\\", "/"):
        return None
    try:
        base = root.resolve()
        candidate = (root / fname).resolve()
        candidate.relative_to(base)
    except (ValueError, OSError):
        return None
    if candidate.is_file():
        return candidate
    return None


def format_archived_file_for_display(body: bytes, fname: str) -> str:
    """Pretty-print JSON/YAML text for in-browser viewing."""
    text = body.decode("utf-8", errors="replace")
    lower = fname.lower()
    if lower.endswith(".json"):
        try:
            obj = json.loads(text)
            return json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True)
        except json.JSONDecodeError:
            return text
    return text


def content_type_for_archive_file(fname: str) -> str | None:
    """MIME type for snapshot files route, or None for default."""
    lower = fname.lower()
    if lower.endswith(".json"):
        return "application/json"
    if lower.endswith((".yaml", ".yml")):
        return "text/yaml"
    return None


def save_multi_file_edition(
    m: MonitorConfig,
    files: list[tuple[str, bytes]],
    seed_url: str,
    now_iso: str,
) -> str | None:
    """Raw JSON/YAML snapshot edition under files/."""
    if not files:
        return None

    edition = _edition_name(now_iso)
    site = site_slug(m)
    root = SITES_ROOT / site / edition
    files_dir = root / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    manifest: list[dict[str, str]] = []
    for i, (file_url, body) in enumerate(sorted(files, key=lambda x: x[0]), start=1):
        fname = _data_file_slug(file_url, i)
        rel = f"files/{fname}"
        (files_dir / fname).write_bytes(body)
        manifest.append(
            {
                "url": file_url,
                "path": rel,
                "content_type": _content_type_for_ext(_file_ext_from_url(file_url)),
            }
        )

    (root / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    lines = [
        "<!DOCTYPE html>",
        "<html><head><meta charset=\"utf-8\"><title>Data snapshot index</title>",
        '<link rel="stylesheet" href="/static/style.css">',
        "</head><body class=\"data-snapshot-index\">",
        f"<h1>JSON/YAML snapshot ({len(manifest)} files)</h1>",
        f"<p>Seed: <a href=\"{html.escape(seed_url, quote=True)}\" target=\"_blank\" rel=\"noopener\">{html.escape(seed_url)}</a></p>",
        "<ul class=\"data-snapshot-list\">",
    ]
    for entry in manifest:
        u = html.escape(entry["url"])
        rel = entry["path"]
        view = html.escape(f"browse/{rel}", quote=True)
        raw = html.escape(rel, quote=True)
        lines.append(
            f'<li><a href="{view}">{u}</a>'
            f' <span class="data-snapshot-raw">(<a href="{raw}">raw</a>)</span></li>'
        )
    lines.extend(["</ul>", "</body></html>"])
    (root / "index.html").write_text("\n".join(lines), encoding="utf-8")

    log.info("Saved multi-file archive edition %s/%s (%d files)", site, edition, len(manifest))
    return edition


def save_multi_page_edition(
    m: MonitorConfig,
    pages: list[tuple[str, bytes]],
    seed_url: str,
    verify_tls: bool,
    now_iso: str,
) -> str | None:
    """One edition with index.html manifest and pages/*.html; shared asset budget."""
    if not pages:
        return None

    edition = _edition_name(now_iso)
    site = site_slug(m)
    root = SITES_ROOT / site / edition
    pages_dir = root / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "image/*,*/*;q=0.8"})
    counter = [0]
    manifest: list[dict[str, str]] = []

    for i, (page_url, body) in enumerate(sorted(pages, key=lambda x: x[0]), start=1):
        fname = _page_file_slug(page_url, i)
        rel = f"pages/{fname}"
        _write_localized_html(
            body,
            page_url,
            pages_dir / fname,
            root,
            session,
            verify_tls,
            counter,
            MULTI_PAGE_MAX_ASSETS,
            "../",
        )
        manifest.append({"url": page_url, "path": rel})

    manifest_path = root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    lines = [
        "<!DOCTYPE html>",
        "<html><head><meta charset=\"utf-8\"><title>Snapshot index</title></head><body>",
        f"<h1>Multi-page snapshot ({len(manifest)} pages)</h1>",
        f"<p>Seed: <a href=\"{html.escape(seed_url, quote=True)}\">{html.escape(seed_url)}</a></p>",
        "<ul>",
    ]
    for entry in manifest:
        u = html.escape(entry["url"], quote=True)
        p = html.escape(entry["path"], quote=True)
        lines.append(f'<li><a href="{p}">{u}</a></li>')
    lines.extend(["</ul>", "</body></html>"])
    (root / "index.html").write_text("\n".join(lines), encoding="utf-8")

    log.info("Saved multi-page archive edition %s/%s (%d pages)", site, edition, len(manifest))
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
    from .site_crawl import crawl_and_fetch_subpages
    from .storage import utc_now_iso
    from .watcher import fetch_url

    kind = (m.monitor_kind or "page").strip().lower()
    if kind == "rss":
        return None, "RSS feeds use the feed archive, not page snapshots"

    target = (m.fetch_url or "").strip() or (m.url or "").strip()
    if not target:
        return None, "Missing URL"

    now = utc_now_iso()

    if kind == "json":
        from .data_manifest import build_url_list_for_json_monitor, fetch_data_bundle

        seed = fetch_url(target, verify_tls=m.verify_tls)
        if not seed.ok and not seed.body:
            return None, seed.error or "Seed fetch failed"
        urls, err = build_url_list_for_json_monitor(
            target,
            m.expand_linked_files,
            m.manifest_keys,
            m.linked_files_max,
            seed,
        )
        if err:
            return None, err
        if not urls:
            return None, "No files to snapshot"
        items = fetch_data_bundle(urls, m.verify_tls)
        bodies = [(it.url, it.result.body) for it in items if it.has_content and it.result.body]
        if not bodies:
            return None, "No file bodies captured"
        try:
            edition = save_multi_file_edition(m, bodies, target, now)
        except Exception as e:
            log.exception("force_page_snapshot json save failed")
            return None, str(e)
        if not edition:
            return None, "Could not write snapshot"
        return edition, None

    if m.include_subpages and kind == "page":
        seed = fetch_url(target, verify_tls=m.verify_tls)
        if not seed.ok and not seed.body:
            return None, seed.error or "Seed fetch failed"
        _, fetched = crawl_and_fetch_subpages(
            target,
            target,
            m.subpages_max_pages,
            m.verify_tls,
            seed_result=seed,
        )
        page_bodies: list[tuple[str, bytes]] = []
        for fp in fetched:
            if fp.html and fp.result.body:
                page_bodies.append((fp.url, fp.result.body))
        if not page_bodies:
            return None, "No HTML pages captured under prefix"
        try:
            edition = save_multi_page_edition(m, page_bodies, target, m.verify_tls, now)
        except Exception as e:
            log.exception("force_page_snapshot multi save failed")
            return None, str(e)
        if not edition:
            return None, "Could not write snapshot"
        return edition, None

    result = fetch_url(target, verify_tls=m.verify_tls)
    if not result.body:
        return None, result.error or "Empty response body"
    if not result.ok:
        return None, result.error or f"HTTP {result.status_code}"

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
