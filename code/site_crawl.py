"""Discover and fetch HTML pages under a URL prefix (same-origin BFS)."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup

from .watcher import (
    CheckResult,
    fetch_url,
    normalized_visible_text,
    visible_snapshot_hash,
)

log = logging.getLogger("webmonitor.site_crawl")

SUBPAGE_CRAWL_MAX_SECONDS = max(60, int(os.environ.get("SUBPAGE_CRAWL_MAX_SECONDS", "600")))
SUBPAGE_PAGE_TIMEOUT = 25.0
COMBINED_SNAPSHOT_MAX_CHARS = 800_000


def _normalize_fragment(fragment: str) -> str:
    f = (fragment or "").strip()
    if not f:
        return ""
    if not f.startswith("/"):
        f = "/" + f
    if not f.endswith("/"):
        f = f + "/"
    return f


def normalize_crawl_url(url: str) -> str:
    """Normalize scheme, host, path, query; preserve and normalize hash routes when present."""
    u = (url or "").strip()
    if not u:
        return ""
    try:
        p = urlparse(u)
        if p.scheme not in ("http", "https") or not p.netloc:
            return ""
        path = p.path or "/"
        frag = _normalize_fragment(p.fragment) if p.fragment else ""
        return urlunparse((p.scheme.lower(), p.netloc.lower(), path, "", p.query, frag))
    except Exception:
        return ""


def _document_url(url: str) -> str:
    """URL used for HTTP GET (fragment stripped)."""
    n = normalize_crawl_url(url)
    if not n:
        return ""
    p = urlparse(n)
    return urlunparse((p.scheme, p.netloc, p.path or "/", "", p.query, ""))


def _origin(url: str) -> tuple[str, str] | None:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        return None
    return p.scheme.lower(), p.netloc.lower()


def _path_under_prefix_path(cp: str, pp: str) -> bool:
    if cp == pp:
        return True
    pp_need = pp if pp.endswith("/") else pp + "/"
    return cp.startswith(pp_need)


def _fragment_under_prefix(cf: str, pf: str) -> bool:
    if not pf:
        return True
    if not cf:
        return False
    if cf == pf:
        return True
    return cf.startswith(pf)


def url_under_prefix(candidate: str, prefix: str) -> bool:
    """Same origin; path prefix and/or hash-route prefix (for SPAs)."""
    c = normalize_crawl_url(candidate)
    pre = normalize_crawl_url(prefix)
    if not c or not pre:
        return False
    oc, op = _origin(c), _origin(pre)
    if not oc or not op or oc != op:
        return False
    cp = urlparse(c)
    pp = urlparse(pre)
    c_path, p_path = cp.path or "/", pp.path or "/"
    if pp.fragment:
        if p_path != c_path:
            return False
        return _fragment_under_prefix(cp.fragment or "", pp.fragment or "")
    if cp.fragment:
        return False
    return _path_under_prefix_path(c_path, p_path)


def _is_http(u: str) -> bool:
    try:
        p = urlparse(u)
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def _resolve_href(base_url: str, href: str) -> str:
    href = href.strip()
    base = (base_url or "").strip()
    if href.startswith("#/"):
        base_doc = _document_url(base) or base.split("#", 1)[0]
        return normalize_crawl_url(base_doc + href)
    if href.startswith("#"):
        return ""
    return normalize_crawl_url(urljoin(base, href))


def extract_html_links(html: bytes, base_url: str) -> list[str]:
    """Absolute http(s) and hash-router links from anchor hrefs."""
    if not html:
        return []
    text = html.decode("utf-8", errors="replace")
    soup = BeautifulSoup(text, "html.parser")
    out: list[str] = []
    seen: set[str] = set()
    for tag in soup.find_all("a", href=True):
        href = str(tag.get("href") or "").strip()
        if not href or href.startswith(("mailto:", "javascript:", "tel:")):
            continue
        abs_u = _resolve_href(base_url, href)
        if not abs_u:
            continue
        if not _is_http(_document_url(abs_u)):
            continue
        if abs_u not in seen:
            seen.add(abs_u)
            out.append(abs_u)
    return out


def _looks_like_html(body: bytes | None, content_type_hint: str | None = None) -> bool:
    if not body:
        return False
    ct = (content_type_hint or "").lower()
    if ct and ("html" in ct or "xhtml" in ct):
        return True
    head = body[:512].lstrip().lower()
    return head.startswith(b"<!doctype") or head.startswith(b"<html") or b"<html" in head[:2000]


def parse_oci_api_hash(url: str) -> tuple[str, str, str | None] | None:
    """
    Parse Oracle OCI API doc hash routes: #/en/{service}/{version}/[{resource}/]
    Returns (service, version, resource_or_none).
    """
    p = urlparse(normalize_crawl_url(url))
    frag = p.fragment or ""
    if not frag.startswith("/en/"):
        return None
    parts = [x for x in frag.split("/") if x]
    if len(parts) < 3 or parts[0] != "en":
        return None
    service, version = parts[1], parts[2]
    resource = parts[3] if len(parts) > 3 else None
    return service, version, resource


def is_oci_api_docs_url(url: str) -> bool:
    p = urlparse(normalize_crawl_url(url))
    if "/iaas/api" not in (p.path or ""):
        return False
    return parse_oci_api_hash(url) is not None


def _oci_api_specs_index_url(url: str) -> str:
    doc = _document_url(url)
    if not doc:
        return ""
    if not doc.endswith("/"):
        doc += "/"
    return doc + "specs/index.json"


def _is_doc_resource_definition(name: str) -> bool:
    skip_suffixes = ("Details", "Summary", "Collection", "Types", "Error", "Errors")
    if any(name.endswith(s) for s in skip_suffixes):
        return False
    return bool(name) and name[0].isupper() and len(name) >= 3


def _oci_resource_names_from_yaml(yaml_text: str) -> list[str]:
    names = re.findall(
        r"^  ([A-Za-z][A-Za-z0-9]+):\n"
        r"    (?:description:|type:|properties:|\$ref:|allOf:|enum:)",
        yaml_text,
        re.M,
    )
    return sorted({n for n in names if _is_doc_resource_definition(n)})


def _extract_yaml_definition(yaml_text: str, name: str) -> str:
    m = re.search(
        rf"^  {re.escape(name)}:\n((?:    .*\n)*)",
        yaml_text,
        re.M,
    )
    return m.group(0).rstrip() if m else ""


@dataclass
class _OciFetchCache:
    index: dict[str, Any] | None = None
    yaml_by_path: dict[str, str] = field(default_factory=dict)


def _load_oci_index(cache: _OciFetchCache, index_url: str, verify_tls: bool) -> dict[str, Any] | None:
    if cache.index is not None:
        return cache.index
    res = fetch_url(index_url, timeout=SUBPAGE_PAGE_TIMEOUT, verify_tls=verify_tls)
    if not res.body or not res.ok:
        log.warning("OCI specs index fetch failed: %s", res.error or index_url)
        cache.index = {}
        return None
    try:
        data = json.loads(res.body.decode("utf-8", errors="replace"))
        cache.index = data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        cache.index = {}
        return None
    return cache.index


def _load_oci_yaml(
    cache: _OciFetchCache,
    doc_base: str,
    rel_path: str,
    verify_tls: bool,
) -> str:
    key = rel_path
    if key in cache.yaml_by_path:
        return cache.yaml_by_path[key]
    rel = rel_path.lstrip("./")
    url = doc_base.rstrip("/") + "/" + rel
    res = fetch_url(url, timeout=SUBPAGE_PAGE_TIMEOUT, verify_tls=verify_tls)
    text = res.body.decode("utf-8", errors="replace") if res.body and res.ok else ""
    cache.yaml_by_path[key] = text
    return text


def discover_oci_api_hash_urls(
    prefix_url: str,
    max_pages: int,
    verify_tls: bool = True,
) -> list[str]:
    """Enumerate hash URLs for an OCI API reference section from OpenAPI specs."""
    prefix_n = normalize_crawl_url(prefix_url)
    parsed = parse_oci_api_hash(prefix_n)
    if not parsed:
        return [prefix_n] if prefix_n else []
    service, version, _resource = parsed
    doc_base = _document_url(prefix_n)
    p = urlparse(prefix_n)
    prefix_frag = _normalize_fragment(p.fragment or "")

    cache = _OciFetchCache()
    index = _load_oci_index(cache, _oci_api_specs_index_url(prefix_n), verify_tls=verify_tls)
    if not index:
        return [prefix_n]

    svc = index.get(service)
    if not isinstance(svc, dict):
        log.warning("OCI service %r not in specs index", service)
        return [prefix_n]

    specs = svc.get("specs") or []
    resource_names: list[str] = []
    for spec_path in specs:
        if not isinstance(spec_path, str):
            continue
        yaml_text = _load_oci_yaml(cache, doc_base, spec_path, verify_tls=verify_tls)
        if yaml_text:
            resource_names.extend(_oci_resource_names_from_yaml(yaml_text))
    resource_names = sorted(set(resource_names))

    base_frag = f"/en/{service}/{version}/"
    urls: list[str] = []
    seen: set[str] = set()

    def add(u: str) -> None:
        if len(urls) >= max_pages:
            return
        if u not in seen and url_under_prefix(u, prefix_n):
            seen.add(u)
            urls.append(u)

    root = normalize_crawl_url(doc_base + "#" + base_frag)
    add(root)
    for name in resource_names:
        if len(urls) >= max_pages:
            break
        frag = f"{base_frag}{name}/"
        if not _fragment_under_prefix(_normalize_fragment(frag), prefix_frag):
            continue
        add(normalize_crawl_url(doc_base + "#" + frag))

    if prefix_n not in seen:
        urls.insert(0, prefix_n)
    elif urls and urls[0] != prefix_n:
        urls = [prefix_n] + [u for u in urls if u != prefix_n]
    return urls[:max_pages]


def _fetch_oci_api_virtual_page(
    url: str,
    verify_tls: bool,
    cache: _OciFetchCache,
) -> CheckResult:
    start = time.perf_counter()
    parsed = parse_oci_api_hash(url)
    if not parsed:
        return CheckResult(
            ok=False,
            status_code=None,
            response_ms=None,
            body=None,
            error="Not an OCI API hash URL",
        )
    service, version, resource = parsed
    doc_base = _document_url(url)
    index = _load_oci_index(cache, _oci_api_specs_index_url(url), verify_tls)
    elapsed = (time.perf_counter() - start) * 1000.0
    if not index:
        return CheckResult(
            ok=False,
            status_code=None,
            response_ms=round(elapsed, 1),
            body=None,
            error="Could not load OCI specs index",
        )
    svc = index.get(service)
    if not isinstance(svc, dict):
        return CheckResult(
            ok=False,
            status_code=None,
            response_ms=round(elapsed, 1),
            body=None,
            error=f"Unknown OCI API service {service!r}",
        )

    if not resource:
        lines = [
            f"OCI API: {service} ({version})",
            str(svc.get("toc_title") or ""),
            str(svc.get("description") or ""),
            "Endpoints:",
        ]
        endpoints = svc.get("endpoints")
        if isinstance(endpoints, list):
            for ep in endpoints:
                if isinstance(ep, dict):
                    lines.append(json.dumps(ep, sort_keys=True))
                else:
                    lines.append(str(ep))
        body = "\n".join(lines).encode("utf-8")
        elapsed = (time.perf_counter() - start) * 1000.0
        return CheckResult(
            ok=True,
            status_code=200,
            response_ms=round(elapsed, 1),
            body=body,
            error=None,
        )

    chunks: list[str] = []
    for spec_path in svc.get("specs") or []:
        if not isinstance(spec_path, str):
            continue
        yaml_text = _load_oci_yaml(cache, doc_base, spec_path, verify_tls)
        if not yaml_text:
            continue
        block = _extract_yaml_definition(yaml_text, resource)
        if block:
            chunks.append(block)
    if not chunks:
        return CheckResult(
            ok=False,
            status_code=None,
            response_ms=round((time.perf_counter() - start) * 1000.0, 1),
            body=None,
            error=f"No OpenAPI definition for {resource!r}",
        )
    body = f"OCI API resource: {service}/{version}/{resource}\n\n" + "\n\n".join(chunks)
    body = body.encode("utf-8", errors="replace")
    return CheckResult(
        ok=True,
        status_code=200,
        response_ms=round((time.perf_counter() - start) * 1000.0, 1),
        body=body,
        error=None,
    )


def fetch_crawl_page(
    url: str,
    verify_tls: bool,
    *,
    page_timeout: float = SUBPAGE_PAGE_TIMEOUT,
    oci_cache: _OciFetchCache | None = None,
) -> CheckResult:
    """Fetch one crawl target (HTTP document or OCI API virtual hash page)."""
    norm = normalize_crawl_url(url)
    if norm and is_oci_api_docs_url(norm):
        cache = oci_cache or _OciFetchCache()
        return _fetch_oci_api_virtual_page(norm, verify_tls, cache)
    return fetch_url(_document_url(url) or url, timeout=page_timeout, verify_tls=verify_tls)


@dataclass
class FetchedPage:
    url: str
    result: CheckResult
    html: bool


def discover_urls(
    seed: str,
    prefix: str,
    max_pages: int,
    verify_tls: bool,
) -> list[str]:
    """
    BFS from seed; return up to max_pages normalized URLs under prefix (seed first).
    OCI API hash prefixes use OpenAPI spec discovery instead of HTML link crawling.
    """
    seed_n = normalize_crawl_url(seed)
    prefix_n = normalize_crawl_url(prefix) or seed_n
    if not seed_n:
        return []
    max_pages = max(1, min(500, max_pages))

    if is_oci_api_docs_url(prefix_n):
        return discover_oci_api_hash_urls(prefix_n, max_pages, verify_tls=verify_tls)

    origin = _origin(seed_n)
    if not origin:
        return []

    deadline = time.monotonic() + SUBPAGE_CRAWL_MAX_SECONDS
    queue: deque[str] = deque([seed_n])
    seen: set[str] = {seed_n}
    order: list[str] = []

    while queue and len(order) < max_pages:
        if time.monotonic() >= deadline:
            break
        url = queue.popleft()
        order.append(url)
        if len(order) >= max_pages:
            break

        res = fetch_url(
            _document_url(url) or url,
            timeout=SUBPAGE_PAGE_TIMEOUT,
            verify_tls=verify_tls,
        )
        if not res.body or not _looks_like_html(res.body):
            continue
        for link in extract_html_links(res.body, url):
            if link in seen:
                continue
            if _origin(_document_url(link)) != origin:
                continue
            if not url_under_prefix(link, prefix_n):
                continue
            seen.add(link)
            queue.append(link)

    return order[:max_pages]


def fetch_subpages(
    urls: list[str],
    verify_tls: bool,
    *,
    page_timeout: float = SUBPAGE_PAGE_TIMEOUT,
    deadline: float | None = None,
) -> list[FetchedPage]:
    """Fetch URLs in order; stop when deadline (monotonic) is reached."""
    if deadline is None:
        deadline = time.monotonic() + SUBPAGE_CRAWL_MAX_SECONDS
    oci_cache = _OciFetchCache()
    out: list[FetchedPage] = []
    for url in urls:
        if time.monotonic() >= deadline:
            break
        norm = normalize_crawl_url(url)
        res = fetch_crawl_page(
            norm or url,
            verify_tls,
            page_timeout=page_timeout,
            oci_cache=oci_cache,
        )
        is_content = bool(res.body) and res.ok
        if not is_content and is_oci_api_docs_url(norm or url):
            is_content = bool(res.body)
        out.append(
            FetchedPage(
                url=norm or url,
                result=res,
                html=is_content,
            )
        )
    return out


def build_subpage_hash_map(pages: list[FetchedPage]) -> dict[str, str]:
    """URL -> visible text hash for HTML pages with bodies."""
    out: dict[str, str] = {}
    for fp in pages:
        if not fp.html or not fp.result.body:
            continue
        text = normalized_visible_text(fp.result.body)
        out[fp.url] = visible_snapshot_hash(text)
    return out


def _per_page_text_budget(page_count: int) -> int:
    if page_count <= 0:
        return 16000
    return min(16000, max(200, COMBINED_SNAPSHOT_MAX_CHARS // page_count))


def build_combined_snapshot_text(
    pages: list[FetchedPage],
    *,
    urls_filter: set[str] | None = None,
) -> str:
    """Sorted sections === url ===\\n<text> for diff / debug."""
    items: list[tuple[str, str]] = []
    for fp in pages:
        if urls_filter is not None and fp.url not in urls_filter:
            continue
        if not fp.html or not fp.result.body:
            continue
        text = normalized_visible_text(fp.result.body)
        items.append((fp.url, text))
    items.sort(key=lambda x: x[0])
    budget = _per_page_text_budget(len(items) if items else 1)
    parts: list[str] = []
    for url, text in items:
        chunk = text[:budget]
        parts.append(f"=== {url} ===\n{chunk}")
    return "\n\n".join(parts)


def build_subpage_snapshot(
    pages: list[FetchedPage],
) -> tuple[dict[str, str], str]:
    """Returns (hash_map, combined_for_diff)."""
    hash_map = build_subpage_hash_map(pages)
    combined = build_combined_snapshot_text(pages)
    return hash_map, combined


def hash_maps_equal(a: dict[str, str] | None, b: dict[str, str] | None) -> bool:
    return (a or {}) == (b or {})


def changed_urls(
    prev: dict[str, str] | None,
    curr: dict[str, str],
) -> set[str]:
    """URLs added, removed, or with different hash."""
    p = prev or {}
    out: set[str] = set()
    for u in set(p) | set(curr):
        if p.get(u) != curr.get(u):
            out.add(u)
    return out


def crawl_and_fetch_subpages(
    seed: str,
    prefix: str,
    max_pages: int,
    verify_tls: bool,
    seed_result: CheckResult | None = None,
) -> tuple[CheckResult, list[FetchedPage]]:
    """Discover URLs then fetch each. Optional seed_result avoids an extra seed GET."""
    seed_n = normalize_crawl_url(seed) or seed.strip()
    prefix_n = normalize_crawl_url(prefix) or seed_n
    urls = discover_urls(seed_n, prefix_n, max_pages, verify_tls)
    if not urls:
        urls = [seed_n] if seed_n else []
    doc = _document_url(seed_n) or seed_n
    if seed_result is None:
        seed_result = fetch_url(doc, timeout=SUBPAGE_PAGE_TIMEOUT, verify_tls=verify_tls)
    deadline = time.monotonic() + SUBPAGE_CRAWL_MAX_SECONDS
    fetched = fetch_subpages(urls, verify_tls, deadline=deadline)
    if seed_n:
        seed_fp_url = seed_n
        seed_res_for_map = (
            next((fp.result for fp in fetched if fp.url == seed_n), None) or seed_result
        )
        seed_fp = FetchedPage(
            url=seed_fp_url,
            result=seed_res_for_map,
            html=bool(seed_res_for_map.body) and seed_res_for_map.ok,
        )
        replaced = False
        for i, fp in enumerate(fetched):
            if fp.url == seed_n:
                fetched[i] = seed_fp
                replaced = True
                break
        if not replaced:
            fetched.insert(0, seed_fp)
    return seed_result, fetched


def extract_url_sections(combined: str, urls: set[str]) -> str:
    """Pull === url === sections from a combined snapshot string."""
    if not combined or not urls:
        return ""
    parts: list[str] = []
    current_url: str | None = None
    buf: list[str] = []
    for line in combined.splitlines():
        if line.startswith("=== ") and line.endswith(" ==="):
            if current_url and current_url in urls:
                parts.append(f"=== {current_url} ===\n" + "\n".join(buf))
            marker = line[4:-4].strip()
            current_url = marker
            buf = []
        else:
            buf.append(line)
    if current_url and current_url in urls:
        parts.append(f"=== {current_url} ===\n" + "\n".join(buf))
    return "\n\n".join(parts)
