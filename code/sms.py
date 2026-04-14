#!/usr/bin/env python3
"""
Optional standalone SMS helper (Flask). Not used by the main WebMonitor app.

Configuration: environment variables only (no secrets in source).
  SMS_BASE_URL, SMS_USERNAME, SMS_PASSWORD, SMS_RECIPIENT
  SMS_VERIFY_TLS=0|1 (optional, default 0)
  PORT=5000 (optional)

Security: the HTTP route is unauthenticated — bind to localhost or protect with a firewall /
reverse proxy auth before exposing on a network.
"""

from __future__ import annotations

import os

import requests
from flask import Flask, jsonify

requests.packages.urllib3.disable_warnings(
    category=requests.packages.urllib3.exceptions.InsecureRequestWarning
)


def _require_env(name: str) -> str:
    v = (os.environ.get(name) or "").strip()
    if not v:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return v


def _settings() -> tuple[str, str, str, str, bool]:
    base = _require_env("SMS_BASE_URL")
    user = _require_env("SMS_USERNAME")
    password = _require_env("SMS_PASSWORD")
    recipient = _require_env("SMS_RECIPIENT")
    verify = os.environ.get("SMS_VERIFY_TLS", "0").lower() in ("1", "true", "yes")
    return base, user, password, recipient, verify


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
        raise RuntimeError("Login response did not include a token")
    return token


def send_sms(
    base_url: str, token: str, number: str, message: str, verify_tls: bool
) -> dict:
    modem_id = "3-1"
    url = f"{base_url.rstrip('/')}/api/messages/actions/send"
    headers = {"Authorization": f"Bearer {token}"}
    payload = {"data": {"number": number, "message": message, "modem": modem_id}}
    resp = requests.post(url, json=payload, headers=headers, timeout=15, verify=verify_tls)
    if resp.status_code != 200:
        raise RuntimeError(f"Send SMS failed: HTTP {resp.status_code} {resp.text}")
    return resp.json()


app = Flask(__name__)


@app.route("/message/<path:message>", methods=["GET"])
def send_message_route(message: str):
    try:
        base, user, password, recipient, verify_tls = _settings()
        token = login(base, user, password, verify_tls=verify_tls)
        result = send_sms(base, token, recipient, message, verify_tls=verify_tls)
        success = bool(result.get("success", True))
        status_code = 200 if success else 502
        return jsonify({"success": success, "result": result}), status_code
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    host = os.environ.get("SMS_BIND", "127.0.0.1")
    app.run(host=host, port=port, debug=False)
