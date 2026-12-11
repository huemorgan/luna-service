"""What the tunnel asks luna-service: who a device token belongs to, and what it
reports back (the Mac's list of Lunas, approvals). The tunnel has no database."""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)


@dataclass
class Grant:
    agent_id: str
    account_id: str
    max_streams: int | None = None


@dataclass
class Refusal:
    code: str  # token_revoked, token_expired, remote_disabled, …
    retry: bool = False  # True: luna-service could not be asked; keep what we have


class Authorizer:
    async def authorize(self, token: str) -> Grant | Refusal:  # pragma: no cover - interface
        raise NotImplementedError

    async def hello(self, agent_id: str, lunas: list[dict]) -> None:  # pragma: no cover
        raise NotImplementedError

    async def event(self, agent_id: str, payload: dict) -> None:  # pragma: no cover
        raise NotImplementedError


class HttpAuthorizer(Authorizer):
    def __init__(self, base_url: str, secret: str, client: httpx.AsyncClient | None = None):
        self._base = base_url.rstrip("/")
        self._secret = secret
        self._client = client or httpx.AsyncClient(timeout=10)

    async def _post(self, path: str, body: dict) -> httpx.Response:
        return await self._client.post(
            f"{self._base}/api/internal/tunnel/{path}", json=body,
            headers={"authorization": f"Bearer {self._secret}"},
        )

    async def authorize(self, token: str) -> Grant | Refusal:
        if not self._secret:
            return Refusal("tunnel_not_configured")
        try:
            r = await self._post("authorize", {"token": token})
        except httpx.HTTPError as exc:
            log.warning("authorize: luna-service unreachable (%s)", type(exc).__name__)
            return Refusal("authorize_unavailable", retry=True)
        if r.status_code == 200:
            data = r.json()
            limits = data.get("limits") or {}
            return Grant(str(data["agent_id"]), str(data["account_id"]), limits.get("max_streams"))
        if r.status_code >= 500:
            return Refusal("authorize_unavailable", retry=True)
        try:
            code = r.json()["detail"]["code"]
        except Exception:  # noqa: BLE001
            code = "refused"
        return Refusal(str(code))

    async def hello(self, agent_id: str, lunas: list[dict]) -> None:
        try:
            r = await self._post("hello", {"agent_id": agent_id, "lunas": lunas})
            if r.status_code != 200:
                log.warning("hello: luna-service answered %s", r.status_code)
        except httpx.HTTPError as exc:
            log.warning("hello: luna-service unreachable (%s)", type(exc).__name__)

    async def event(self, agent_id: str, payload: dict) -> None:
        try:
            r = await self._post("event", {"agent_id": agent_id, **payload})
            if r.status_code != 200:
                log.warning("event: luna-service answered %s", r.status_code)
        except httpx.HTTPError as exc:
            log.warning("event: luna-service unreachable (%s)", type(exc).__name__)
