"""Luna for Mac: link a Mac by a one-time code and a browser approval
(luna-mac plan 028).

The loopback sign-in (``/auth/login?client=mac`` then ``POST
/api/local-agents/link``) stays as it is. This is the second way, for the
app's Update on a Mac that is not linked yet, shaped like the device
authorization grant of RFC 8628:

1. ``POST /api/local-agents/device-link``: the app sends its device fields
   and a PKCE S256 challenge, and gets a ``link_id`` (body only, never in a
   URL), a short ``user_code`` and the approval page.
2. ``GET /link/mac?code=…``: the browser. Signed out, a sign-in that comes
   back here; signed in, the device and the code, Approve and Deny.
3. ``POST /link/mac``: Approve or Deny, by the signed-in person, for the
   account of their session, after the same checks as ``/link``.
4. ``POST /api/local-agents/device-link/poll``: the app, with ``link_id`` and
   the PKCE verifier, every ``interval`` seconds. Once approved, the answer is
   exactly that of ``/link``: the device token (once) and the configuration,
   minted at that moment by the same ``_link_device``.
5. ``POST /api/local-agents/device-link/cancel``: the app gives up.

The code lives ten minutes, is stored as a sha256 only, and dies at its
first use. The token is minted once, under the row's lock and the unique
``link_jti`` of the token table (``dl:<link id>``).
"""

from __future__ import annotations

import hashlib
import hmac
import html
import logging
import re
import secrets
import time
import uuid
from collections import deque
from datetime import datetime, timedelta
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, select

from cloud import config as cloud_config
from cloud.api import auth_routes
from cloud.api import local_agent_routes as lar
from cloud.api.admin_routes import _client_ip
from cloud.auth.deps import enforce_same_origin
from cloud.auth.session import get_session as get_web_session
from cloud.billing import grants as billing_grants
from cloud.db import session as db_session
from cloud.db.models import LocalAgentDeviceLink
from cloud.gateway import local_agents
from cloud.gateway.tokens import _aware

log = logging.getLogger(__name__)

# ── Shape ─────────────────────────────────────────────────────────────────────

# RFC 8628 section 6.1: 20 consonants, no vowels (no words), no look-alikes.
CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"
CODE_LENGTH = 8
EXPIRES_SECONDS = 600
INTERVAL_SECONDS = 5
# Rows past their expiry are kept this long, then dropped at the next start.
KEEP_SECONDS = 86_400
PAGE_PATH = "/link/mac"
JTI_PREFIX = "dl:"

_LINK_ID_RE = re.compile(r"[A-Za-z0-9_-]{22,64}")
_CHALLENGE_RE = re.compile(r"[A-Za-z0-9_-]{43}")

# In-process limits (each worker its own, like local_limits).
STARTS_PER_MINUTE = 10
WRONG_CODES_PER_MINUTE = 10
_starts: dict[str, deque] = {}
_wrong: dict[str, deque] = {}
_monotonic = time.monotonic


def reset_limits() -> None:
    """Test hook."""
    _starts.clear()
    _wrong.clear()


def _over(buckets: dict[str, deque], key: str, per_minute: int, *, count: bool = True) -> int | None:
    """Seconds to wait when ``key`` used its minute, else None (and counted)."""
    now = _monotonic()
    seen = buckets.setdefault(key, deque())
    while seen and now - seen[0] >= 60.0:
        seen.popleft()
    if len(seen) >= per_minute:
        return max(1, int(60.0 - (now - seen[0])) + 1)
    if count:
        seen.append(now)
    if len(buckets) > 10_000:  # a flood of keys: forget the idle ones
        for k in [k for k, v in buckets.items() if not v]:
            buckets.pop(k, None)
    return None


def _now() -> datetime:
    return lar._now()


def new_user_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def normal_code(raw: str | None) -> str | None:
    """``bcdf-ghjk``, ``BCDFGHJK`` and ``BCDF GHJK`` all read as ``BCDFGHJK``;
    anything else is None."""
    if not isinstance(raw, str) or len(raw) > 32:
        return None
    letters = "".join(ch for ch in raw.upper() if ch not in "- ")
    if len(letters) != CODE_LENGTH or any(ch not in CODE_ALPHABET for ch in letters):
        return None
    return letters


def shown_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}"


def code_hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def page_url(code: str | None = None) -> str:
    base = cloud_config.get_settings().base_url.rstrip("/")
    return f"{base}{PAGE_PATH}" + (f"?code={shown_code(code)}" if code else "")


def safe_next(raw: str | None) -> str | None:
    """The one return address web sign-in keeps (``/auth/login?next=``): the
    approval page, with at most a code of the right shape."""
    if not isinstance(raw, str) or len(raw) > 64:
        return None
    if raw == PAGE_PATH:
        return raw
    prefix = PAGE_PATH + "?code="
    if raw.startswith(prefix) and normal_code(raw[len(prefix):]) is not None:
        return PAGE_PATH + "?code=" + shown_code(normal_code(raw[len(prefix):]))
    return None


# ── Device side ───────────────────────────────────────────────────────────────

router = APIRouter(tags=["local-agents"])


class DeviceFields(BaseModel):
    """The device part of ``LinkRequest``, the same rules."""

    device_id: uuid.UUID
    label: str = Field(lar.DEFAULT_DEVICE_LABEL, max_length=256)
    platform: str | None = Field(None, max_length=128)
    os_version: str | None = Field(None, max_length=128)
    app_version: str | None = Field(None, max_length=128)
    arch: str | None = Field(None, max_length=128)

    _check_label = field_validator("label")(lar.LinkRequest._check_label.__func__)
    _check_device_field = field_validator("platform", "os_version", "app_version", "arch")(
        lar.LinkRequest._check_device_field.__func__
    )


class StartRequest(DeviceFields):
    challenge: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class LinkProof(BaseModel):
    link_id: str = Field(pattern=r"^[A-Za-z0-9_-]{22,64}$")
    verifier: str = Field(pattern=r"^[A-Za-z0-9._~-]{43,128}$")


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


@router.post("/api/local-agents/device-link")
async def start_device_link(body: StartRequest, request: Request, response: Response):
    """A new link: the code to show, the page to open, how often to poll."""
    _no_store(response)
    wait = _over(_starts, _client_ip(request), STARTS_PER_MINUTE)
    if wait is not None:
        raise HTTPException(
            429, detail={"code": "rate_limited", "message": "Too many links asked for. Try again shortly.",
                         "retry_after": wait},
            headers={"Retry-After": str(wait)},
        )
    now = _now()
    async with db_session.get_session() as db:
        policy = await local_agents.get_policy(db)
        if not policy.enabled:
            raise lar._refusal(403, "local_agents_disabled", "Linking a Mac is not available.")
        await db.execute(
            delete(LocalAgentDeviceLink).where(
                LocalAgentDeviceLink.expires_at < now - timedelta(seconds=KEEP_SECONDS)
            )
        )
        device = body.model_dump(exclude={"challenge"}, mode="json")
        for _ in range(5):
            code = new_user_code()
            taken = (await db.execute(
                select(LocalAgentDeviceLink.id).where(LocalAgentDeviceLink.user_code_hash == code_hash(code))
            )).first()
            if taken is None:
                break
        else:  # pragma: no cover — 2.6e10 codes
            raise lar._refusal(503, "busy", "Try again.")
        link = LocalAgentDeviceLink(
            id=secrets.token_urlsafe(24),
            user_code_hash=code_hash(code),
            challenge=body.challenge,
            device=device,
            status="pending",
            created_at=now,
            expires_at=now + timedelta(seconds=EXPIRES_SECONDS),
        )
        db.add(link)
        await db.commit()
        link_id = link.id
    log.info("device link started: %s", link_id[:6])
    return {
        "link_id": link_id,
        "user_code": shown_code(code),
        "verification_uri": page_url(),
        "verification_uri_complete": page_url(code),
        "expires_in": EXPIRES_SECONDS,
        "interval": INTERVAL_SECONDS,
    }


async def _proven(db, proof: LinkProof, *, lock: bool) -> LocalAgentDeviceLink:
    q = select(LocalAgentDeviceLink).where(LocalAgentDeviceLink.id == proof.link_id)
    if lock:
        q = q.with_for_update()
    link = (await db.execute(q)).scalar_one_or_none()
    if link is None:
        raise lar._refusal(404, "link_unknown", "This link is not known. Press Update to start again.")
    if not hmac.compare_digest(auth_routes._pkce_s256(proof.verifier).encode(), link.challenge.encode()):
        raise lar._refusal(400, "verifier_mismatch", "This link does not belong to this Mac.")
    return link


@router.post("/api/local-agents/device-link/poll")
async def poll_device_link(proof: LinkProof, response: Response):
    """Pending, too soon, refused, or (once) the answer of ``/link``."""
    _no_store(response)
    now = _now()
    async with db_session.get_session() as db:
        link = await _proven(db, proof, lock=True)
        if link.status == "used":
            raise lar._refusal(409, "code_already_used", "This link was already used.")
        if link.status == "denied":
            raise lar._refusal(403, "link_denied", "The link was denied in the browser.")
        if link.status == "cancelled":
            raise lar._refusal(410, "link_cancelled", "This link was cancelled.")
        if link.status == "pending" and now >= _aware(link.expires_at):
            raise lar._refusal(410, "link_expired", "The code expired before it was approved.")
        last = _aware(link.last_poll_at)
        if last is not None and (now - last).total_seconds() < INTERVAL_SECONDS - 1:
            wait = INTERVAL_SECONDS
            raise HTTPException(
                429, detail={"code": "slow_down", "message": "Polling too often.", "retry_after": wait},
                headers={"Retry-After": str(wait)},
            )
        link.last_poll_at = now
        if link.status == "pending":
            await db.commit()
            return JSONResponse(
                {"status": "pending", "interval": INTERVAL_SECONDS},
                status_code=202, headers={"Cache-Control": "no-store"},
            )

        # Approved: mint now, after the checks of /link, for the approver.
        policy = await local_agents.get_policy(db)
        if not policy.enabled:
            raise lar._refusal(403, "local_agents_disabled", "Linking a Mac is not available.")
        identity = await lar._linking_identity(db, {"u": str(link.user_id), "a": str(link.account_id)})
        if identity is None:
            raise lar._refusal(403, "account_unavailable", "This account is not available.")
        user, account = identity
        if not policy.email_allowed(user.email):
            raise lar._refusal(403, "not_allowed", "Linking a Mac is not available for this account yet.")
        if not policy.allow_trial_accounts and await billing_grants.is_trial_account(db, account.id):
            raise lar._refusal(
                403, "trial_not_allowed", "Linking a Mac needs an account that has bought credits.",
            )
        device = DeviceFields(**link.device)
        try:
            agent, created, raw = await lar._link_device(
                db, policy=policy, user=user, account=account, body=device,
                jti=JTI_PREFIX + link.id, now=now,
            )
            link.status = "used"
            result = await lar.link_answer(db, agent=agent, created=created, raw=raw, account=account,
                                           user=user, policy=policy, now=now)
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        agent_id, token_id, link_id = agent.id, result["credential"]["token_id"], link.id

    local_agents.drop_agent_caches(agent_id)
    log.info("device link used: %s agent %s created=%s token %s", link_id[:6], agent_id, created, token_id)
    return result


@router.post("/api/local-agents/device-link/cancel")
async def cancel_device_link(proof: LinkProof, response: Response):
    _no_store(response)
    async with db_session.get_session() as db:
        link = await _proven(db, proof, lock=True)
        if link.status in ("pending", "approved"):
            link.status = "cancelled"
            link.decided_at = link.decided_at or _now()
            await db.commit()
        return {"status": link.status}


# ── Browser side ──────────────────────────────────────────────────────────────

_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
}


def _page(title: str, body: str, status_code: int = 200) -> HTMLResponse:
    doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} · Luna</title>
<style>
body{{margin:0;font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#0f1115;color:#e8e9ec}}
main{{max-width:440px;margin:12vh auto;padding:28px;background:#181b21;border-radius:14px}}
h1{{font-size:20px;margin:0 0 12px}} p{{margin:8px 0;color:#b9bcc4}} .code{{font:600 28px/1.2 ui-monospace,Menlo,monospace;letter-spacing:3px;color:#fff;margin:14px 0}}
dl{{display:grid;grid-template-columns:auto 1fr;gap:4px 14px;margin:14px 0;color:#b9bcc4}} dt{{color:#8a8f99}}
.row{{display:flex;gap:10px;margin-top:18px}} button,a.btn{{font:inherit;padding:9px 18px;border-radius:9px;border:0;cursor:pointer;text-decoration:none}}
.go{{background:#7c6cff;color:#fff}} .no{{background:#2a2e37;color:#e8e9ec}} .small{{font-size:12.5px;color:#8a8f99}} a{{color:#a99cff}}
</style></head><body><main>{body}</main></body></html>"""
    return HTMLResponse(doc, status_code=status_code, headers=_PAGE_HEADERS)


def _ended(sentence: str, status_code: int = 200) -> HTMLResponse:
    return _page("Link this Mac", f"<h1>Link this Mac</h1><p>{html.escape(sentence)}</p>", status_code)


async def _signed_in(request: Request):
    """The session's user and account, when both are still good; else None."""
    sess = get_web_session(request)
    if not sess or "user_id" not in sess or "account_id" not in sess:
        return None
    async with db_session.get_session() as db:
        return await lar._linking_identity(db, {"u": str(sess["user_id"]), "a": str(sess["account_id"])})


async def _pending(db, code: str, now: datetime, *, lock: bool = False) -> LocalAgentDeviceLink | None:
    q = select(LocalAgentDeviceLink).where(LocalAgentDeviceLink.user_code_hash == code_hash(code))
    if lock:
        q = q.with_for_update()
    return (await db.execute(q)).scalar_one_or_none()


_GONE = "This code is not valid any more. Press Update in Luna on your Mac to get a new one."


def _state_sentence(link: LocalAgentDeviceLink, now: datetime) -> str | None:
    if link.status == "pending" and now >= _aware(link.expires_at):
        return _GONE
    return {
        "approved": "This Mac is approved. Luna on your Mac goes on by itself; you can close this page.",
        "used": "This Mac is linked. You can close this page.",
        "denied": "This link was denied. Nothing was linked.",
        "cancelled": "Luna on your Mac cancelled this link. Nothing was linked.",
    }.get(link.status)


@router.get(PAGE_PATH, include_in_schema=False)
async def device_link_page(request: Request, code: str | None = None):
    normal = normal_code(code)
    identity = await _signed_in(request)
    if identity is None:
        back = PAGE_PATH + (f"?code={shown_code(normal)}" if normal else "")
        login = "/auth/login?" + urlencode({"next": back})
        return _page("Sign in to link this Mac", f"""<h1>Link Luna on your Mac</h1>
<p>Sign in to luna.com.ai to approve this Mac.</p>
<div class="row"><a class="btn go" href="{html.escape(login)}">Continue with Google</a></div>
<p class="small">By continuing you agree to the <a href="/terms">Terms</a> and the <a href="/privacy">Privacy Policy</a>.</p>""")
    user, account = identity
    if normal is None:
        return _ended("Open the link Luna on your Mac opened, or press Update in Luna again.", 400)
    now = _now()
    async with db_session.get_session() as db:
        link = await _pending(db, normal, now)
    if link is None:
        return _ended(_GONE, 404)
    ended = _state_sentence(link, now)
    if ended:
        return _ended(ended)
    device = link.device or {}
    facts = [("Mac", device.get("label")), ("macOS", device.get("os_version")),
             ("Luna", device.get("app_version")),
             ("Asked at", local_agents.iso_utc(link.created_at))]
    rows = "".join(f"<dt>{html.escape(k)}</dt><dd style='margin:0'>{html.escape(str(v))}</dd>" for k, v in facts if v)
    who = html.escape(user.email or "")
    acct = html.escape(account.name or account.slug or "")
    return _page("Link this Mac", f"""<h1>Link this Mac to your Luna account?</h1>
<p>Only approve if Luna on your own Mac shows this code right now:</p>
<div class="code">{shown_code(normal)}</div>
<dl>{rows}</dl>
<p class="small">Signed in as {who}, account {acct}. The Mac gets its own credential for this account; you can remove it in the dashboard.</p>
<form method="post" action="{PAGE_PATH}" class="row">
<input type="hidden" name="code" value="{shown_code(normal)}">
<button class="go" name="decision" value="approve" type="submit">Approve</button>
<button class="no" name="decision" value="deny" type="submit">Deny</button>
</form>""")


@router.post(PAGE_PATH, include_in_schema=False, dependencies=[Depends(enforce_same_origin)])
async def device_link_decide(request: Request, code: str = Form(""), decision: str = Form("")):
    identity = await _signed_in(request)
    if identity is None:
        return _ended("Sign in to luna.com.ai first, then open the link again.", 401)
    user, account = identity
    if decision not in ("approve", "deny"):
        return _ended("Choose Approve or Deny.", 400)
    normal = normal_code(code)
    key = str(user.id)
    wait = _over(_wrong, key, WRONG_CODES_PER_MINUTE, count=False)
    if wait is not None:
        return HTMLResponse(_ended("Too many codes tried. Wait a minute.").body, status_code=429,
                            headers={**_PAGE_HEADERS, "Retry-After": str(wait)})
    now = _now()
    async with db_session.get_session() as db:
        link = await _pending(db, normal, now, lock=True) if normal else None
        if link is None:
            _over(_wrong, key, WRONG_CODES_PER_MINUTE)
            return _ended(_GONE, 404)
        ended = _state_sentence(link, now)
        if ended:
            return _ended(ended)
        if decision == "deny":
            link.status = "denied"
            link.decided_at = now
            link.user_id, link.account_id = user.id, account.id
            await db.commit()
            log.info("device link denied: %s by user %s", link.id[:6], user.id)
            return _ended("Denied. Nothing was linked; Luna on your Mac says so.")
        policy = await local_agents.get_policy(db)
        if not policy.enabled:
            return _ended("Linking a Mac is not available right now.", 403)
        if not policy.email_allowed(user.email):
            return _ended("Linking a Mac is not available for this account yet.", 403)
        if not policy.allow_trial_accounts and await billing_grants.is_trial_account(db, account.id):
            return _ended("Linking a Mac needs an account that has bought credits.", 403)
        link.status = "approved"
        link.decided_at = now
        link.user_id, link.account_id = user.id, account.id
        await db.commit()
        log.info("device link approved: %s by user %s account %s", link.id[:6], user.id, account.id)
    return _page("Mac approved", """<h1>Approved</h1>
<p>Luna on your Mac goes on by itself now. You can close this page.</p>""")


def quoted_page(code: str) -> str:
    """For tests: the page's path with a code, as the app builds it."""
    return f"{PAGE_PATH}?code={quote(code)}"
