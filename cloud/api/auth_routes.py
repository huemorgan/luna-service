"""Auth routes — Google OAuth flow + stub flow + logout."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
from datetime import datetime, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel
from sqlalchemy import select

from cloud.auth.deps import require_user
from cloud.auth.identity import GoogleIdentityProvider, StubIdentityProvider, UserInfo
from cloud.auth.session import MAX_AGE, clear_session, make_session_token, set_session
from cloud.config import Settings, get_settings
from cloud.db.models import Account, Membership, User
from cloud.db.session import get_session as get_db_session

log = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])

# OAuth state is signed rather than kept in memory, so it survives the callback
# landing on a different uvicorn worker and is actually verified.
STATE_MAX_AGE = 600
# The iPhone app's one-time hand-off code (PKCE-bound) is short-lived.
HANDOFF_MAX_AGE = 120


def _signer(salt: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt=salt)


def _pkce_s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


# ── Luna for Mac sign-in (local agents) ──────────────────────────────────────
# The Mac app opens /auth/login?client=mac in the default browser and listens
# on a loopback port for the answer. The answer is a one-time hand-off code
# bound to the app's PKCE challenge; the app trades it at
# POST /api/local-agents/link for a per-device gateway token. A Mac never
# receives a session token, and its code is signed with its own salt, so it
# cannot be traded at /auth/mobile/token (and an iPhone code cannot link).
MAC_HANDOFF_SALT = "mac-handoff"
# The only place a Mac sign-in ever redirects to. The port comes from the
# signed state, never from a URL the caller supplies.
MAC_CALLBACK_TEMPLATE = "http://127.0.0.1:{port}/luna/callback"
_MAC_CHALLENGE_RE = re.compile(r"[A-Za-z0-9_-]{43}")
_MAC_STATE_RE = re.compile(r"[A-Za-z0-9_-]{22,64}")
_MAC_PORT_RE = re.compile(r"[0-9]{4,5}")


def _mac_port(raw: object) -> int | None:
    """A loopback port the app may listen on (1024-65535), else None."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        port = raw
    elif isinstance(raw, str) and _MAC_PORT_RE.fullmatch(raw):
        port = int(raw)
    else:
        return None
    return port if 1024 <= port <= 65535 else None


def _mac_redirect(port: int, **query: str) -> RedirectResponse:
    """302 to the app's loopback listener. Never carries a session cookie."""
    return RedirectResponse(
        f"{MAC_CALLBACK_TEMPLATE.format(port=port)}?{urlencode(query)}",
        status_code=302,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


async def _mac_policy():
    """The local-agent policy (30 s cache). Imported here so the web and
    iPhone paths load exactly what they loaded before."""
    from cloud.gateway import local_agents

    async with get_db_session() as db:
        return await local_agents.get_policy(db)


def load_mac_handoff(code: str) -> dict | None:
    """Check a Mac hand-off code: signature, age and shape. Returns its
    payload ``{"u": user id, "a": account id, "c": PKCE challenge, "j": code
    id}`` or None. The caller still has to check the verifier against ``c``
    and that ``j`` was never used."""
    try:
        data = _signer(MAC_HANDOFF_SALT).loads(code, max_age=HANDOFF_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(data, dict):
        return None
    if not all(isinstance(data.get(k), str) and data[k] for k in ("u", "a", "c", "j")):
        return None
    return data

# 044: current Terms of Service version (its effective date). Every login
# path shows "By continuing you agree to the Terms" before the OAuth
# redirect, so a login under this version is recorded as acceptance. Bump
# when the published terms materially change.
TOS_VERSION = "2026-07-16"


def _safe_next(raw) -> str | None:
    """The approval page of a Mac code link (luna-mac plan 028), else None."""
    from cloud.api.device_link_routes import safe_next

    return safe_next(raw)


def _get_identity_provider(settings: Settings):
    if settings.identity_provider == "google":
        return GoogleIdentityProvider(settings.google_client_id, settings.google_client_secret)
    return StubIdentityProvider()


_ALLOWED_DOMAINS = {"monday.com"}
_ALLOWED_EMAILS = {
    "vaselin@gmail.com",
    "dotanbahat@gmail.com",
    "dotanbahat@googlemail.com",
    "omryman@gmail.com",
    "erez@qumracapital.com",
}


def _enforce_email_allowlist(email: str) -> None:
    # The stub provider only exists for local dev/tests; its fixed users aren't real sign-ups.
    if get_settings().identity_provider == "stub":
        return
    domain = email.split("@", 1)[-1].lower()
    if domain in _ALLOWED_DOMAINS or email.lower() in _ALLOWED_EMAILS:
        return
    raise HTTPException(status.HTTP_403_FORBIDDEN, "Sign-ups are currently restricted.")


# Account slugs map to `luna.com.ai/<slug>`. These words are owned by the
# marketing site / app (plan 021) and must never become an account slug, or a
# user's Luna would be shadowed by a static page.
RESERVED_SLUGS = frozenset({
    "", "user", "api", "auth", "admin", "dashboard", "healthz", "proxy", "a",
    "assets", "favicon", "icons", "static", "robots", "sitemap",
    "products", "product", "pricing", "security", "about", "oss", "open-source",
    "hosting", "marketplace", "marketplaces", "login", "signup", "sign-up",
    "docs", "blog", "legal", "terms", "privacy", "support", "contact", "status",
    "mock",
})


def _make_slug(email: str) -> str:
    local = email.split("@")[0]
    slug = re.sub(r"[^a-z0-9]", "-", local.lower()).strip("-")
    if not slug or slug in RESERVED_SLUGS:
        return f"{slug or 'user'}-1"
    return slug


@router.get("/auth/mode")
async def auth_mode():
    settings = get_settings()
    return {"mode": settings.identity_provider}


@router.get("/auth/login")
async def login(request: Request):
    settings = get_settings()
    provider = _get_identity_provider(settings)
    client = request.query_params.get("client", "web")
    challenge = request.query_params.get("challenge", "")
    if client == "mac":
        return await _mac_login(request, settings, provider, challenge)
    if client == "ios" and not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "iOS sign-in needs a PKCE S256 challenge.")
    st = {
        "n": secrets.token_urlsafe(16),
        "client": "ios" if client == "ios" else "web",
        "challenge": challenge if client == "ios" else "",
    }
    # luna-mac plan 028: web sign-in may come back to the Mac approval page,
    # and to nothing else.
    nxt = _safe_next(request.query_params.get("next")) if client != "ios" else None
    if nxt:
        st["next"] = nxt
    state = _signer("oauth-state").dumps(st)
    url = await provider.get_authorization_url(settings.google_redirect_uri, state)
    return RedirectResponse(url, status_code=302)


async def _mac_login(request: Request, settings: Settings, provider, challenge: str):
    """Start of a Mac sign-in: validate what the app sent, then go to the IdP
    with a signed state that carries the challenge, the loopback port and the
    app's own state nonce."""
    port = _mac_port(request.query_params.get("port", ""))
    app_state = request.query_params.get("state", "")
    if not _MAC_CHALLENGE_RE.fullmatch(challenge):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Mac sign-in needs a PKCE S256 challenge.")
    if port is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Mac sign-in needs a loopback port.")
    if not _MAC_STATE_RE.fullmatch(app_state):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Mac sign-in needs a state value.")
    if not (await _mac_policy()).enabled:
        return _mac_redirect(port, error="unavailable", state=app_state)
    state = _signer("oauth-state").dumps({
        "n": secrets.token_urlsafe(16),
        "client": "mac",
        "challenge": challenge,
        "port": port,
        "s": app_state,
    })
    url = await provider.get_authorization_url(settings.google_redirect_uri, state)
    return RedirectResponse(url, status_code=302)


async def _mac_callback(st: dict, code: str | None, error: str | None):
    """End of a Mac sign-in. Every outcome is a 302 to the app's loopback
    listener; none sets a cookie. Nobody the policy does not admit gets an
    account created here."""
    port = _mac_port(st.get("port"))
    app_state = st.get("s")
    challenge = st.get("challenge")
    if (
        port is None
        or not isinstance(app_state, str) or not _MAC_STATE_RE.fullmatch(app_state)
        or not isinstance(challenge, str) or not _MAC_CHALLENGE_RE.fullmatch(challenge)
    ):
        # A signed state this code would never have issued: no trusted port.
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Sign-in expired or invalid — please try again.")

    def back(reason: str) -> RedirectResponse:
        return _mac_redirect(port, error=reason, state=app_state)

    if error or not code:
        return back("cancelled")
    try:
        policy = await _mac_policy()
    except Exception:  # noqa: BLE001 — the app is waiting on the loopback port
        log.exception("Mac sign-in: could not read the local-agent policy")
        return back("failed")
    if not policy.enabled:
        return back("unavailable")

    settings = get_settings()
    provider = _get_identity_provider(settings)
    try:
        user_info = await provider.exchange_code(code, settings.google_redirect_uri)
    except Exception as exc:  # noqa: BLE001 — any IdP failure is the same answer to the app
        log.warning("Mac sign-in: code exchange failed (%s)", type(exc).__name__)
        return back("failed")
    try:
        _enforce_email_allowlist(user_info.email)
    except HTTPException:
        return back("restricted")
    if not policy.email_allowed(user_info.email):
        return back("unavailable")
    try:
        user, account = await _upsert_user_and_account(user_info)
    except Exception:  # noqa: BLE001 — the app is waiting on the loopback port
        log.exception("Mac sign-in: could not load or create the account")
        return back("failed")

    handoff = _signer(MAC_HANDOFF_SALT).dumps({
        "u": str(user.id),
        "a": str(account.id),
        "c": challenge,
        "j": secrets.token_urlsafe(16),  # single use: stored as link_jti at link
    })
    return _mac_redirect(port, code=handoff, state=app_state)


def _missing_query(*names: str) -> RequestValidationError:
    """The 422 FastAPI itself gives for required query parameters that are
    absent. ``code`` became optional for the Mac flow only; the web and iPhone
    flows keep answering exactly as they did when it was required."""
    return RequestValidationError([
        {"type": "missing", "loc": ("query", name), "msg": "Field required", "input": None}
        for name in names
    ])


@router.get("/auth/google/callback")
async def google_callback(
    code: str | None = None, state: str | None = None, error: str | None = None,
):
    st = None
    if state is not None:
        try:
            st = _signer("oauth-state").loads(state, max_age=STATE_MAX_AGE)
        except (BadSignature, SignatureExpired):
            st = None
    if isinstance(st, dict) and st.get("client") == "mac":
        return await _mac_callback(st, code, error)

    missing = [name for name, value in (("code", code), ("state", state)) if value is None]
    if missing:
        raise _missing_query(*missing)
    if st is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Sign-in expired or invalid — please try again.")
    is_ios = st.get("client") == "ios"
    settings = get_settings()
    provider = _get_identity_provider(settings)

    try:
        user_info = await provider.exchange_code(code, settings.google_redirect_uri)
    except Exception as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"OAuth exchange failed: {e}")

    try:
        _enforce_email_allowlist(user_info.email)
    except HTTPException:
        if is_ios:
            return RedirectResponse(f"{settings.mobile_redirect_uri}?error=restricted", status_code=302)
        raise
    user, account = await _upsert_user_and_account(user_info)

    if is_ios:
        handoff = _signer("mobile-handoff").dumps(
            {"u": str(user.id), "a": str(account.id), "c": st.get("challenge", "")}
        )
        return RedirectResponse(f"{settings.mobile_redirect_uri}?code={handoff}", status_code=302)

    response = RedirectResponse(_safe_next(st.get("next")) or "/dashboard", status_code=302)
    set_session(response, str(user.id), str(account.id))
    return response


async def _upsert_user_and_account(info: UserInfo) -> tuple[User, Account]:
    async with get_db_session() as db:
        user = (await db.execute(
            select(User).where(User.google_sub == info.sub)
        )).scalar_one_or_none()

        if user:
            user.last_login_at = datetime.now(timezone.utc)
            if info.name:
                user.name = info.name
            if info.avatar_url:
                user.avatar_url = info.avatar_url
            if user.tos_version != TOS_VERSION:
                user.tos_version = TOS_VERSION
                user.tos_accepted_at = datetime.now(timezone.utc)
            await db.flush()
        else:
            user = User(
                google_sub=info.sub,
                email=info.email,
                name=info.name,
                avatar_url=info.avatar_url,
                last_login_at=datetime.now(timezone.utc),
                tos_version=TOS_VERSION,
                tos_accepted_at=datetime.now(timezone.utc),
            )
            db.add(user)
            await db.flush()

        membership = (await db.execute(
            select(Membership).where(Membership.user_id == user.id, Membership.status == "active")
        )).scalars().first()

        if membership:
            account = (await db.execute(
                select(Account).where(Account.id == membership.account_id)
            )).scalar_one()
        else:
            base_slug = _make_slug(info.email)
            slug = base_slug
            suffix = 1
            while (await db.execute(select(Account).where(Account.slug == slug))).scalar_one_or_none():
                slug = f"{base_slug}-{suffix}"
                suffix += 1

            account = Account(
                slug=slug,
                name=info.name or info.email.split("@")[0],
                created_by=user.id,
            )
            db.add(account)
            await db.flush()

            db.add(Membership(account_id=account.id, user_id=user.id, role="owner"))

            # 039/002: billing account + commercial pricing assignment are
            # created in the same transaction as the account itself, so no
            # authorized account is ever unassigned.
            from cloud.billing.assignments import AssignmentError, assign_new_account
            try:
                await assign_new_account(db, account.id)
                # 039/005: the one-time trial gift (amount/expiry from the
                # assigned version's config.trial) lands in the same
                # transaction — exactly once under concurrent callbacks.
                from cloud.billing.grants import grant_trial_gift
                await grant_trial_gift(db, account.id, email=info.email)
            except AssignmentError as exc:
                # Signup must not fail on an unseeded environment; billing
                # stays off for the account until versions exist.
                log.warning("No pricing assignment for new account %s: %s", account.id, exc)
            except Exception as exc:  # noqa: BLE001 — no gift beats a failed signup
                log.warning("No trial gift for new account %s: %s", account.id, exc)

        await db.commit()
        await db.refresh(user)
        await db.refresh(account)
        return user, account


class MobileTokenRequest(BaseModel):
    code: str
    verifier: str


@router.post("/auth/mobile/token")
async def mobile_token(body: MobileTokenRequest):
    """iPhone app: swap the hand-off code (+ PKCE verifier) for a session token.

    The token is the same signed value the web cookie carries; the app sends it
    as `X-Luna-Session`. The code is bound to the verifier the app generated,
    so an intercepted `lunacontrol://` redirect is useless on its own.
    """
    try:
        data = _signer("mobile-handoff").loads(body.code, max_age=HANDOFF_MAX_AGE)
    except (BadSignature, SignatureExpired):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Sign-in code expired or invalid.")
    if not data.get("c") or not hmac.compare_digest(_pkce_s256(body.verifier), data["c"]):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Sign-in code does not match this device.")
    return {
        "token": make_session_token(data["u"], data["a"]),
        "expires_in": MAX_AGE,
        "header": "X-Luna-Session",
    }


@router.get("/auth/logout")
async def logout():
    response = RedirectResponse("/", status_code=302)
    clear_session(response)
    return response


@router.get("/api/auth/me")
async def me(user: User = Depends(require_user)):
    async with get_db_session() as db:
        membership = (await db.execute(
            select(Membership).where(Membership.user_id == user.id, Membership.status == "active")
        )).scalars().first()

        account = None
        if membership:
            account = (await db.execute(
                select(Account).where(Account.id == membership.account_id)
            )).scalar_one_or_none()

    return {
        "user": {
            "id": str(user.id),
            "email": user.email,
            "name": user.name,
            "avatar_url": user.avatar_url,
            "is_admin": user.is_admin,
        },
        "account": {
            "id": str(account.id),
            "slug": account.slug,
            "name": account.name,
            "plan": account.plan,
        } if account else None,
    }
