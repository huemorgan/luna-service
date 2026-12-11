"""Phone tunnel (plan 085): reach a Luna on a Mac from a phone or a browser.

Four groups of routes:

- ``/api/internal/tunnel/*``: what the tunnel service asks (who a device token
  belongs to) and reports (the Mac's Lunas, approvals made on the Mac).
- ``/api/agent/local/remote``: what a linked Mac asks with its device token:
  whether it may connect to the tunnel, and where.
- ``/api/local-lunas`` and ``/api/remote-clients``: the signed-in person's
  list of Lunas on their Macs, and of the phones and browsers that asked.
- ``/l/<slug>/…``: the Luna itself, forwarded through the tunnel.

Everything is refused while ``remote_enabled`` is off or the tunnel is not
configured, and ``/l/…`` then answers 404, as if it did not exist.
"""

from __future__ import annotations

import hmac
import html
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, WebSocket
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from cloud import config as cloud_config
from cloud.api import local_agent_routes as lar
from cloud.api import proxy as hosted_proxy
from cloud.api.agent_routes import _make_slug
from cloud.auth.deps import (
    _origin_of,
    check_membership_cached,
    enforce_same_origin,
    load_user_cached,
    require_active_account,
)
from cloud.auth.session import get_session as get_web_session
from cloud.db import session as db_session
from cloud.db.models import Account, Agent, LocalLuna, RemoteAccessLog, RemoteClient, User
from cloud.gateway import local_agents
from cloud.gateway import phone_tunnel as pt

log = logging.getLogger(__name__)

internal_router = APIRouter(prefix="/api/internal/tunnel", tags=["phone-tunnel"], include_in_schema=False)
device_router = APIRouter(prefix="/api/agent/local", tags=["phone-tunnel"])
session_router = APIRouter(tags=["phone-tunnel"], dependencies=[Depends(enforce_same_origin)])
proxy_router = APIRouter(tags=["phone-tunnel"])

MAX_LUNAS_PER_MAC = 50
MAX_CLIENTS_PER_USER = 50
CLIENT_COOKIE_MAX_AGE = 60 * 60 * 24 * 365
TOUCH_EVERY = timedelta(minutes=5)
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _refusal(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code, detail={"code": code, "message": message})


def _not_found() -> HTTPException:
    return HTTPException(404, "Not Found")


# ── The tunnel service asks and reports ──────────────────────────────────────

def _require_tunnel(authorization: str | None) -> None:
    if not pt.callback_authorized(authorization):
        raise HTTPException(401, "Unauthorized")


class AuthorizeRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)


@internal_router.post("/authorize")
async def tunnel_authorize(body: AuthorizeRequest, authorization: str | None = Header(None)):
    """May this device token hold a tunnel connection? The same checks, in the
    same order, as every other call a Mac makes with its token, then the remote
    access switch and its allow list."""
    _require_tunnel(authorization)
    async with db_session.get_session() as db:
        auth = await lar._device_auth(db, f"Bearer {body.token}", None)
        if not auth.policy.remote_enabled:
            raise _refusal(403, "remote_disabled", "Remote access is not available right now.")
        user = await lar._linked_user(db, auth.agent)
        if not auth.policy.remote_email_allowed(user.email if user else None):
            raise _refusal(403, "remote_not_allowed", "Remote access is not available for this account.")
        return {
            "agent_id": str(auth.agent.id),
            "account_id": str(auth.agent.account_id),
            "limits": {"max_streams": auth.policy.remote_max_streams},
        }


class HelloLuna(BaseModel):
    key: str
    name: str = ""
    remote: bool = False

    @field_validator("key")
    @classmethod
    def _check_key(cls, v: str) -> str:
        if not _KEY_RE.match(v):
            raise ValueError("bad key")
        return v


class HelloRequest(BaseModel):
    agent_id: uuid.UUID
    lunas: list[HelloLuna] = Field(default_factory=list, max_length=MAX_LUNAS_PER_MAC)


async def _linked_local_agent(db, agent_id: uuid.UUID, *, lock: bool = False) -> Agent | None:
    query = select(Agent).where(
        Agent.id == agent_id,
        Agent.runtime_kind == local_agents.LOCAL_RUNTIME_KIND,
        Agent.deleted_at.is_(None),
        Agent.status == local_agents.STATUS_LINKED,
    )
    if lock:
        query = query.with_for_update()
    return (await db.execute(query)).scalar_one_or_none()


async def _free_luna_slug(db, name: str, account_slug: str) -> str:
    base = _make_slug(name, account_slug)
    slug, suffix = base, 1
    while (await db.execute(select(LocalLuna.id).where(LocalLuna.slug == slug))).first() is not None:
        suffix += 1
        slug = f"{base}-{suffix}"
    return slug


@internal_router.post("/hello")
async def tunnel_hello(body: HelloRequest, authorization: str | None = Header(None)):
    """The Lunas a Mac has right now. New ones get a row and a slug, known
    ones are updated, and the ones the Mac no longer lists are tombstoned (and
    come back, with the same slug, if the Mac lists them again)."""
    _require_tunnel(authorization)
    now = _now()
    async with db_session.get_session() as db:
        agent = await _linked_local_agent(db, body.agent_id, lock=True)
        if agent is None:
            raise _refusal(404, "unknown_agent", "No such Mac.")
        account = (await db.execute(select(Account).where(Account.id == agent.account_id))).scalar_one()
        rows = {
            row.luna_key: row for row in (await db.execute(
                select(LocalLuna).where(LocalLuna.agent_id == agent.id)
            )).scalars().all()
        }
        seen: set[str] = set()
        for luna in body.lunas:
            if luna.key in seen:
                continue
            seen.add(luna.key)
            name = (luna.name or "").strip()[:80] or "Luna"
            row = rows.get(luna.key)
            if row is None:
                db.add(LocalLuna(
                    agent_id=agent.id, luna_key=luna.key, name=name,
                    slug=await _free_luna_slug(db, name, account.slug),
                    remote_enabled=luna.remote, last_seen_at=now,
                ))
                await db.flush()
            else:
                row.name = name
                row.remote_enabled = luna.remote
                row.last_seen_at = now
                row.deleted_at = None
        for key, row in rows.items():
            if key not in seen and row.deleted_at is None:
                row.deleted_at = now
        await db.commit()
    pt.reset_caches()
    return {"ok": True, "lunas": len(seen)}


class EventRequest(BaseModel):
    agent_id: uuid.UUID
    luna: str = Field(max_length=64)
    client_id: uuid.UUID
    event: str = Field(max_length=20)


@internal_router.post("/event")
async def tunnel_event(body: EventRequest, authorization: str | None = Header(None)):
    """An approval, a denial or a revoke made at the Mac, for the access log.
    Something that does not fit (unknown Mac, another account's client) is
    dropped without an error: the log never holds what cannot be true."""
    _require_tunnel(authorization)
    if body.event not in pt.ACCESS_EVENTS_FROM_MAC:
        return {"ok": False}
    async with db_session.get_session() as db:
        agent = await _linked_local_agent(db, body.agent_id)
        if agent is None:
            return {"ok": False}
        client = (await db.execute(
            select(RemoteClient).where(RemoteClient.id == body.client_id,
                                       RemoteClient.account_id == agent.account_id)
        )).scalar_one_or_none()
        if client is None:
            return {"ok": False}
        luna = (await db.execute(
            select(LocalLuna).where(LocalLuna.agent_id == agent.id, LocalLuna.luna_key == body.luna)
        )).scalar_one_or_none()
        db.add(RemoteAccessLog(
            account_id=agent.account_id, agent_id=agent.id,
            local_luna_id=luna.id if luna else None, client_id=client.id,
            user_id=client.user_id, event=body.event,
        ))
        await db.commit()
    return {"ok": True}


# ── A Mac asks whether and where to connect ──────────────────────────────────

@device_router.get("/remote")
async def device_remote(
    response: Response,
    authorization: str | None = Header(None),
    x_luna_gateway_token: str | None = Header(None),
):
    response.headers["Cache-Control"] = "no-store"
    cfg = pt.config()
    async with db_session.get_session() as db:
        auth = await lar._device_auth(db, authorization, x_luna_gateway_token)
        user = await lar._linked_user(db, auth.agent)
        available = (
            cfg.configured and auth.policy.remote_enabled
            and auth.policy.remote_email_allowed(user.email if user else None)
        )
        lunas = []
        if available:
            lunas = [
                {"key": row.luna_key, "slug": row.slug, "name": row.name,
                 "url": f"{cloud_config.get_settings().base_url}/l/{row.slug}/"}
                for row in (await db.execute(
                    select(LocalLuna).where(LocalLuna.agent_id == auth.agent.id,
                                            LocalLuna.deleted_at.is_(None))
                    .order_by(LocalLuna.created_at, LocalLuna.id)
                )).scalars().all()
            ]
        return {
            "available": available,
            "tunnel_url": cfg.public_url if available else None,
            "protocol": 1,
            "session_minutes": auth.policy.remote_session_minutes,
            "lunas": lunas,
        }


# ── The signed-in person: Lunas on their Macs, phones and browsers ───────────

async def _remote_available(db, user: User) -> local_agents.LocalAgentPolicy | None:
    """The policy when this person may use remote access at all, else None."""
    if not pt.config().configured:
        return None
    policy = await local_agents.get_policy(db)
    if not policy.enabled or not policy.remote_enabled or not policy.remote_email_allowed(user.email):
        return None
    return policy


def _client_object(client: RemoteClient) -> dict:
    return {
        "id": str(client.id), "kind": client.kind, "label": client.label,
        "created_at": local_agents.iso_utc(client.created_at),
        "last_used_at": local_agents.iso_utc(client.last_used_at),
        "revoked": client.revoked_at is not None,
    }


@session_router.get("/api/local-lunas")
async def list_local_lunas(auth: tuple[User, Account] = Depends(require_active_account)):
    """Every Luna on every Mac of the account, with whether its Mac is
    connected right now."""
    user, account = auth
    async with db_session.get_session() as db:
        if await _remote_available(db, user) is None:
            return {"enabled": False, "lunas": []}
        rows = (await db.execute(
            select(LocalLuna, Agent).join(Agent, Agent.id == LocalLuna.agent_id).where(
                Agent.account_id == account.id,
                Agent.runtime_kind == local_agents.LOCAL_RUNTIME_KIND,
                Agent.deleted_at.is_(None),
                Agent.status == local_agents.STATUS_LINKED,
                LocalLuna.deleted_at.is_(None),
            ).order_by(Agent.created_at, LocalLuna.created_at, LocalLuna.id)
        )).all()
    status = await pt.device_status(sorted({str(agent.id) for _, agent in rows}))
    lunas = []
    for luna, agent in rows:
        device = status.get(str(agent.id), {"online": False, "lunas": []})
        live = {item.get("key"): item for item in device["lunas"] if isinstance(item, dict)}
        online = bool(device["online"]) and luna.luna_key in live
        lunas.append({
            "id": str(luna.id), "slug": luna.slug, "name": luna.name,
            "device": {"id": str(agent.id), "label": lar._local_meta(agent).get("label") or agent.name},
            "online": online,
            "remote_enabled": bool(live[luna.luna_key].get("remote")) if online else luna.remote_enabled,
            "last_seen_at": local_agents.iso_utc(luna.last_seen_at),
            "url": f"/l/{luna.slug}/",
        })
    return {"enabled": True, "lunas": lunas}


class ClientRequest(BaseModel):
    kind: str = "ios"
    label: str = Field("", max_length=80)

    @field_validator("kind")
    @classmethod
    def _check_kind(cls, v: str) -> str:
        if v not in pt.CLIENT_KINDS:
            raise ValueError("kind must be ios or web")
        return v


async def _create_client(db, user: User, account_id: uuid.UUID, kind: str, label: str) -> tuple[RemoteClient, str]:
    count = len((await db.execute(
        select(RemoteClient.id).where(RemoteClient.user_id == user.id,
                                      RemoteClient.account_id == account_id,
                                      RemoteClient.revoked_at.is_(None))
    )).all())
    if count >= MAX_CLIENTS_PER_USER:
        raise _refusal(409, "too_many_clients", "Too many phones and browsers. Remove one first.")
    secret = pt.new_client_secret()
    clean = "".join(ch for ch in label if ch.isprintable()).strip()[:80]
    client = RemoteClient(
        account_id=account_id, user_id=user.id, kind=kind,
        label=clean or ("iPhone" if kind == "ios" else "Browser"),
        secret_hash=pt.hash_client_secret(secret),
    )
    db.add(client)
    await db.flush()
    db.add(RemoteAccessLog(account_id=account_id, client_id=client.id, user_id=user.id, event="requested"))
    return client, secret


@session_router.post("/api/remote-clients")
async def create_remote_client(body: ClientRequest, response: Response,
                               auth: tuple[User, Account] = Depends(require_active_account)):
    """An id for this phone, which the person approves at the Mac. The secret
    is shown once; the app keeps it in the Keychain and sends
    ``X-Luna-Client: <id>.<secret>``."""
    user, account = auth
    response.headers["Cache-Control"] = "no-store"
    async with db_session.get_session() as db:
        if await _remote_available(db, user) is None:
            raise _not_found()
        client, secret = await _create_client(db, user, account.id, body.kind, body.label)
        await db.commit()
        return {**_client_object(client), "credential": pt.client_credential(client.id, secret)}


@session_router.get("/api/remote-clients")
async def list_remote_clients(auth: tuple[User, Account] = Depends(require_active_account)):
    _, account = auth
    async with db_session.get_session() as db:
        rows = (await db.execute(
            select(RemoteClient).where(RemoteClient.account_id == account.id,
                                       RemoteClient.revoked_at.is_(None))
            .order_by(RemoteClient.created_at, RemoteClient.id)
        )).scalars().all()
        return {"clients": [_client_object(row) for row in rows]}


@session_router.post("/api/remote-clients/{client_id}/revoke")
async def revoke_remote_client(client_id: str, auth: tuple[User, Account] = Depends(require_active_account)):
    """Cut a phone or a browser off. Any active member may: it is the same
    right as disconnecting a Mac."""
    user, account = auth
    try:
        wanted = uuid.UUID(client_id)
    except ValueError:
        raise _not_found() from None
    async with db_session.get_session() as db:
        client = (await db.execute(
            select(RemoteClient).where(RemoteClient.id == wanted, RemoteClient.account_id == account.id)
        )).scalar_one_or_none()
        if client is None:
            raise _not_found()
        if client.revoked_at is None:
            client.revoked_at = _now()
            db.add(RemoteAccessLog(account_id=account.id, client_id=client.id, user_id=user.id, event="revoked"))
            await db.commit()
        return _client_object(client)


# ── /l/<slug>/… ──────────────────────────────────────────────────────────────

_PAGES = {
    "device_offline": ("This Mac is offline", "Open Luna on the Mac, and check that the Mac is awake and online.", True),
    "luna_down": ("Luna is starting", "This Luna is not running on the Mac yet.", True),
    "not_approved": ("Approve this device on your Mac", "Luna on the Mac is asking whether to let this device in. Choose Allow there.", True),
    "remote_off": ("Remote access is off", "Turn on remote access for this Luna in the Luna app on the Mac.", False),
    "unknown_luna": ("This Luna is not on the Mac any more", "It may have been removed or renamed.", False),
    "too_many_streams": ("Too busy", "Too many requests are open for this Mac. Try again in a moment.", True),
}
_DEFAULT_PAGE = ("Could not reach the Mac", "Something went wrong on the way to the Mac. Try again.", True)

_STATUS_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#0f0f14;color:#eee}
main{max-width:22rem;padding:2rem;text-align:center}
h1{font-size:1.25rem;margin:0 0 .75rem}p{color:#aaa;line-height:1.5;margin:0}
small{display:block;margin-top:1.5rem;color:#666}
</style></head><body><main>
<h1>__TITLE__</h1><p>__BODY__</p>__WAIT__
</main>__SCRIPT__</body></html>"""


def _status_page(code: str) -> Response:
    title, body, retry = _PAGES.get(code, _DEFAULT_PAGE)
    page = (_STATUS_PAGE.replace("__TITLE__", html.escape(title)).replace("__BODY__", html.escape(body))
            .replace("__WAIT__", "<small>This page continues by itself.</small>" if retry else "")
            .replace("__SCRIPT__", "<script>setTimeout(function(){location.reload()},3000)</script>" if retry else ""))
    return Response(page, status_code=200, media_type="text/html; charset=utf-8",
                    headers={"cache-control": "no-cache, no-store, must-revalidate",
                             "x-luna-remote-state": code})


# What the caller gets for a tunnel error on a non-page request. 502 and 504
# are avoided: Cloudflare replaces them with its own page.
_API_STATUS = {"device_offline": 503, "luna_down": 503, "not_approved": 403, "remote_off": 403,
               "unknown_luna": 404, "too_many_streams": 429, "body_too_large": 413}


def _api_error(code: str) -> JSONResponse:
    title, body, _ = _PAGES.get(code, _DEFAULT_PAGE)
    return JSONResponse({"detail": {"code": code, "message": f"{title}. {body}"}},
                        status_code=_API_STATUS.get(code, 503),
                        headers={"cache-control": "no-store", "x-luna-remote-state": code})


class _Target:
    """Everything a request for ``/l/<slug>/…`` resolved to."""

    def __init__(self, user: User, agent: Agent, luna: LocalLuna, policy):
        self.user, self.agent, self.luna, self.policy = user, agent, luna, policy


async def _resolve(conn, slug: str) -> _Target:
    """Session, the Luna, membership, policy. ``conn`` is a Request or a
    WebSocket. Whoever the policy leaves out gets the same 404 as for a slug
    that does not exist."""
    sess = get_web_session(conn)
    if not sess or "user_id" not in sess:
        raise HTTPException(401, "Not authenticated")
    user = await load_user_cached(sess["user_id"])
    if not user:
        raise HTTPException(401, "User not found")
    if not pt.config().configured:
        raise _not_found()
    async with db_session.get_session() as db:
        policy = await local_agents.get_policy(db)
        if not policy.enabled or not policy.remote_enabled or not policy.remote_email_allowed(user.email):
            raise _not_found()
        row = (await db.execute(
            select(LocalLuna, Agent).join(Agent, Agent.id == LocalLuna.agent_id).where(
                LocalLuna.slug == slug, LocalLuna.deleted_at.is_(None),
                Agent.runtime_kind == local_agents.LOCAL_RUNTIME_KIND,
                Agent.deleted_at.is_(None), Agent.status == local_agents.STATUS_LINKED,
            )
        )).first()
        if row is None:
            raise _not_found()
        luna, agent = row
        account = (await db.execute(select(Account).where(Account.id == agent.account_id))).scalar_one_or_none()
        if account is None or account.status != "active":
            raise _not_found()
    if not await check_membership_cached(sess["user_id"], str(agent.account_id)):
        raise _not_found()
    return _Target(user, agent, luna, policy)


async def _client_for(conn, target: _Target) -> RemoteClient | None:
    """The phone or browser this request comes from, when it presents a
    credential that is its own, of this person, of this account, not revoked."""
    presented = pt.split_client_credential(
        conn.headers.get(pt.CLIENT_HEADER) or conn.cookies.get(pt.CLIENT_COOKIE)
    )
    if presented is None:
        return None
    client_id, secret = presented
    async with db_session.get_session() as db:
        client = (await db.execute(select(RemoteClient).where(RemoteClient.id == client_id))).scalar_one_or_none()
        if (
            client is None or client.revoked_at is not None
            or client.user_id != target.user.id or client.account_id != target.agent.account_id
            or not hmac.compare_digest(client.secret_hash, pt.hash_client_secret(secret))
        ):
            return None
        now = _now()
        last = _aware(client.last_used_at)
        if last is None or now - last > TOUCH_EVERY:
            client.last_used_at = now
            await db.commit()
        return client


def _browser_label(user_agent: str) -> str:
    ua = user_agent or ""
    device = next((name for mark, name in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                                           ("Macintosh", "Mac"), ("Windows", "Windows"), ("Linux", "Linux"))
                   if mark in ua), "")
    browser = next((name for mark, name in (("Edg/", "Edge"), ("CriOS", "Chrome"), ("Chrome/", "Chrome"),
                                            ("FxiOS", "Firefox"), ("Firefox/", "Firefox"), ("Safari/", "Safari"))
                    if mark in ua), "Browser")
    return f"{browser} on {device}" if device else browser


def _viewer(target: _Target, client: RemoteClient) -> str:
    return pt.encode_viewer(
        user_id=target.user.id, email=target.user.email, client_id=client.id,
        client_label=client.label, client_kind=client.kind,
        session_minutes=target.policy.remote_session_minutes,
    )


_DROP_REQUEST = {"host", "cookie", "authorization", "x-luna-session", pt.CLIENT_HEADER,
                 "x-luna-viewer", "x-luna-user", "x-luna-proxy-secret", "accept-encoding", "content-length"}
_OWN_COOKIES = ("luna_session=", f"{pt.CLIENT_COOKIE}=")


def _response_headers(resp: httpx.Response) -> list[tuple[str, str]]:
    """The Luna's headers, without the hop's own and without a cookie that
    would overwrite luna.com.ai's session or this device's credential."""
    out: list[tuple[str, str]] = []
    for name, value in resp.headers.multi_items():
        lower = name.lower()
        if lower in ("transfer-encoding", "content-length", "content-encoding", "connection"):
            continue
        if lower == "set-cookie" and value.lstrip().lower().startswith(_OWN_COOKIES):
            continue
        out.append((lower, value))
    return out


def _with_headers(response: Response, headers: list[tuple[str, str]], **extra: str) -> Response:
    merged = [(k, v) for k, v in headers if k not in extra] + list(extra.items())
    response.raw_headers = [(k.encode("latin-1"), v.encode("latin-1", errors="replace")) for k, v in merged]
    return response


async def _forward(request: Request, target: _Target, client: RemoteClient, path: str) -> Response:
    cfg = pt.config()
    slug = target.luna.slug
    url = f"{cfg.url}/t/{target.agent.id}/{target.luna.luna_key}/{path}"
    if request.url.query:
        url += f"?{request.url.query}"
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _DROP_REQUEST}
    headers.update(pt.service_headers())
    headers["x-luna-viewer"] = _viewer(target, client)
    host = request.headers.get("x-forwarded-host") or request.url.hostname
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
    if host:
        headers["x-luna-public-base"] = f"{scheme}://{host}/l/{slug}"

    wants_page = hosted_proxy._is_page_navigation(request)
    http = pt.http_client()
    body = await request.body()
    req = http.build_request(request.method, url, headers=headers, content=body or None)
    if "text/event-stream" in request.headers.get("accept", ""):
        req.extensions["timeout"] = httpx.Timeout(
            120, connect=10, read=hosted_proxy._stream_idle_read_seconds()).as_dict()
    try:
        resp = await http.send(req, stream=True)
    except httpx.HTTPError as exc:
        log.warning("phone tunnel: tunnel unreachable (%s)", type(exc).__name__)
        return _status_page("tunnel_unreachable") if wants_page else _api_error("tunnel_unreachable")

    error = resp.headers.get("x-luna-tunnel-error")
    if error:
        await resp.aclose()
        return _status_page(error) if wants_page else _api_error(error)

    out_headers = _response_headers(resp)
    content_type = resp.headers.get("content-type", "")
    if "text/html" in content_type:
        raw = await resp.aread()
        await resp.aclose()
        page = hosted_proxy._rewrite_html_paths(raw.decode("utf-8", errors="replace"), f"/l/{slug}")
        return _with_headers(
            Response(page, status_code=resp.status_code), out_headers,
            **{"content-type": "text/html; charset=utf-8",
               "cache-control": "no-cache, no-store, must-revalidate"})

    extra = {}
    if "text/event-stream" in content_type:
        extra = {"cache-control": "no-cache", "x-accel-buffering": "no"}

    async def stream():
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        except (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError) as exc:
            log.warning("phone tunnel: stream ended (%s)", type(exc).__name__)
        finally:
            await resp.aclose()

    return _with_headers(StreamingResponse(stream(), status_code=resp.status_code), out_headers, **extra)


def _set_client_cookie(response: Response, client: RemoteClient, secret: str) -> None:
    response.set_cookie(
        pt.CLIENT_COOKIE, pt.client_credential(client.id, secret), max_age=CLIENT_COOKIE_MAX_AGE,
        httponly=True, samesite="lax", secure=cloud_config.get_settings().env not in ("dev", "test"),
        path="/l/",
    )


@proxy_router.api_route("/l/{slug}", methods=["GET"], include_in_schema=False)
async def local_luna_root(slug: str):
    return RedirectResponse(f"/l/{slug}/", status_code=307)


@proxy_router.api_route("/l/{slug}/", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
@proxy_router.api_route("/l/{slug}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                        include_in_schema=False)
async def local_luna(request: Request, slug: str, path: str = ""):
    await enforce_same_origin(request)
    target = await _resolve(request, slug)
    wants_page = hosted_proxy._is_page_navigation(request)

    client = await _client_for(request, target)
    new_secret: str | None = None
    if client is None:
        if not wants_page or request.headers.get(pt.CLIENT_HEADER):
            # An app, or a script of a page: it must bring its credential.
            raise _refusal(401, "client_required", "This device is not known yet. Open the page again.")
        async with db_session.get_session() as db:
            client, new_secret = await _create_client(
                db, target.user, target.agent.account_id, "web",
                _browser_label(request.headers.get("user-agent", "")))
            await db.commit()

    response = await _forward(request, target, client, path)
    if new_secret is not None:
        _set_client_cookie(response, client, new_secret)
    return response


@proxy_router.websocket("/l/{slug}/{path:path}")
async def local_luna_ws(websocket: WebSocket, slug: str, path: str):
    try:
        target = await _resolve(websocket, slug)
    except HTTPException as exc:
        await websocket.close(code=4401 if exc.status_code == 401 else 4404)
        return
    origin = websocket.headers.get("origin")
    if origin and _origin_of(origin) != _origin_of(cloud_config.get_settings().base_url):
        # A page of another site must not ride this browser's cookies.
        await websocket.close(code=4403)
        return
    client = await _client_for(websocket, target)
    if client is None:
        await websocket.close(code=4401)
        return

    cfg = pt.config()
    url = f"{cfg.ws_url}/t/{target.agent.id}/{target.luna.luna_key}/{path}"
    if websocket.url.query:
        url += f"?{websocket.url.query}"
    headers = [("authorization", f"Bearer {cfg.service_secret}"), ("x-luna-viewer", _viewer(target, client))]
    subprotocols = list(websocket.scope.get("subprotocols") or []) or None

    import websockets  # local import, as in the hosted proxy

    try:
        upstream = await websockets.connect(url, additional_headers=headers, subprotocols=subprotocols,
                                            open_timeout=130, max_size=None)
    except Exception as exc:  # noqa: BLE001 - offline, refused, not approved
        log.info("phone tunnel: websocket not opened (%s)", type(exc).__name__)
        await websocket.close(code=4503)
        return
    try:
        await websocket.accept(subprotocol=upstream.subprotocol)
        await hosted_proxy._ws_pump(websocket, upstream)
    finally:
        try:
            await upstream.close()
        except Exception:  # noqa: BLE001
            pass
