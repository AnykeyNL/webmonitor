"""OpenAI: decide if a hash change reflects meaningful content, and summarize for SMS."""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

from .paths import CONFIG_DIR

log = logging.getLogger("webmonitor.openai")

_CONFIG_PATH = CONFIG_DIR / "openai_config.json"
_MAX_CONTEXT_CHARS = 12000
_MAX_SUMMARY_CHARS = 159


def _load_file_config() -> dict[str, Any]:
    if not _CONFIG_PATH.is_file():
        return {}
    try:
        with open(_CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def get_openai_settings() -> dict[str, Any]:
    cfg = _load_file_config()
    key = os.environ.get("OPENAI_API_KEY", cfg.get("api_key") or "")
    return {
        "api_key": key.strip() if isinstance(key, str) else "",
        "model": os.environ.get("OPENAI_MODEL", cfg.get("model") or "gpt-4o-mini"),
        "base_url": os.environ.get("OPENAI_BASE_URL", cfg.get("base_url") or None),
    }


def openai_configured() -> bool:
    return bool(get_openai_settings().get("api_key"))


def _strip_json_fence(s: str) -> str:
    s = s.strip()
    m = re.match(r"^```(?:json)?\s*([\s\S]*?)\s*```$", s)
    return m.group(1).strip() if m else s


def validate_meaningful_change(
    old_text: str,
    new_text: str,
    site_name: str,
) -> tuple[bool, str | None]:
    """
    Returns (meaningful_change, summary_for_sms_or_None).
    On API failure, returns (True, None) so the caller can fall back to a local preview.
    """
    s = get_openai_settings()
    api_key = s.get("api_key")
    if not api_key:
        return True, None

    old_t = (old_text or "")[:_MAX_CONTEXT_CHARS]
    new_t = (new_text or "")[:_MAX_CONTEXT_CHARS]

    system = (
        "You compare two plain-text snapshots of the same webpage (HTML/scripts/styles already removed). "
        "Decide if the difference reflects meaningful editorial or substantive content change "
        "(news, prices, announcements, body copy, product info) versus noise alone "
        "(ads rotation, timestamps, visit counters, random IDs, cookie banners, navigation fluff). "
        f'Respond with a single JSON object only, keys: "meaningful" (boolean), "summary" (string, '
        f'at most {_MAX_SUMMARY_CHARS} characters, English, describes what changed for an SMS alert; '
        'empty string if not meaningful).'
    )
    user = (
        f"Site label: {site_name}\n\n"
        f"--- PREVIOUS TEXT ---\n{old_t}\n\n"
        f"--- CURRENT TEXT ---\n{new_t}"
    )

    try:
        from openai import OpenAI
    except ImportError:
        log.warning("openai package not installed; pip install openai")
        return True, None

    kwargs: dict[str, Any] = {"api_key": api_key}
    base = s.get("base_url")
    if base:
        kwargs["base_url"] = str(base).rstrip("/")

    client = OpenAI(**kwargs)
    model = str(s.get("model") or "gpt-4o-mini")

    try:
        resp = client.chat.completions.create(
            model=model,
            temperature=0,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            timeout=60.0,
        )
    except Exception as e:
        log.warning("OpenAI request failed: %s", e)
        return True, None

    raw = (resp.choices[0].message.content or "").strip()
    if not raw:
        return True, None

    try:
        data = json.loads(_strip_json_fence(raw))
    except json.JSONDecodeError:
        log.warning("OpenAI returned non-JSON: %s", raw[:200])
        return True, None

    meaningful = bool(
        data.get("meaningful", data.get("meaningful_content_change", True))
    )
    summary = data.get("summary")
    if summary is not None and not isinstance(summary, str):
        summary = str(summary)
    if summary:
        summary = summary.replace("\n", " ").strip()[:_MAX_SUMMARY_CHARS]
    else:
        summary = None

    return meaningful, summary


def test_openai_connection() -> str:
    """Minimal chat completion to verify API key, model, and optional base URL."""
    s = get_openai_settings()
    api_key = s.get("api_key")
    if not api_key:
        raise RuntimeError("OpenAI is not configured (config/openai_config.json or OPENAI_API_KEY)")

    try:
        from openai import OpenAI
    except ImportError as e:
        raise RuntimeError("openai package not installed; pip install openai") from e

    kwargs: dict[str, Any] = {"api_key": api_key}
    base = s.get("base_url")
    if base:
        kwargs["base_url"] = str(base).rstrip("/")

    client = OpenAI(**kwargs)
    model = str(s.get("model") or "gpt-4o-mini")

    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": "Reply with exactly: OK"}],
        max_completion_tokens=16,
        temperature=0,
        timeout=30.0,
    )
    text = (resp.choices[0].message.content or "").strip()
    tail = text.replace("\n", " ")[:48]
    return f"model {model} — {tail}" if tail else f"model {model}"
