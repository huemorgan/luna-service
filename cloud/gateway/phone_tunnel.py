"""Phone tunnel (plan 085): what luna-service knows about the tunnel service.

The tunnel service (``tunnel/``) holds the outbound connections of Luna for
Mac. This module holds its address and the two shared secrets, asks it which
Macs are connected, and builds the ``viewer`` a forwarded request carries.

Unset configuration switches the feature off whatever the policy says: with no
address or no secret nothing is forwarded and nothing is accepted.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import uuid
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)

STATUS_TTL_SECONDS = 5.0
CLIENT_HEADER = "x-luna-client"
CLIENT_COOKIE = "luna_client"
CLIENT_KINDS = ("ios", "web")
ACCESS_EVENTS_FROM_MAC = ("approved", "denied", "revoked")


@dataclass(frozen=True)
class TunnelConfig:
    url: str  # where luna-service reaches the tunnel service, no trailing slash
    service_secret: str  # luna-service → tunnel
    callback_secret: str  # tunnel → luna-service
    public_url: str  # what a Mac connects to, e.g. wss://tunnel.luna.com.ai/connect

    @property
    def configured(self) -> bool:
        return bool(self.url and self.service_secret and self.callback_secret)

    @property
    def ws_url(self) -> str:
        return self.url.replace("https://", "wss://").replace("http://", "ws://")


def config() -> TunnelConfig:
    url = os.environ.get("CLOUD_TUNNEL_URL", "").rstrip("/")
    public = os.environ.get("CLOUD_TUNNEL_PUBLIC_URL", "").rstrip("/")
    if not public and url:
        public = url.replace("https://", "wss://").replace("http://", "ws://") + "/connect"
    return TunnelConfig(
        url=url,
        service_secret=os.environ.get("CLOUD_TUNNEL_SERVICE_SECRET", ""),
        callback_secret=os.environ.get("CLOUD_TUNNEL_CALLBACK_SECRET", ""),
        public_url=public,
    )


def callback_authorized(authorization: str | None) -> bool:
    """True when the caller is the tunnel service."""
    secret = config().callback_secret
    if not secret or not authorization:
        return False
    scheme, _, value = authorization.partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(value.strip(), secret)


def service_headers() -> dict[str, str]:
    return {"authorization": f"Bearer {config().service_secret}"}


def encode_viewer(*, user_id, email: str, client_id, client_label: str, client_kind: str,
                  session_minutes: int) -> str:
    """Who is asking, as luna-service authenticated them. The Mac decides on
    ``client_id``; the rest is what it shows the person at the Mac."""
    payload = {
        "user_id": str(user_id), "email": email, "client_id": str(client_id),
        "client_label": client_label, "client_kind": client_kind,
        "session_minutes": session_minutes,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


# ── Client credentials ───────────────────────────────────────────────────────

def new_client_secret() -> str:
    return secrets.token_urlsafe(32)


def hash_client_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def client_credential(client_id, secret: str) -> str:
    return f"{client_id}.{secret}"


def split_client_credential(value: str | None) -> tuple[uuid.UUID, str] | None:
    if not value or len(value) > 200:
        return None
    raw_id, sep, secret = value.partition(".")
    if not sep or not secret:
        return None
    try:
        return uuid.UUID(raw_id), secret
    except ValueError:
        return None


# ── Which Macs are connected ─────────────────────────────────────────────────

_status_cache: dict[str, tuple[float, dict]] = {}
_http: httpx.AsyncClient | None = None


def http_client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(
            timeout=httpx.Timeout(120, connect=5),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=20),
        )
    return _http


def reset_caches() -> None:
    _status_cache.clear()


async def device_status(agent_ids: list[str]) -> dict[str, dict]:
    """``{agent_id: {"online": bool, "lunas": [...]}}``. A tunnel that cannot
    be asked answers offline for everyone; nothing here raises."""
    cfg = config()
    offline = {"online": False, "lunas": []}
    if not cfg.configured or not agent_ids:
        return {a: dict(offline) for a in agent_ids}
    now = time.monotonic()
    out: dict[str, dict] = {}
    missing: list[str] = []
    for agent_id in agent_ids:
        hit = _status_cache.get(agent_id)
        if hit is not None and now - hit[0] < STATUS_TTL_SECONDS:
            out[agent_id] = hit[1]
        else:
            missing.append(agent_id)
    if missing:
        try:
            r = await http_client().post(
                f"{cfg.url}/devices", json={"agent_ids": missing},
                headers=service_headers(), timeout=5,
            )
            r.raise_for_status()
            devices = r.json().get("devices", {})
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("phone tunnel: status unavailable (%s)", type(exc).__name__)
            devices = {}
        for agent_id in missing:
            entry = devices.get(agent_id)
            status = (
                {"online": bool(entry.get("online")), "lunas": entry.get("lunas") or []}
                if isinstance(entry, dict) else dict(offline)
            )
            _status_cache[agent_id] = (now, status)
            out[agent_id] = status
    return out


async def disconnect_device(agent_id) -> None:
    """Cut a Mac's tunnel now (unlink, revoke). Best effort: the tunnel also
    re-asks about every Mac once a minute."""
    cfg = config()
    if not cfg.configured:
        return
    _status_cache.pop(str(agent_id), None)
    try:
        await http_client().post(
            f"{cfg.url}/devices/{agent_id}/disconnect", headers=service_headers(), timeout=5,
        )
    except httpx.HTTPError as exc:
        log.warning("phone tunnel: disconnect not delivered (%s)", type(exc).__name__)
