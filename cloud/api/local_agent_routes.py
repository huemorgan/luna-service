"""Local agents (a Luna running on a user's own Mac): HTTP API.

Admin side: read and change the policy that governs local agents. The policy
is one ``app_settings`` row; see ``cloud/gateway/local_agents.py`` for the keys,
their defaults and their bounds. The feature is off until an admin sets
``enabled`` to true here.

Device side: ``POST /api/local-agents/link`` ends a sign-in from the Luna for
Mac app. It takes the one-time hand-off code the browser brought back to the
app (``/auth/login?client=mac``) plus the PKCE verifier, creates or re-links
the device's agent row and returns the device's gateway token, once, together
with the configuration a local Luna needs. It never returns a session token
and never a real provider key.
"""

from __future__ import annotations

import hmac
import logging
import unicodedata
import uuid
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from cloud import config as cloud_config
from cloud.api import auth_routes
from cloud.api.admin_routes import _audit, _client_ip
from cloud.api.agent_routes import _make_slug, random_agent_color
from cloud.auth.deps import enforce_same_origin, require_admin
from cloud.billing import grants as billing_grants
from cloud.billing import hosting as billing_hosting
from cloud.billing import ledger, rating
from cloud.billing.models import AgentCreditLimit
from cloud.billing.stripe_gateway import payments_enabled_for
from cloud.db import session as db_session
from cloud.db.models import Account, Agent, GatewayTenantToken, Membership, User
from cloud.gateway import local_agents
from cloud.gateway import policy as gateway_policy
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
    in; only link knows it, so only link passes it."""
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
    await ledger.lock_billing_account(db, account.id)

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
    created = agent is None

    meta = {
        "device_id": device_id,
        "label": body.label,
        "platform": body.platform,
        "os_version": body.os_version,
        "app_version": body.app_version,
        "arch": body.arch,
        "linked_at": local_agents.iso_utc(now),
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

        result = {
            "created": created,
            "agent": agent_object(agent),
            "account": account_object(account, user),
            "credential": credential_object(info, policy, raw=raw),
            "config": config,
            "billing": await billing_object(db, account.id, policy),
            "urls": urls_object(),
        }
        agent_id, token_id = agent.id, info.token_id

    gateway_policy.invalidate_policy_cache(agent_id)
    local_agents.invalidate_agent_kind_cache(agent_id)
    # Ids only: never the token, never an address.
    log.info(
        "local agent linked: agent %s account %s created=%s token %s",
        agent_id, account.id, created, token_id,
    )
    return result
