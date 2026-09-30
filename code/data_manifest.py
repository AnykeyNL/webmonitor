"""Discover and fetch JSON/YAML files from manifests (e.g. Oracle specs/index.json)."""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

from .site_crawl import SUBPAGE_CRAWL_MAX_SECONDS, SUBPAGE_PAGE_TIMEOUT
from .watcher import CheckResult, fetch_url, normalize_body_for_hash, visible_snapshot_hash

log = logging.getLogger("webmonitor.data_manifest")

_DATA_SUFFIXES = (".json", ".yaml", ".yml")


def parse_manifest_keys(s: str) -> list[str]:
    return [p.strip() for p in (s or "").split(",") if p.strip()]


def is_data_file_url(url: str) -> bool:
    try:
        path = (urlparse(url).path or "").lower()
        return path.endswith(_DATA_SUFFIXES)
    except Exception:
        return False


def resolve_data_link(base_url: str, ref: str) -> str | None:
    ref = (ref or "").strip()
    if not ref or ref.startswith(("mailto:", "javascript:", "tel:", "#")):
        return None
    base = (base_url or "").strip()
    if not base:
        return None
    if ref.startswith(("http://", "https://")):
        abs_u = ref
    else:
        parsed = urlparse(base)
        path = parsed.path or ""
        origin = f"{parsed.scheme}://{parsed.netloc}"
        # Oracle OCI index: .../specs/index.json with "./specs/*.yaml" relative to .../api/
        if ref.startswith("./specs/") and "/specs/" in path:
            api_prefix = path.rsplit("/specs/", 1)[0] + "/"
            abs_u = urljoin(f"{origin}{api_prefix}", ref[2:])
        else:
            doc_base = f"{origin}{path}"
            if not doc_base.endswith("/"):
                doc_base = doc_base.rsplit("/", 1)[0] + "/"
            abs_u = urljoin(doc_base, ref)
    if not is_data_file_url(abs_u):
        return None
    try:
        p = urlparse(abs_u)
        if p.scheme not in ("http", "https") or not p.netloc:
            return None
        return abs_u
    except Exception:
        return None


def _same_origin(a: str, b: str) -> bool:
    pa, pb = urlparse(a), urlparse(b)
    return (
        pa.scheme.lower() == pb.scheme.lower()
        and pa.netloc.lower() == pb.netloc.lower()
    )


def collect_links_from_json(node: object, base_url: str) -> list[str]:
    """Recursive walk; collect resolved data file URLs."""
    seen: set[str] = set()
    out: list[str] = []

    def add_ref(ref: str) -> None:
        u = resolve_data_link(base_url, ref)
        if u and u not in seen:
            seen.add(u)
            out.append(u)

    def walk(n: object) -> None:
        if isinstance(n, dict):
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
        elif isinstance(n, str):
            if is_data_file_url(n) or n.startswith(("./", "../", "/")) or n.endswith(_DATA_SUFFIXES):
                add_ref(n)

    walk(node)
    return out


def _match_top_level_keys(data: dict, keys: list[str]) -> dict[str, object]:
    if not keys:
        return {}
    want = {k.lower() for k in keys}
    matched: dict[str, object] = {}
    for k, v in data.items():
        if str(k).lower() in want:
            matched[str(k)] = v
    return matched


def discover_manifest_urls(
    manifest_url: str,
    body: bytes,
    keys: list[str],
    max_files: int,
) -> tuple[list[str], str | None]:
    """
    Return sorted URL list (manifest first) and optional error message.
    """
    manifest_url = manifest_url.strip()
    max_files = max(1, min(500, max_files))
    try:
        root = json.loads(body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as e:
        return [], f"Invalid JSON manifest: {e}"

    if not isinstance(root, dict):
        return [], "Manifest root must be a JSON object"

    if not keys:
        return [], "Manifest keys required when expanding linked files"

    subtrees = _match_top_level_keys(root, keys)
    if not subtrees:
        return [], f"No top-level keys matched: {', '.join(keys)}"

    found: set[str] = {manifest_url}
    for subtree in subtrees.values():
        for link in collect_links_from_json(subtree, manifest_url):
            if _same_origin(link, manifest_url):
                found.add(link)

    ordered = sorted(found)
    if manifest_url in ordered:
        ordered = [manifest_url] + [u for u in ordered if u != manifest_url]
    return ordered[:max_files], None


def normalize_data_for_hash(url: str, body: bytes) -> str:
    path = (urlparse(url).path or "").lower()
    raw = body
    if path.endswith(".json"):
        try:
            obj = json.loads(body.decode("utf-8", errors="replace"))
            return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        except json.JSONDecodeError:
            pass
    text = normalize_body_for_hash(raw).decode("utf-8", errors="replace")
    return re.sub(r"\s+", " ", text).strip()


@dataclass
class DataFileItem:
    url: str
    result: CheckResult
    has_content: bool


def build_data_hash_map(items: list[DataFileItem]) -> dict[str, str]:
    out: dict[str, str] = {}
    for it in items:
        if not it.has_content or not it.result.body:
            continue
        text = normalize_data_for_hash(it.url, it.result.body)
        out[it.url] = visible_snapshot_hash(text)
    return out


def build_combined_data_snapshot_text(
    items: list[DataFileItem],
    *,
    urls_filter: set[str] | None = None,
) -> str:
    parts: list[str] = []
    rows = sorted(
        (it for it in items if it.has_content and it.result.body),
        key=lambda x: x.url,
    )
    if urls_filter is not None:
        rows = [it for it in rows if it.url in urls_filter]
    budget = min(16000, max(200, 800_000 // max(1, len(rows))))
    for it in rows:
        text = normalize_data_for_hash(it.url, it.result.body or b"")
        parts.append(f"=== {it.url} ===\n{text[:budget]}")
    return "\n\n".join(parts)


def build_url_list_for_json_monitor(
    target: str,
    expand_linked_files: bool,
    manifest_keys: str,
    linked_files_max: int,
    seed: CheckResult,
) -> tuple[list[str], str | None]:
    """URLs to fetch for a json monitor check."""
    target = target.strip()
    if not expand_linked_files:
        return [target], None
    if not seed.body:
        return [], seed.error or "Empty manifest body"
    keys = parse_manifest_keys(manifest_keys)
    return discover_manifest_urls(target, seed.body, keys, linked_files_max)


def fetch_data_bundle(
    urls: list[str],
    verify_tls: bool,
    *,
    deadline: float | None = None,
) -> list[DataFileItem]:
    if deadline is None:
        deadline = time.monotonic() + SUBPAGE_CRAWL_MAX_SECONDS
    out: list[DataFileItem] = []
    for url in urls:
        if time.monotonic() >= deadline:
            break
        res = fetch_url(url, timeout=SUBPAGE_PAGE_TIMEOUT, verify_tls=verify_tls)
        ok = bool(res.body) and res.ok
        out.append(DataFileItem(url=url, result=res, has_content=ok))
    return out
