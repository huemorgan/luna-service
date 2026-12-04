"""Local agents (a Luna running on a user's own Mac): HTTP API.

Admin side: read and change the policy that governs local agents. The policy
is one ``app_settings`` row; see ``cloud/gateway/local_agents.py`` for the keys,
their defaults and their bounds. The feature is off until an admin sets
``enabled`` to true here. An admin can also list the Macs of every account
and disconnect one.

Device side: ``POST /api/local-agents/link`` ends a sign-in from the Luna for
Mac app. It takes the one-time hand-off code the browser brought back to the
app (``/auth/login?client=mac``) plus the PKCE verifier, creates or re-links
the device's agent row and returns the device's gateway token, once, together
with the configuration a local Luna needs. It never returns a session token
and never a real provider key.

After that the Mac holds only its gateway token, and ``/api/agent/local/*``
is what that token can ask besides the proxy: its own status and credits, its
configuration, a new token before the old one expires, and to be unlinked.

Dashboard side: ``/api/local-agents`` lets a signed-in member see the Macs of
the account, rename one and disconnect one. Removing one is the existing
``DELETE /api/agents/{id}``.

However a device loses its access (unlink, disconnect, removal, admin
revoke), every token it has is revoked in that same transaction.
"""

from __future__ import annotations

import hmac
import logging
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from cloud import config as cloud_config
from cloud.api import auth_routes
from cloud.api.admin_routes import _audit, _client_ip
from cloud.api.agent_routes import _make_slug, random_agent_color
from cloud.api.gateway_agent_routes import _bearer
from cloud.auth.deps import enforce_same_origin, require_active_account, require_admin
from cloud.billing import grants as billing_grants
from cloud.billing import hosting as billing_hosting
from cloud.billing import ledger, rating
from cloud.billing import usage as usage_svc
from cloud.billing.models import AgentCreditLimit
from cloud.billing.stripe_gateway import payments_enabled_for
from cloud.db import session as db_session
from cloud.db.models import Account, Agent, GatewayTenantToken, Membership, User
from cloud.gateway import local_agents, local_limits
from cloud.gateway import tokens as gateway_tokens

log = logging.getLogger(__name__)

# CSRF: mutations on cookie-authenticated admin routes verify Origin/Referer.
admin_router = APIRouter(
    prefix="/api/admin/local-agents",
    tags=["local-agents-admin"],
    dependencies=[Depends(enforce_same_origin)],
)


def _settings_response(stored: Any, updated_at) -> dict:
    """``settings`` is what the service acts on (defaults overlaid by the
    stored object, or the switched-off defaults when the stored object is
    invalid); ``stored`` is the row as it is."""
    return {
        "settings": local_agents.effective_policy(stored).public_dict(),
        "stored": stored if isinstance(stored, dict) else {},
        "updated_at": local_agents.iso_utc(updated_at),
    }


@admin_router.get("/settings")
async def get_local_agent_settings(admin: User = Depends(require_admin)):
    """The policy as stored now (read from the database, not from the cache)."""
    async with db_session.get_session() as db:
        stored, updated_at = await local_agents.read_stored_policy(db)
    return _settings_response(stored, updated_at)


@admin_router.put("/settings")
async def update_local_agent_settings(
    request: Request,
    patch: dict[str, Any] = Body(...),
    admin: User = Depends(require_admin),
):
    """Partial update: only the keys in the body change. An unknown key or a
    value out of bounds is refused with 422 and nothing is stored."""
    ip = _client_ip(request)
    async with db_session.get_session() as db:
        try:
            before, after, _policy = await local_agents.update_stored_policy(db, patch)
        except local_agents.PolicyError as exc:
            # Same shape as FastAPI's own validation errors, without the input.
            raise HTTPException(
                422, detail=[{**e, "loc": ["body", *e["loc"]]} for e in exc.errors],
            ) from None
        await _audit(
            db, action="local_agents.settings_updated", actor=admin, actor_ip=ip,
            target=local_agents.SETTINGS_KEY, metadata={"keys": sorted(patch)},
            before_state=before, after_state=after,
        )
        await db.commit()
        stored, updated_at = await local_agents.read_stored_policy(db)
    local_agents.invalidate_policy_cache()
    # Key names only: the allow list holds email addresses.
    log.info("local agents settings updated by admin %s: %s", admin.id, sorted(patch))
    return _settings_response(stored, updated_at)


# ── Device side: link ─────────────────────────────────────────────────────────

# No session and no cookie on this router: the caller is the Mac app, and what
# authenticates it is the hand-off code plus the PKCE verifier.
link_router = APIRouter(prefix="/api/local-agents", tags=["local-agents"])

DEFAULT_DEVICE_LABEL = "My Mac"
MAX_LABEL_CHARS = 64
MAX_DEVICE_FIELD_CHARS = 32


def _now() -> datetime:
    """The clock of the link code: the same one token expiry is judged by."""
    return gateway_tokens._now()


def _refusal(status_code: int, code: str, message: str, **extra: Any) -> HTTPException:
    """Error shape of the local-agent endpoints: ``{"detail": {"code", "message"}}``."""
    return HTTPException(status_code, detail={"code": code, "message": message, **extra})


def _clean_text(value: str) -> str:
    """Drop control and other invisible characters (Unicode categories C*),
    then trim. A label is shown in the dashboard; it must not carry line
    breaks, escape sequences or direction overrides."""
    return "".join(ch for ch in value if unicodedata.category(ch)[0] != "C").strip()


class LinkRequest(BaseModel):
    code: str = Field(min_length=1, max_length=4096)
    # RFC 7636 verifier: 43-128 unreserved characters.
    verifier: str = Field(pattern=r"^[A-Za-z0-9._~-]{43,128}$")
    # Generated by the app, not secret. One agent row per (account, device).
    device_id: uuid.UUID
    label: str = Field(DEFAULT_DEVICE_LABEL, max_length=256)
    platform: str | None = Field(None, max_length=128)
    os_version: str | None = Field(None, max_length=128)
    app_version: str | None = Field(None, max_length=128)
    arch: str | None = Field(None, max_length=128)

    @field_validator("label")
    @classmethod
    def _check_label(cls, v: str) -> str:
        v = _clean_text(v)
        if not 1 <= len(v) <= MAX_LABEL_CHARS:
            raise ValueError(f"label must be 1-{MAX_LABEL_CHARS} characters")
        return v

    @field_validator("platform", "os_version", "app_version", "arch")
    @classmethod
    def _check_device_field(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = _clean_text(v)
        if len(v) > MAX_DEVICE_FIELD_CHARS:
            raise ValueError(f"must be at most {MAX_DEVICE_FIELD_CHARS} characters")
        return v or None


def _local_meta(agent: Agent) -> dict:
    """``config_overrides["local"]`` of an agent, or {} when it has none."""
    meta = (agent.config_overrides or {}).get("local")
    return meta if isinstance(meta, dict) else {}


def agent_object(agent: Agent) -> dict:
    """A local agent as the device endpoints return it."""
    return {
        "id": str(agent.id),
        "name": agent.name,
        "slug": agent.slug,
        "runtime_kind": agent.runtime_kind,
        "status": agent.status,
        "created_at": local_agents.iso_utc(agent.created_at),
        "linked_at": _local_meta(agent).get("linked_at"),
    }


def account_object(account: Account, user: User | None = None) -> dict:
    """The account a device is linked to. ``user`` is the person who signed
    in on that device; ``email`` and ``user_name`` are theirs."""
    out = {"id": str(account.id), "slug": account.slug, "name": account.name}
    if user is not None:
        out["email"] = user.email
        out["user_name"] = user.name
    return out


def credential_object(
    info: gateway_tokens.TokenInfo,
    policy: local_agents.LocalAgentPolicy,
    *,
    raw: str | None = None,
) -> dict:
    """A device credential. ``raw`` is passed exactly twice in a token's life:
    in the response that minted it (link, rotate). ``refresh_after`` is when
    the app should rotate: ``token_refresh_window_days`` before expiry."""
    refresh_after = None
    if info.expires_at is not None:
        refresh_after = info.expires_at - timedelta(days=policy.token_refresh_window_days)
    out: dict = {}
    if raw is not None:
        out["token"] = raw
    out.update({
        "token_id": info.token_id,
        "label": info.label,
        "created_at": local_agents.iso_utc(info.created_at),
        "expires_at": local_agents.iso_utc(info.expires_at),
        "refresh_after": local_agents.iso_utc(refresh_after),
    })
    return out


async def billing_object(db, account_id: uuid.UUID, policy: local_agents.LocalAgentPolicy) -> dict:
    """``mode`` is the billing mode that applies to a local agent of this
    account: always enforce under the default policy, else the account's own.
    ``payments_enabled`` says whether credits can be bought right now."""
    if policy.enforcement == "enforce":
        mode = "enforce"
    else:
        mode = await billing_hosting.effective_mode_for(db, account_id)
    try:
        config = await billing_grants.account_config(db, account_id)
        payments = bool(await payments_enabled_for(db, config))
    except Exception:  # noqa: BLE001 — unseeded billing: nothing can be bought
        payments = False
    return {"mode": mode, "payments_enabled": payments}


def urls_object() -> dict:
    """Dashboard pages the app links to, built from ``CLOUD_BASE_URL``."""
    base = cloud_config.get_settings().base_url.rstrip("/")
    return {
        "buy_credits": f"{base}/dashboard/billing",
        "manage": f"{base}/dashboard",
        "usage": f"{base}/dashboard/usage",
    }


# 1 credit = $0.01, public by design (same constant as /api/public/pricing).
USD_PER_CREDIT = 0.01


def credits_state(
    *,
    balance: int,
    today: int,
    month: int,
    daily_limit: int | None,
    monthly_limit: int | None,
    policy: local_agents.LocalAgentPolicy,
) -> str:
    """What stands between this device and its next call, first match wins:
    ``exhausted``, ``daily_limit``, ``monthly_limit``, ``low``, ``ok``. It is
    what the app shows; the gateway decides each call on its own."""
    if balance <= -policy.overdraft_floor_credits:
        return "exhausted"
    if daily_limit is not None and today >= daily_limit:
        return "daily_limit"
    if monthly_limit is not None and month >= monthly_limit:
        return "monthly_limit"
    if balance <= policy.low_balance_credits:
        return "low"
    return "ok"


async def credits_object(
    db, agent: Agent, policy: local_agents.LocalAgentPolicy, now: datetime,
) -> dict:
    """Balance, spend and limits as one device sees them.

    ``today_credits`` and ``month_credits`` are this device's rated charges
    of the UTC day and month; ``account_today_credits`` is every agent of the
    account. ``state`` also looks at the limit meter (settled credits plus
    open holds, what the gateway compares with a limit), so it never says
    ``ok`` while that meter is already at the limit."""
    day, month = usage_svc.day_start(now), usage_svc.month_start(now)
    today = (await usage_svc.charged_credits_by_agent(
        db, [agent.id], day, account_id=agent.account_id,
    )).get(agent.id, 0)
    this_month = (await usage_svc.charged_credits_by_agent(
        db, [agent.id], month, account_id=agent.account_id,
    )).get(agent.id, 0)
    use = (await usage_svc.limit_use_by_agent(db, [agent.id], now))[agent.id]
    balance = int(await ledger.posted_balance(db, agent.account_id))
    return {
        "balance_credits": balance,
        "today_credits": today,
        "month_credits": this_month,
        "account_today_credits": await usage_svc.account_charged_credits(db, agent.account_id, day),
        "daily_limit_credits": use.daily_limit,
        "monthly_limit_credits": use.monthly_limit,
        "daily_resets_at": local_agents.iso_utc(usage_svc.next_day_start(now)),
        "monthly_resets_at": local_agents.iso_utc(usage_svc.next_month_start(now)),
        "low_balance_credits": policy.low_balance_credits,
        "state": credits_state(
            balance=balance,
            today=max(today, use.daily_used),
            month=max(this_month, use.monthly_used),
            daily_limit=use.daily_limit,
            monthly_limit=use.monthly_limit,
            policy=policy,
        ),
        "usd_per_credit": USD_PER_CREDIT,
    }


async def _linking_identity(db, data: dict) -> tuple[User, Account] | None:
    """The user and account a hand-off code names, when the user still exists
    and is an active member of that account and the account is active."""
    try:
        user_id, account_id = uuid.UUID(data["u"]), uuid.UUID(data["a"])
    except ValueError:
        return None
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        return None
    member = (await db.execute(
        select(Membership.id).where(
            Membership.user_id == user_id,
            Membership.account_id == account_id,
            Membership.status == "active",
        )
    )).scalar_one_or_none()
    if member is None:
        return None
    account = (await db.execute(select(Account).where(Account.id == account_id))).scalar_one_or_none()
    if account is None or account.status != "active":
        return None
    return user, account


async def _device_list(db, agents: list[Agent]) -> list[dict]:
    """The account's devices, for the body of the "too many devices" answer."""
    if not agents:
        return []
    last_used = dict((await db.execute(
        select(GatewayTenantToken.agent_id, func.max(GatewayTenantToken.last_used_at))
        .where(GatewayTenantToken.agent_id.in_([a.id for a in agents]))
        .group_by(GatewayTenantToken.agent_id)
    )).all())
    return [
        {
            "agent_id": str(a.id),
            "label": a.name,
            "status": a.status,
            "last_used_at": local_agents.iso_utc(last_used.get(a.id)),
        }
        for a in agents
    ]


async def _free_slug(db, label: str, account_slug: str) -> str:
    """Same rule as a hosted Luna: account slug + name, numbered when taken."""
    base_slug = _make_slug(label, account_slug)
    slug = base_slug
    suffix = 1
    while (await db.execute(select(Agent.id).where(Agent.slug == slug))).first() is not None:
        suffix += 1
        slug = f"{base_slug}-{suffix}"
    return slug


async def _lock_account_for_link(db, account_id: uuid.UUID) -> None:
    """Row-lock the account's billing row for the rest of the transaction.
    Sign-up creates that row, but an account from before billing existed may
    have none, and then the lock helper inserts it. Two links that both find
    it missing both insert; the loser's insert fails once the winner commits.
    The savepoint keeps that failure from ending the request: the row exists
    by then, so it is locked like any other."""
    try:
        async with db.begin_nested():
            await ledger.lock_billing_account(db, account_id)
        return
    except IntegrityError:
        pass
    await ledger.lock_billing_account(db, account_id)


async def _link_device(
    db,
    *,
    policy: local_agents.LocalAgentPolicy,
    user: User,
    account: Account,
    body: LinkRequest,
    jti: str,
    now: datetime,
) -> tuple[Agent, bool, str]:
    """Everything link writes, in the caller's transaction. Returns the agent
    row, whether it is new, and the raw token. Raises the refusals of checks
    7-9; the caller rolls back."""
    # Serializes links of one account, so the single-use check and the device
    # cap cannot be raced past. The unique index on link_jti is the backstop.
    await _lock_account_for_link(db, account.id)

    used = (await db.execute(
        select(GatewayTenantToken.token_hash).where(GatewayTenantToken.link_jti == jti).limit(1)
    )).first()
    if used is not None:
        raise _refusal(409, "code_already_used", "This sign-in code was already used. Sign in again.")

    devices = list((await db.execute(
        select(Agent).where(
            Agent.account_id == account.id,
            Agent.runtime_kind == local_agents.LOCAL_RUNTIME_KIND,
            Agent.deleted_at.is_(None),
        ).order_by(Agent.created_at, Agent.id)
    )).scalars().all())
    # Matched in Python: the test database has no JSON operators.
    device_id = str(body.device_id)
    agent = next((a for a in devices if _local_meta(a).get("device_id") == device_id), None)
    if agent is not None:
        # Hold the device's row and read it again. A disconnect or a removal
        # that was in flight when the list above was read has committed by
        # the time the lock is granted, and what it wrote has to be seen
        # here: otherwise the update below leaves its "unlinked" in place
        # under a freshly minted token, or revives a removed row.
        await db.refresh(agent, with_for_update=True)
        if agent.deleted_at is not None:
            # Removed meanwhile. As after any removal, this Mac is a new device.
            devices = [a for a in devices if a is not agent]
            agent = None
    created = agent is None

    meta = {
        "device_id": device_id,
        "label": body.label,
        "platform": body.platform,
        "os_version": body.os_version,
        "app_version": body.app_version,
        "arch": body.arch,
        "linked_at": local_agents.iso_utc(now),
        # Who signed in on this Mac last. A device answers "who am I signed
        # in as" from this; the row's creator is whoever linked it first.
        "linked_by": str(user.id),
    }
    cap = policy.monthly_request_cap

    if agent is None:
        limit = policy.cap_for(account.id)
        if len(devices) >= limit:
            raise _refusal(
                409, "local_agent_limit",
                f"This account can link {limit} Mac{'s' if limit != 1 else ''}."
                " Remove one in the dashboard to link another.",
                limit=limit, devices=await _device_list(db, devices),
            )
        overrides: dict = {"local": meta}
        if cap is not None:
            overrides["gateway"] = {"monthly_request_cap": cap}
        agent = Agent(
            account_id=account.id,
            creator_id=user.id,
            name=body.label,
            slug=await _free_slug(db, body.label, account.slug),
            status=local_agents.STATUS_LINKED,
            runtime_kind=local_agents.LOCAL_RUNTIME_KIND,
            runtime_ref=None,
            internal_url=None,
            color=random_agent_color(),
            config_overrides=overrides,
        )
        db.add(agent)
    else:
        # A new dict: JSONB is not tracked in place. The gateway guardrail is
        # insert-only, so a cap an admin edited is kept.
        overrides = dict(agent.config_overrides or {})
        overrides["local"] = meta
        gateway = overrides.get("gateway")
        gateway = dict(gateway) if isinstance(gateway, dict) else {}
        if cap is not None and "monthly_request_cap" not in gateway:
            gateway["monthly_request_cap"] = cap
            overrides["gateway"] = gateway
        agent.config_overrides = overrides
        agent.name = body.label
        agent.status = local_agents.STATUS_LINKED
    await db.flush()

    if policy.hosting_fee == "standard":
        # Never start_hosting: that one enqueues machine provisioning.
        try:
            await billing_hosting.start_local_hosting(
                db, agent_id=agent.id, account_id=account.id, now=now,
            )
        except billing_hosting.HostingError as exc:
            raise _refusal(402, exc.code, str(exc)) from None
        except rating.RatingUnavailable:
            # The owner asked for a fee and no price can be resolved: refuse
            # rather than link for free.
            raise _refusal(
                503, "hosting_unavailable", "Linking a Mac is not available right now.",
            ) from None

    # Insert-only, and always with updated_by, so the limit binds for paying
    # accounts too (limits without updated_by bind only for trial accounts).
    if await db.get(AgentCreditLimit, agent.id) is None:
        trial = await billing_grants.is_trial_account(db, account.id)
        daily = (
            policy.trial_default_daily_limit_credits if trial
            else policy.default_daily_limit_credits
        )
        monthly = policy.default_monthly_limit_credits
        if daily is not None or monthly is not None:
            db.add(AgentCreditLimit(
                agent_id=agent.id,
                daily_limit_credits=daily,
                monthly_limit_credits=monthly,
                updated_by=user.id,
            ))
            await db.flush()

    # Signing in again on a Mac kills every older token of that Mac.
    try:
        raw = await gateway_tokens.issue_token(
            db, agent.id,
            revoke_existing=True,
            label=body.label,
            expires_at=now + timedelta(days=policy.token_ttl_days),
            link_jti=jti,
        )
    except IntegrityError:
        # Two requests with the same code got past the check above; the
        # unique index let one of them through.
        raise _refusal(
            409, "code_already_used", "This sign-in code was already used. Sign in again.",
        ) from None
    return agent, created, raw


async def _answer(db, *, agent, created, info, config, raw, account, user, policy, now) -> dict:
    """The answer of a link: the device token once, and what a local Luna needs."""
    return {
        "created": created,
        "agent": agent_object(agent),
        "account": account_object(account, user),
        "credential": credential_object(info, policy, raw=raw),
        "config": config,
        "credits": await credits_object(db, agent, policy, now),
        "billing": await billing_object(db, account.id, policy),
        "urls": urls_object(),
    }


async def link_answer(db, *, agent, created, raw, account, user, policy, now) -> dict:
    """The answer of ``/link`` for a token minted elsewhere in this
    transaction (the code link of luna-mac plan 028)."""
    info = await gateway_tokens.inspect_token(db, raw)
    config = await local_agents.build_local_bundle(db, agent, policy)
    return await _answer(db, agent=agent, created=created, info=info, config=config, raw=raw,
                         account=account, user=user, policy=policy, now=now)


@link_router.post("/link")
async def link_local_agent(body: LinkRequest, response: Response):
    """End of a Mac sign-in: trade the hand-off code and its PKCE verifier
    for this device's gateway token and configuration."""
    # The answer carries a credential.
    response.headers["Cache-Control"] = "no-store"

    async with db_session.get_session() as db:
        policy = await local_agents.get_policy(db)
        if not policy.enabled:
            raise _refusal(403, "local_agents_disabled", "Linking a Mac is not available.")

        data = auth_routes.load_mac_handoff(body.code)
        if data is None:
            raise _refusal(400, "invalid_code", "Sign-in code expired or invalid. Sign in again.")
        if not hmac.compare_digest(
            auth_routes._pkce_s256(body.verifier).encode(), data["c"].encode(),
        ):
            raise _refusal(400, "verifier_mismatch", "Sign-in code does not match this device.")

        identity = await _linking_identity(db, data)
        if identity is None:
            raise _refusal(403, "account_unavailable", "This account is not available.")
        user, account = identity
        if not policy.email_allowed(user.email):
            raise _refusal(403, "not_allowed", "Linking a Mac is not available for this account yet.")
        if not policy.allow_trial_accounts and await billing_grants.is_trial_account(db, account.id):
            raise _refusal(
                403, "trial_not_allowed", "Linking a Mac needs an account that has bought credits.",
            )

        now = _now()
        try:
            agent, created, raw = await _link_device(
                db, policy=policy, user=user, account=account, body=body, jti=data["j"], now=now,
            )
            info = await gateway_tokens.inspect_token(db, raw)
            config = await local_agents.build_local_bundle(db, agent, policy)
            await db.commit()
        except BaseException:
            await db.rollback()
            raise

        result = await _answer(db, agent=agent, created=created, info=info, config=config, raw=raw,
                               account=account, user=user, policy=policy, now=now)
        agent_id, token_id = agent.id, info.token_id

    local_agents.drop_agent_caches(agent_id)
    # Ids only: never the token, never an address.
    log.info(
        "local agent linked: agent %s account %s created=%s token %s",
        agent_id, account.id, created, token_id,
    )
    return result


# ── Device side: what the gateway token can ask ───────────────────────────────

# No session here either. The caller is a Mac that holds a gateway token, and
# the token is all it holds: these routes answer about that one device only.
# Also served under /proxy (see main.py), because a Luna's gateway base URL
# ends in /proxy.
device_router = APIRouter(prefix="/api/agent/local", tags=["local-agents-device"])


@dataclass
class DeviceAuth:
    """A device token that passed every check, and what it belongs to."""

    raw: str
    info: gateway_tokens.TokenInfo
    agent: Agent
    account: Account | None
    policy: local_agents.LocalAgentPolicy


async def _device_auth(
    db,
    authorization: str | None,
    x_token: str | None,
    *,
    lock: bool = False,
    leaving: bool = False,
) -> DeviceAuth:
    """Authenticate a device by its gateway token, or raise the refusal that
    tells the app why: 401 ``token_missing``, ``token_unknown``,
    ``token_revoked``, ``token_expired``, ``local_agents_disabled``,
    ``agent_unlinked``; 403 ``not_a_local_agent``, ``account_unavailable``;
    429 ``rate_limited`` with ``Retry-After``.

    The four device routes share one request bucket per device (60 a minute,
    apart from the proxy's). It is counted first, for the agent the token
    belongs to whether or not the token is still good, so a Mac that keeps
    asking with a dead token is bounded too. A token nobody issued belongs to
    no agent and is not counted.

    ``lock`` is for the routes that change the device's tokens: the agent row
    is locked first and the token judged afterwards, so two of them cannot
    interleave. ``leaving`` is for unlink: giving access up must work when the
    feature is switched off, when the account is suspended and when the row
    is already unlinked, so only the token itself and the kind are checked."""
    raw = _bearer(authorization, x_token)
    if not raw:
        raise _refusal(401, "token_missing", "No device credential was sent.")

    owner_id = await gateway_tokens.token_agent_id(db, raw)
    if owner_id is not None:
        wait = local_limits.check_device_routes(owner_id)
        if wait is not None:
            raise HTTPException(
                429,
                detail={
                    "code": "rate_limited",
                    "message": "This Mac is asking too often. Try again shortly.",
                    "retry_after": wait,
                },
                headers={"Retry-After": str(wait)},
            )
        if lock:
            await db.execute(select(Agent.id).where(Agent.id == owner_id).with_for_update())

    agent_id = await gateway_tokens.verify_token(db, raw)
    info = await gateway_tokens.inspect_token(db, raw)
    if info is None:
        raise _refusal(401, "token_unknown", "This credential is not known. Sign in again.")
    if info.revoked:
        raise _refusal(401, "token_revoked", "This Mac was disconnected. Sign in again.")
    if info.expired:
        raise _refusal(401, "token_expired", "This credential has expired. Sign in again.")
    if agent_id is None:
        # verify_token is the authority; it and the description disagree.
        raise _refusal(401, "token_unknown", "This credential is not known. Sign in again.")

    agent = (await db.execute(select(Agent).where(Agent.id == agent_id))).scalar_one_or_none()
    if agent is None:
        raise _refusal(401, "token_unknown", "This credential is not known. Sign in again.")
    if not local_agents.is_local(agent):
        raise _refusal(403, "not_a_local_agent", "This credential does not belong to a Mac.")

    policy = await local_agents.get_policy(db)
    account = (await db.execute(
        select(Account).where(Account.id == agent.account_id)
    )).scalar_one_or_none()
    if leaving:
        return DeviceAuth(raw=raw, info=info, agent=agent, account=account, policy=policy)

    if not policy.enabled:
        raise _refusal(401, "local_agents_disabled", "Luna on a Mac is not available right now.")
    if agent.deleted_at is not None or agent.status != local_agents.STATUS_LINKED:
        raise _refusal(401, "agent_unlinked", "This Mac is no longer linked. Sign in again.")
    if account is None or account.status != "active":
        raise _refusal(403, "account_unavailable", "This account is not available.")
    return DeviceAuth(raw=raw, info=info, agent=agent, account=account, policy=policy)


async def _linked_user(db, agent: Agent) -> User | None:
    """The person who signed in on this Mac: whoever linked it last, or for a
    row from before that was recorded, whoever linked it first."""
    for candidate in (_local_meta(agent).get("linked_by"), agent.creator_id):
        try:
            user_id = uuid.UUID(str(candidate))
        except ValueError:
            continue
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
        if user is not None:
            return user
    return None


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """``If-None-Match`` against one strong ETag. Accepts a list, a weak
    prefix, ``*``, and the value without its quotes."""
    if not if_none_match:
        return False
    for part in if_none_match.split(","):
        tag = part.strip()
        if tag.startswith("W/"):
            tag = tag[2:]
        if tag in ("*", etag, etag.strip('"')):
            return True
    return False


@device_router.get("/status")
async def device_status(
    response: Response,
    authorization: str | None = Header(default=None),
    x_luna_gateway_token: str | None = Header(default=None),
):
    """Who this Mac is signed in as, what it may spend and whether its
    configuration changed. Reads only."""
    response.headers["Cache-Control"] = "no-store"
    async with db_session.get_session() as db:
        auth = await _device_auth(db, authorization, x_luna_gateway_token)
        now = _now()
        credential = credential_object(auth.info, auth.policy)
        credential["last_used_at"] = local_agents.iso_utc(auth.info.last_used_at)
        bundle = await local_agents.build_local_bundle(db, auth.agent, auth.policy)
        return {
            "agent": agent_object(auth.agent),
            "account": account_object(auth.account, await _linked_user(db, auth.agent)),
            "credential": credential,
            "credits": await credits_object(db, auth.agent, auth.policy, now),
            "billing": await billing_object(db, auth.account.id, auth.policy),
            "config_version": bundle["version"],
            "urls": urls_object(),
            "server_time": local_agents.iso_utc(now),
        }


@device_router.get("/config")
async def device_config(
    authorization: str | None = Header(default=None),
    x_luna_gateway_token: str | None = Header(default=None),
    if_none_match: str | None = Header(default=None),
):
    """The configuration bundle, with its version as the ETag. A request that
    already has this version gets 304 and no body."""
    async with db_session.get_session() as db:
        auth = await _device_auth(db, authorization, x_luna_gateway_token)
        bundle = await local_agents.build_local_bundle(db, auth.agent, auth.policy)
    etag = f'"{bundle["version"]}"'
    # The app revalidates every time; nothing in between may keep a copy.
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if _etag_matches(if_none_match, etag):
        return Response(status_code=304, headers=headers)
    return JSONResponse({"config": bundle}, headers=headers)


@device_router.post("/rotate")
async def rotate_device_token(
    response: Response,
    authorization: str | None = Header(default=None),
    x_luna_gateway_token: str | None = Header(default=None),
):
    """A new token with the full lifetime. The token that asked stays valid
    for ``rotate_grace_seconds`` more, so a Mac that loses this answer can ask
    again; every other token of the device is revoked. At most two tokens of
    a device are alive at any time."""
    # The answer carries a credential.
    response.headers["Cache-Control"] = "no-store"
    async with db_session.get_session() as db:
        auth = await _device_auth(db, authorization, x_luna_gateway_token, lock=True)
        policy, now = auth.policy, _now()
        try:
            await gateway_tokens.revoke_other_tokens(db, auth.agent.id, auth.raw)
            previous_expires_at = await gateway_tokens.expire_token_by(
                db, auth.raw, now + timedelta(seconds=policy.rotate_grace_seconds),
            )
            raw = await gateway_tokens.issue_token(
                db, auth.agent.id,
                revoke_existing=False,
                label=auth.agent.name,
                expires_at=now + timedelta(days=policy.token_ttl_days),
            )
            info = await gateway_tokens.inspect_token(db, raw)
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        result = {
            "credential": credential_object(info, policy, raw=raw),
            "previous_token_expires_at": local_agents.iso_utc(previous_expires_at),
        }
        agent_id, old_id, new_id = auth.agent.id, auth.info.token_id, info.token_id
    # Ids only: never a token.
    log.info("local agent token rotated: agent %s token %s -> %s", agent_id, old_id, new_id)
    return result


@device_router.post("/unlink")
async def unlink_device(
    response: Response,
    authorization: str | None = Header(default=None),
    x_luna_gateway_token: str | None = Header(default=None),
):
    """Sign this Mac out: every token of the device is revoked, the token that
    asked included, and the device shows as disconnected. Its row, limits and
    usage history stay. A second call finds its token revoked and gets 401."""
    response.headers["Cache-Control"] = "no-store"
    async with db_session.get_session() as db:
        auth = await _device_auth(
            db, authorization, x_luna_gateway_token, lock=True, leaving=True,
        )
        agent_id = auth.agent.id
        try:
            revoked = await local_agents.unlink_agent(db, auth.agent, now=_now())
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
    local_agents.drop_agent_caches(agent_id)
    log.info("local agent unlinked by its device: agent %s, %s token(s) revoked", agent_id, revoked)
    return {"unlinked": True}


# ── Dashboard side: the Macs of an account ────────────────────────────────────

# Cookie (or X-Luna-Session) authenticated, so mutations verify Origin/Referer.
# Scoped to the session's account: a Mac of another account does not exist here.
session_router = APIRouter(
    prefix="/api/local-agents",
    tags=["local-agents"],
    dependencies=[Depends(enforce_same_origin)],
)


def _not_found() -> HTTPException:
    return _refusal(404, "not_found", "No such Mac in this account.")


async def _own_local_agent(db, account: Account, agent_id: str, *, lock: bool = False) -> Agent:
    """A local agent of this account that is not deleted, or 404: the same
    answer for a missing, deleted or hosted agent and for another account's."""
    try:
        wanted = uuid.UUID(agent_id)
    except ValueError:
        raise _not_found() from None
    query = select(Agent).where(
        Agent.id == wanted,
        Agent.account_id == account.id,
        Agent.runtime_kind == local_agents.LOCAL_RUNTIME_KIND,
        Agent.deleted_at.is_(None),
    )
    if lock:
        query = query.with_for_update()
    agent = (await db.execute(query)).scalar_one_or_none()
    if agent is None:
        raise _not_found()
    return agent


async def _last_used_by_agent(db, agent_ids: list[uuid.UUID]) -> dict:
    """Newest ``last_used_at`` over all tokens an agent ever had, live or not."""
    if not agent_ids:
        return {}
    return dict((await db.execute(
        select(GatewayTenantToken.agent_id, func.max(GatewayTenantToken.last_used_at))
        .where(GatewayTenantToken.agent_id.in_(agent_ids))
        .group_by(GatewayTenantToken.agent_id)
    )).all())


async def dashboard_objects(db, account_id: uuid.UUID, agents: list[Agent], now: datetime) -> list[dict]:
    """Local agents of one account as the dashboard shows them. ``tokens``
    holds live tokens only, never a token value; ``usage`` is the device's
    rated charges of the UTC day and month."""
    ids = [a.id for a in agents]
    last_used = await _last_used_by_agent(db, ids)
    limit_use = await usage_svc.limit_use_by_agent(db, ids, now)
    today = await usage_svc.charged_credits_by_agent(
        db, ids, usage_svc.day_start(now), account_id=account_id,
    )
    month = await usage_svc.charged_credits_by_agent(
        db, ids, usage_svc.month_start(now), account_id=account_id,
    )
    out = []
    for agent in agents:
        meta = _local_meta(agent)
        use = limit_use[agent.id]
        out.append({
            "id": str(agent.id),
            "name": agent.name,
            "slug": agent.slug,
            "status": agent.status,
            "device": {
                key: meta.get(key)
                for key in ("label", "platform", "os_version", "app_version", "arch")
            },
            "created_at": local_agents.iso_utc(agent.created_at),
            "linked_at": meta.get("linked_at"),
            "last_used_at": local_agents.iso_utc(last_used.get(agent.id)),
            "tokens": [
                {
                    "token_id": gateway_tokens.token_id(t.token_hash),
                    "label": t.label,
                    "created_at": local_agents.iso_utc(t.created_at),
                    "last_used_at": local_agents.iso_utc(t.last_used_at),
                    "expires_at": local_agents.iso_utc(t.expires_at),
                }
                for t in await gateway_tokens.list_live_tokens(db, agent.id)
            ],
            "limits": {
                "daily_limit_credits": use.daily_limit,
                "monthly_limit_credits": use.monthly_limit,
            },
            "usage": {
                "today_credits": today.get(agent.id, 0),
                "month_credits": month.get(agent.id, 0),
            },
        })
    return out


class RenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=256)

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        v = _clean_text(v)
        if not 1 <= len(v) <= MAX_LABEL_CHARS:
            raise ValueError(f"name must be 1-{MAX_LABEL_CHARS} characters")
        return v


@session_router.get("")
async def list_local_agents(auth: tuple[User, Account] = Depends(require_active_account)):
    """The account's Macs, disconnected ones included, oldest first.
    ``enabled`` and ``limit`` tell the dashboard whether another can be linked."""
    _, account = auth
    async with db_session.get_session() as db:
        policy = await local_agents.get_policy(db)
        agents = list((await db.execute(
            select(Agent).where(
                Agent.account_id == account.id,
                Agent.runtime_kind == local_agents.LOCAL_RUNTIME_KIND,
                Agent.deleted_at.is_(None),
            ).order_by(Agent.created_at, Agent.id)
        )).scalars().all())
        return {
            "enabled": policy.enabled,
            "limit": policy.cap_for(account.id),
            "agents": await dashboard_objects(db, account.id, agents, _now()),
        }


@session_router.patch("/{agent_id}")
async def rename_local_agent(
    agent_id: str,
    body: RenameRequest,
    auth: tuple[User, Account] = Depends(require_active_account),
):
    """Rename a Mac. The slug and the labels of its tokens stay. The next
    sign-in on that Mac sets the name to the label the app sends."""
    _, account = auth
    async with db_session.get_session() as db:
        agent = await _own_local_agent(db, account, agent_id, lock=True)
        agent.name = body.name
        await db.commit()
        return (await dashboard_objects(db, account.id, [agent], _now()))[0]


@session_router.post("/{agent_id}/revoke")
async def revoke_local_agent(
    agent_id: str,
    auth: tuple[User, Account] = Depends(require_active_account),
):
    """Disconnect a Mac: the same effects as the device unlinking itself.
    Works whatever the policy says, and again on a Mac already disconnected."""
    user, account = auth
    async with db_session.get_session() as db:
        agent = await _own_local_agent(db, account, agent_id, lock=True)
        try:
            revoked = await local_agents.unlink_agent(db, agent, now=_now())
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        revoked_id = agent.id
    local_agents.drop_agent_caches(revoked_id)
    log.info(
        "local agent revoked from the dashboard: agent %s by user %s, %s token(s) revoked",
        revoked_id, user.id, revoked,
    )
    return {"revoked_tokens": revoked, "status": local_agents.STATUS_UNLINKED}


# ── Admin side: every Mac, and the off switch for one ─────────────────────────


@admin_router.get("")
async def admin_list_local_agents(
    limit: int = Query(500, ge=1, le=2000),
    offset: int = Query(0, ge=0),
    admin: User = Depends(require_admin),
):
    """Local agents of every account, newest first; deleted ones are left
    out. ``today_credits`` is the device's rated charges of the UTC day."""
    async with db_session.get_session() as db:
        scope = (
            Agent.runtime_kind == local_agents.LOCAL_RUNTIME_KIND,
            Agent.deleted_at.is_(None),
        )
        total = (await db.execute(select(func.count(Agent.id)).where(*scope))).scalar_one()
        rows = (await db.execute(
            select(Agent, Account.slug)
            .join(Account, Account.id == Agent.account_id)
            .where(*scope)
            .order_by(Agent.created_at.desc(), Agent.id)
            .limit(limit).offset(offset)
        )).all()
        ids = [agent.id for agent, _ in rows]
        last_used = await _last_used_by_agent(db, ids)
        today = await usage_svc.charged_credits_by_agent(db, ids, usage_svc.day_start(_now()))
        agents = [
            {
                "id": str(agent.id),
                "account_id": str(agent.account_id),
                "account_slug": account_slug,
                "name": agent.name,
                "status": agent.status,
                "label": _local_meta(agent).get("label"),
                "last_used_at": local_agents.iso_utc(last_used.get(agent.id)),
                "today_credits": today.get(agent.id, 0),
                "live_tokens": len(await gateway_tokens.list_live_tokens(db, agent.id)),
            }
            for agent, account_slug in rows
        ]
    return {"agents": agents, "total": int(total)}


@admin_router.post("/{agent_id}/revoke")
async def admin_revoke_local_agent(
    agent_id: str,
    request: Request,
    admin: User = Depends(require_admin),
):
    """Disconnect one Mac of any account: the same effects as the device
    unlinking itself. Audited. 404 for an agent that is not a local agent."""
    ip = _client_ip(request)
    try:
        wanted = uuid.UUID(agent_id)
    except ValueError:
        raise _refusal(404, "not_found", "No such local agent.") from None
    async with db_session.get_session() as db:
        agent = (await db.execute(
            select(Agent).where(
                Agent.id == wanted,
                Agent.runtime_kind == local_agents.LOCAL_RUNTIME_KIND,
            ).with_for_update()
        )).scalar_one_or_none()
        if agent is None:
            raise _refusal(404, "not_found", "No such local agent.")
        before = agent.status
        try:
            revoked = await local_agents.unlink_agent(db, agent, now=_now())
            await _audit(
                db, action="local_agents.revoked", actor=admin, actor_ip=ip,
                target=str(agent.id), account_id=agent.account_id,
                metadata={"revoked_tokens": revoked},
                before_state={"status": before},
                after_state={"status": local_agents.STATUS_UNLINKED},
            )
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        revoked_id = agent.id
    local_agents.drop_agent_caches(revoked_id)
    log.info(
        "local agent revoked by admin %s: agent %s, %s token(s) revoked",
        admin.id, revoked_id, revoked,
    )
    return {"revoked_tokens": revoked, "status": local_agents.STATUS_UNLINKED}
