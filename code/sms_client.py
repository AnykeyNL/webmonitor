"""SMS via local gateway API (same contract as sms.py)."""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import requests

from .paths import CONFIG_DIR
from .sms_rate import MAX_SMS_PER_HOUR, can_send_sms, record_sms_sent

log = logging.getLogger("webmonitor.sms")

requests.packages.urllib3.disable_warnings(
    category=requests.packages.urllib3.exceptions.InsecureRequestWarning
)

_CONFIG_PATH = CONFIG_DIR / "sms_config.json"


def _load_config() -> dict[str, Any]:
    if not _CONFIG_PATH.is_file():
        return {}
    try:
        with open(_CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def get_sms_settings() -> dict[str, Any]:
    """Merge file config with environment overrides."""
    cfg = _load_config()
    return {
        "base_url": os.environ.get("SMS_BASE_URL", cfg.get("base_url", "")),
        "username": os.environ.get("SMS_USERNAME", cfg.get("username", "")),
        "password": os.environ.get("SMS_PASSWORD", cfg.get("password", "")),
        "recipient": os.environ.get("SMS_RECIPIENT", cfg.get("recipient", "")),
        "modem_id": os.environ.get("SMS_MODEM_ID", cfg.get("modem_id", "3-1")),
        "verify_tls": cfg.get("verify_tls", False),
    }


def sms_configured() -> bool:
    s = get_sms_settings()
    return bool(s.get("base_url") and s.get("username") and s.get("password") and s.get("recipient"))


def login(base_url: str, username: str, password: str, verify_tls: bool) -> str:
    url = f"{base_url.rstrip('/')}/api/login"
    resp = requests.post(
        url, json={"username": username, "password": password}, timeout=10, verify=verify_tls
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Login failed: HTTP {resp.status_code} {resp.text}")
    data = resp.json()
    token = data.get("token") or data.get("data") or data.get("access_token")
    if isinstance(token, dict) and "token" in token:
        token = token["token"]
    if not isinstance(token, str):
        raise RuntimeError(f"Login response did not include a token: {data}")
    return token


def send_sms(
    base_url: str,
    token: str,
    number: str,
    message: str,
    verify_tls: bool,
    modem_id: str = "3-1",
) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}/api/messages/actions/send"
    headers = {"Authorization": f"Bearer {token}"}
    payload = {"data": {"number": number, "message": message, "modem": modem_id}}
    resp = requests.post(url, json=payload, headers=headers, timeout=15, verify=verify_tls)
    if resp.status_code != 200:
        raise RuntimeError(f"Send SMS failed: HTTP {resp.status_code} {resp.text}")
    return resp.json()


def send_sms_notification(message: str) -> bool:
    """Send SMS using configured gateway. Returns False if skipped (hourly rate limit). Raises on API failure."""
    if not sms_configured():
        raise RuntimeError("SMS is not configured (config/sms_config.json or env vars)")
    if not can_send_sms():
        log.warning(
            "SMS not sent: hourly limit of %s messages reached",
            MAX_SMS_PER_HOUR,
        )
        return False
    s = get_sms_settings()
    base_url = s["base_url"]
    verify_tls = bool(s.get("verify_tls", False))
    token = login(base_url, s["username"], s["password"], verify_tls=verify_tls)
    send_sms(
        base_url,
        token,
        s["recipient"],
        message[:1600],
        verify_tls=verify_tls,
        modem_id=str(s.get("modem_id") or "3-1"),
    )
    record_sms_sent()
    return True
