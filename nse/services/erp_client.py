"""Read-only client for the Northern Star Engineering ERP API.

Strictly uses POST /api/auth/login (to obtain a JWT) and GET endpoints only.
Never mutates data in the live ERP database.
"""
import json
import os
import time
import urllib.error
import urllib.request

_TOKEN_CACHE = {"token": None, "fetched_at": 0.0}
_TOKEN_TTL_SECONDS = 3600  # refresh every 60 minutes


def _base_url() -> str:
    return (os.getenv("ERP_BASE_URL") or "https://erp.northernstarengineering.com/").rstrip("/") + "/"


def _credentials():
    return (
        os.getenv("ERP_USERNAME") or "jay@northernstar.com",
        os.getenv("ERP_PASSWORD") or "Jay@1234",
    )


def get_token(force_refresh: bool = False) -> str:
    now = time.time()
    if (
        not force_refresh
        and _TOKEN_CACHE["token"]
        and (now - _TOKEN_CACHE["fetched_at"]) < _TOKEN_TTL_SECONDS
    ):
        return _TOKEN_CACHE["token"]

    username, password = _credentials()
    payload = json.dumps({
        "username": username,
        "password": password,
        "device_id": "nse-amc-sync",
    }).encode("utf-8")

    req = urllib.request.Request(
        _base_url() + "api/auth/login",
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = json.loads(resp.read().decode("utf-8"))

    data = body.get("Data") or body.get("data") or {}
    token = data.get("token") or body.get("token")
    if not token:
        raise RuntimeError(body.get("message") or "ERP login did not return a token")

    _TOKEN_CACHE["token"] = token
    _TOKEN_CACHE["fetched_at"] = now
    return token


def erp_get(endpoint: str):
    """Perform a read-only GET request against the ERP API and return parsed list/dict."""
    path = endpoint.lstrip("/")
    for attempt in range(2):
        token = get_token(force_refresh=(attempt == 1))
        req = urllib.request.Request(
            _base_url() + path,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            if isinstance(body, dict):
                return body.get("Data") if "Data" in body else body.get("data", body)
            return body
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0:
                continue
            raise
    return []
