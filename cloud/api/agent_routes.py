"""Agent CRUD routes — list, create, start, stop, retry, destroy."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import re
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import select

from cloud.auth.deps import require_active_account
from cloud.config import get_settings
from cloud.db.models import Account, Agent, LunaImage, User
from cloud.db.session import get_session as get_db_session
from cloud.gateway import local_agents
from cloud.storage.r2 import list_prefix_stats, r2_configured

log = logging.getLogger(__name__)

METRICS_CACHE_TTL = timedelta(seconds=60)

# Region code → friendly name. Add more as we expand.
FLY_REGIONS = {
    "sjc": "San Jose",
    "iad": "Ashburn",
    "ord": "Chicago",
    "lhr": "London",
    "fra": "Frankfurt",
    "sin": "Singapore",
    "syd": "Sydney",
    "nrt": "Tokyo",
    "gru": "São Paulo",
    "ams": "Amsterdam",
}


def _make_slug(name: str, account_slug: str) -> str:
    """Generate a URL-safe slug from agent name, prefixed with account slug."""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "luna"
    return f"{account_slug}-{base}"


# Plan 038: vibrant card accent colors. New agents get a random one; agents
# with color=NULL fall back deterministically so existing cards stay stable.
AGENT_COLOR_PALETTE = [
    "#f59e0b",  # amber
    "#f97316",  # orange
    "#f43f5e",  # rose
    "#ec4899",  # pink
    "#d946ef",  # fuchsia
    "#8b5cf6",  # violet
    "#6366f1",  # indigo
    "#0ea5e9",  # sky
    "#06b6d4",  # cyan
    "#10b981",  # emerald
    "#84cc16",  # lime
    "#ef4444",  # red
]

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def random_agent_color() -> str:
    return random.choice(AGENT_COLOR_PALETTE)


def _fallback_color(agent_id: uuid.UUID) -> str:
    return AGENT_COLOR_PALETTE[int(agent_id.int) % len(AGENT_COLOR_PALETTE)]

router = APIRouter(prefix="/api/agents", tags=["agents"])


class CreateAgentRequest(BaseModel):
    name: str = "My Luna"


class UpdateAgentRequest(BaseModel):
    name: str | None = None
    color: str | None = None


def _parse_version(v: str | None) -> tuple[int, ...] | None:
    """'0.41.005' → (0, 41, 5). None when empty or no numeric parts."""
    if not v:
        return None
    parts = re.findall(r"\d+", v)
    return tuple(int(p) for p in parts) if parts else None


def _is_newer_version(candidate: str | None, current: str | None) -> bool:
    """True when ``candidate`` is strictly newer than ``current``.

    Falls back to plain inequality when either side can't be parsed (e.g. an
    agent whose image_version was never recorded) — matching the old behavior.
    """
    if not candidate:
        return False
    cand, cur = _parse_version(candidate), _parse_version(current)
    if cand is None or cur is None:
        return candidate != current
    return cand > cur


async def _main_image_version(db) -> str | None:
    """Version of the current main (default) built image — what a machine
    upgrades *to*. ``None`` when no main image is set."""
    img = (await db.execute(
        select(LunaImage).where(
            LunaImage.is_main == True,  # noqa: E712
            LunaImage.build_status == "built",
        )
    )).scalar_one_or_none()
    return img.version if img else None


def _agent_dict(a: Agent, latest_version: str | None = None) -> dict:
    return {
        "id": str(a.id),
        "name": a.name,
        "slug": a.slug,
        "color": a.color or _fallback_color(a.id),
        "status": a.status,
        "runtime_kind": a.runtime_kind,
        "internal_url": a.internal_url,
        "image_version": a.image_version,
        "latest_version": latest_version,
        "upgrade_available": bool(
            a.runtime_ref and _is_newer_version(latest_version, a.image_version)
        ),
        "error_message": a.error_message,
        "error_at": a.error_at.isoformat() if a.error_at else None,
        "created_at": a.created_at.isoformat(),
        "last_active_at": a.last_active_at.isoformat() if a.last_active_at else None,
    }


async def _tenant_request(
    agent: Agent,
    method: str,
    path: str,
    json_body: dict | None = None,
    *,
    user_email: str,
    timeout: float = 25.0,
    auth: str = "proxy",
) -> tuple[int | None, dict | None]:
    """Call the tenant's Luna over the trusted-proxy channel.

    Authenticates as the machine owner (proxy secret + user header). Wakes the
    machine on a connection failure and retries once. Returns
    ``(status_code, json | None)``; ``(None, None)`` when unreachable. Never
    raises — callers degrade gracefully.

    ``auth="jwt"``: agent core rejects proxy-secret-only auth for WRITE
    endpoints (`enforce_read_only_cookie`), so write callers must first
    exchange the proxy headers for an agent-issued JWT via
    ``POST /api/auth/proxy-login`` and send it as a Bearer token.
    """
    from cloud.api.proxy import _try_wake_agent
    from cloud.runtime.proxy_secret import derive_proxy_secret

    root_secret = os.environ.get("CLOUD_TRUSTED_PROXY_SECRET", "dev-proxy-secret")
    headers = {
        "x-luna-proxy-secret": derive_proxy_secret(root_secret, str(agent.id)),
        "x-luna-user": user_email,
        "content-type": "application/json",
    }
    if agent.runtime_ref:
        headers["fly-force-instance-id"] = agent.runtime_ref
    url = f"{(agent.internal_url or '').rstrip('/')}{path}"

    login_url = f"{(agent.internal_url or '').rstrip('/')}/api/auth/proxy-login"

    async def _send() -> tuple[int, dict | None]:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10)) as client:
            send_headers = headers
            if auth == "jwt":
                login = await client.post(login_url, headers=headers, json={})
                if login.status_code != 200:
                    return login.status_code, {"error": "proxy-login failed"}
                token = login.json().get("access_token")
                send_headers = {**headers, "authorization": f"Bearer {token}"}
            resp = await client.request(method, url, headers=send_headers, json=json_body)
            try:
                data = resp.json()
            except Exception:  # noqa: BLE001
                data = None
            return resp.status_code, data

    try:
        return await _send()
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout):
        if await _try_wake_agent(agent):
            try:
                return await _send()
            except Exception:  # noqa: BLE001
                return None, None
        return None, None
    except Exception:  # noqa: BLE001
        return None, None


@router.get("")
async def list_agents(
    include_local: bool = False,
    auth: tuple[User, Account] = Depends(require_active_account),
):
    """The account's hosted Lunas. A Luna on a user's Mac is left out unless
    the caller asks with ``?include_local=1``: clients written before local
    agents existed treat every row as a machine they can open and start."""
    _, account = auth
    conditions = [Agent.account_id == account.id, Agent.deleted_at.is_(None)]
    if not include_local:
        conditions.append(local_agents.hosted_only())
    async with get_db_session() as db:
        agents = (await db.execute(
            select(Agent).where(*conditions).order_by(Agent.created_at)
        )).scalars().all()
        latest = await _main_image_version(db)

    return [_agent_dict(a, latest) for a in agents]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_agent(
    body: CreateAgentRequest,
    auth: tuple[User, Account] = Depends(require_active_account),
):
    user, account = auth

    name = body.name.strip() or "My Luna"
    base_slug = _make_slug(name, account.slug)

    from cloud.billing import grants as billing_grants
    from cloud.billing import hosting as billing_hosting

    async with get_db_session() as db:
        # 039/010: effective mode is per account — the global
        # CLOUD_BILLING_MODE escalated by the account's enforcement override.
        effective_mode = await billing_hosting.effective_mode_for(db, account.id)
        billing_on = effective_mode != "off"
        enforce = effective_mode == "enforce"

        # 039/005: creation is transactional and durable. The billing-account
        # row lock serializes concurrent creates, so the trial active-Luna cap
        # and the hosting authorization can't be raced past.
        config: dict | None = None
        billing_acct = None
        if billing_on:
            try:
                from cloud.billing.ledger import lock_billing_account
                billing_acct = await lock_billing_account(db, account.id)
                config = await billing_grants.account_config(db, account.id)
            except Exception as exc:  # noqa: BLE001 — unseeded billing: create without it
                log.warning("Billing unavailable for create_agent on %s: %s", account.id, exc)
                config = None

        # 057: a per-account override beats the trial default and applies
        # regardless of trial status. NULL falls through to the trial cap.
        cap: int | None = None
        if billing_acct is not None and billing_acct.active_luna_cap_override is not None:
            cap = billing_acct.active_luna_cap_override
        elif config is not None and await billing_grants.is_trial_account(db, account.id):
            cap = billing_grants.active_luna_cap(config)
        if cap is not None:
            # The cap is on hosted Lunas. A Luna on a user's Mac has its own
            # cap (local_agents policy) and does not use up this one.
            active = (await db.execute(
                select(Agent).where(
                    Agent.account_id == account.id,
                    Agent.deleted_at.is_(None),
                    local_agents.hosted_only(),
                )
            )).scalars().all()
            if len(active) >= cap:
                if enforce:
                    raise HTTPException(
                        status.HTTP_402_PAYMENT_REQUIRED,
                        {"code": "active_luna_limit",
                         "message": f"Your plan includes {cap} active Luna."
                                    " Delete one or upgrade to add more."},
                    )
                log.info("would_block active_luna_limit for account %s "
                         "(billing mode %s)", account.id, effective_mode)

        slug = base_slug
        suffix = 1
        while (await db.execute(select(Agent).where(Agent.slug == slug))).scalar_one_or_none():
            suffix += 1
            slug = f"{base_slug}-{suffix}"

        agent = Agent(
            account_id=account.id,
            creator_id=user.id,
            name=name,
            slug=slug,
            status="provisioning",
            color=random_agent_color(),
        )
        db.add(agent)
        await db.flush()

        if config is not None:
            if await billing_grants.is_trial_account(db, account.id):
                await billing_grants.apply_trial_agent_limits(db, agent.id, config)
            try:
                await billing_hosting.start_hosting(
                    db, agent_id=agent.id, account_id=account.id
                )
            except billing_hosting.HostingError as exc:
                # Enforce mode: hosting must be paid before anything is
                # provisioned. Rollback discards the agent row.
                raise HTTPException(
                    status.HTTP_402_PAYMENT_REQUIRED,
                    {"code": exc.code, "message": str(exc)},
                )

        await db.commit()
        await db.refresh(agent)
        agent_id = str(agent.id)
        result = _agent_dict(agent)

    if config is None:
        # Billing off/unseeded: legacy fire-and-forget provisioning.
        from cloud.provisioning.workflow import provision_luna_for_account
        asyncio.create_task(provision_luna_for_account(str(account.id), agent_id=agent_id))

    return result


@router.get("/{agent_id}")
async def get_agent(
    agent_id: str,
    auth: tuple[User, Account] = Depends(require_active_account),
):
    _, account = auth
    async with get_db_session() as db:
        agent = (await db.execute(
            select(Agent).where(
                Agent.id == uuid.UUID(agent_id),
                Agent.account_id == account.id,
                Agent.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        latest = await _main_image_version(db) if agent else None

    if not agent:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
    return _agent_dict(agent, latest)


@router.patch("/{agent_id}")
async def update_agent(
    agent_id: str,
    body: UpdateAgentRequest,
    auth: tuple[User, Account] = Depends(require_active_account),
):
    """Update display fields — name and/or card color. Slug, routing and storage stay stable."""
    _, account = auth
    if body.name is None and body.color is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Nothing to update")

    name = body.name.strip() if body.name is not None else None
    if body.name is not None:
        if not name:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Name cannot be empty")
        if len(name) > 100:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Name too long (max 100 characters)")
    if body.color is not None and not _HEX_COLOR_RE.match(body.color):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Color must be #RRGGBB")

    async with get_db_session() as db:
        agent = (await db.execute(
            select(Agent).where(
                Agent.id == uuid.UUID(agent_id),
                Agent.account_id == account.id,
                Agent.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if not agent:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
        if name is not None:
            agent.name = name
        if body.color is not None:
            agent.color = body.color.lower()
        await db.commit()
        await db.refresh(agent)
        return _agent_dict(agent, await _main_image_version(db))


@router.post("/{agent_id}/start")
async def start_agent(
    agent_id: str,
    auth: tuple[User, Account] = Depends(require_active_account),
):
    _, account = auth
    async with get_db_session() as db:
        agent = (await db.execute(
            select(Agent).where(
                Agent.id == uuid.UUID(agent_id),
                Agent.account_id == account.id,
                Agent.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if not agent:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
        local_agents.refuse_if_local(agent, "Starting a machine")
        latest = await _main_image_version(db)
        if agent.status == "running":
            return _agent_dict(agent, latest)
        if not agent.runtime_ref:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Agent has no runtime to start")

        # 039/005: the hosting-state guard. A payment_due Luna restarts only
        # once the balance covers a fresh month (charged right here).
        from cloud.billing import hosting as billing_hosting
        if await billing_hosting.hosting_blocked(db, agent.id):
            if not await billing_hosting.try_recover_payment_due(db, agent):
                raise HTTPException(
                    status.HTTP_402_PAYMENT_REQUIRED,
                    {"code": "hosting_payment_due",
                     "message": "Hosting payment is due for this Luna. "
                                "Add credits to restart it."},
                )

        from cloud.provisioning.workflow import _get_runtime
        from cloud.runtime.base import RuntimeHandle
        runtime = _get_runtime()
        handle = RuntimeHandle(agent.runtime_kind or "fly-machine", agent.runtime_ref, agent.internal_url or "")
        try:
            await runtime.start(handle) if hasattr(runtime, 'start') else None
            agent.status = "running"
            agent.error_message = None
        except Exception as e:
            agent.status = "error"
            agent.error_message = str(e)
            agent.error_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(agent)
        return _agent_dict(agent, latest)


@router.post("/{agent_id}/stop")
async def stop_agent(
    agent_id: str,
    auth: tuple[User, Account] = Depends(require_active_account),
):
    _, account = auth
    async with get_db_session() as db:
        agent = (await db.execute(
            select(Agent).where(
                Agent.id == uuid.UUID(agent_id),
                Agent.account_id == account.id,
                Agent.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if not agent:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
        local_agents.refuse_if_local(agent, "Stopping a machine")
        latest = await _main_image_version(db)
        if agent.status == "stopped":
            return _agent_dict(agent, latest)
        if not agent.runtime_ref:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Agent has no runtime to stop")

        from cloud.provisioning.workflow import _get_runtime
        from cloud.runtime.base import RuntimeHandle
        runtime = _get_runtime()
        handle = RuntimeHandle(agent.runtime_kind or "fly-machine", agent.runtime_ref, agent.internal_url or "")
        try:
            await runtime.stop(handle)
            agent.status = "stopped"
        except Exception as e:
            agent.status = "error"
            agent.error_message = str(e)
            agent.error_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(agent)
        return _agent_dict(agent, latest)


@router.post("/{agent_id}/retry")
async def retry_agent(
    agent_id: str,
    auth: tuple[User, Account] = Depends(require_active_account),
):
    _, account = auth
    async with get_db_session() as db:
        agent = (await db.execute(
            select(Agent).where(
                Agent.id == uuid.UUID(agent_id),
                Agent.account_id == account.id,
                Agent.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if not agent:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
        # Before anything is written: a retry would mark the row
        # "provisioning" and start building a machine for it.
        local_agents.refuse_if_local(agent, "Retrying provisioning")

        agent.status = "provisioning"
        agent.error_message = None
        agent.error_at = None
        # 039/005: when a durable hosting period exists, retry means requeue
        # its provisioning job; the outbox worker picks it up within one poll.
        from cloud.billing import hosting as billing_hosting
        durable = await billing_hosting.retry_provisioning(db, agent.id)
        await db.commit()
        await db.refresh(agent)
        result = _agent_dict(agent, await _main_image_version(db))

    if not durable:
        from cloud.provisioning.workflow import provision_luna_for_account
        asyncio.create_task(provision_luna_for_account(str(account.id), agent_id=agent_id))
    return result


@router.get("/{agent_id}/upgrade-check")
async def upgrade_check(
    agent_id: str,
    auth: tuple[User, Account] = Depends(require_active_account),
):
    """Pre-flight an upgrade: what's new + how the target image treats the
    machine's installed plugins (consumes Luna 0.17.002+ /api/plugins/upgrade-check).

    Always 200. ``upgradable:false`` when nothing to do. When the machine can't be
    pre-checked (asleep, unreachable, or on a pre-0.17 image), ``compat:"unavailable"``
    with release notes still shown so the user can upgrade with eyes open.
    """
    user, account = auth
    async with get_db_session() as db:
        agent = (await db.execute(
            select(Agent).where(
                Agent.id == uuid.UUID(agent_id),
                Agent.account_id == account.id,
                Agent.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if not agent:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
        local_agents.refuse_if_local(agent, "Upgrading a machine")
        target = (await db.execute(
            select(LunaImage).where(
                LunaImage.is_main == True,  # noqa: E712
                LunaImage.build_status == "built",
            )
        )).scalar_one_or_none()

    if not target:
        return {"upgradable": False, "reason": "No newer image is available."}
    if not agent.runtime_ref:
        return {"upgradable": False, "reason": "This machine isn't provisioned yet."}
    if agent.image_version == target.version:
        return {"upgradable": False, "reason": "Already on the latest version."}
    if not _is_newer_version(target.version, agent.image_version):
        return {"upgradable": False,
                "reason": "This machine is on a newer version than the main image."}

    base = {
        "upgradable": True,
        "current_version": agent.image_version,
        "target_version": target.version,
        "release_notes": target.release_notes,
    }
    if target.sdk_major is None or target.sdk_min_major is None:
        return {**base, "compat": "unavailable",
                "reason": "The target image didn't record compatibility data."}

    code, data = await _tenant_request(
        agent, "POST", "/api/plugins/upgrade-check",
        {
            "luna_version": target.version,
            "sdk_major": target.sdk_major,
            "sdk_min_major": target.sdk_min_major,
        },
        user_email=user.email,
    )
    if code == 200 and isinstance(data, dict):
        return {
            **base,
            "compat": "ok",
            "verdict": data.get("verdict"),
            "summary": data.get("summary"),
            "plugins": data.get("plugins", []),
        }
    if code == 404:
        return {**base, "compat": "unavailable",
                "reason": "This machine is on an older Luna that can't pre-check compatibility."}
    return {**base, "compat": "unavailable",
            "reason": "Couldn't reach the machine to check compatibility."}


class UpgradeRequest(BaseModel):
    mode: str = "upgrade_only"  # "upgrade_only" | "update_plugins_then_upgrade"


@router.post("/{agent_id}/upgrade")
async def upgrade_agent(
    agent_id: str,
    request: Request,
    auth: tuple[User, Account] = Depends(require_active_account),
):
    """Upgrade this machine to the current main image (the latest version).

    User-facing counterpart of the admin per-machine image update — always
    targets the main image, scoped to the caller's account. With
    ``mode="update_plugins_then_upgrade"`` the machine's ``needs_upgrade`` plugins
    are bumped to a target-compatible version *before* the image swap.
    """
    user, account = auth
    try:
        body = UpgradeRequest(**(await request.json()))
    except Exception:  # noqa: BLE001 — empty/invalid body → defaults
        body = UpgradeRequest()

    async with get_db_session() as db:
        agent = (await db.execute(
            select(Agent).where(
                Agent.id == uuid.UUID(agent_id),
                Agent.account_id == account.id,
                Agent.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if not agent:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
        local_agents.refuse_if_local(agent, "Upgrading a machine")
        if not agent.runtime_ref:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Agent has no machine to upgrade")

        target = (await db.execute(
            select(LunaImage).where(
                LunaImage.is_main == True,  # noqa: E712
                LunaImage.build_status == "built",
            )
        )).scalar_one_or_none()
        if not target:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "No image available to upgrade to")
        if agent.image_version == target.version:
            return _agent_dict(agent, target.version)
        runtime_ref = agent.runtime_ref
        target_tag = target.registry_tag
        target_version = target.version
        target_sdk_major = target.sdk_major
        target_sdk_min_major = target.sdk_min_major

    plugin_results: list[dict] = []
    if body.mode == "update_plugins_then_upgrade" and target_sdk_major is not None:
        code, data = await _tenant_request(
            agent, "POST", "/api/plugins/upgrade-check",
            {"luna_version": target_version, "sdk_major": target_sdk_major,
             "sdk_min_major": target_sdk_min_major},
            user_email=user.email,
        )
        plugins = (data or {}).get("plugins", []) if code == 200 else []
        for p in plugins:
            if p.get("status") != "needs_upgrade":
                continue
            name = p.get("name")
            mp_url = p.get("marketplace_url")
            if not mp_url:
                plugin_results.append({"name": name, "ok": False,
                                       "error": "marketplace_url unknown"})
                continue
            ucode, _ = await _tenant_request(
                agent, "POST", "/api/p/plugin-marketplace/upgrade",
                {"marketplace_url": mp_url, "name": name, "version": p.get("upgrade_to")},
                user_email=user.email,
            )
            plugin_results.append({"name": name, "ok": ucode == 200,
                                   "to": p.get("upgrade_to")})

    if not os.environ.get("FLY_API_TOKEN"):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Fly API not configured")

    from cloud.runtime.fly_machines import FlyMachinesRuntime
    fly = FlyMachinesRuntime()
    try:
        await fly.update_machine_image(runtime_ref, target_tag)
    except Exception as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Failed to upgrade machine: {e}")

    async with get_db_session() as db:
        agent = (await db.execute(
            select(Agent).where(Agent.id == uuid.UUID(agent_id))
        )).scalar_one()
        agent.image_version = target_version
        await db.commit()
        await db.refresh(agent)
        result = _agent_dict(agent, target_version)
    if plugin_results:
        result["plugin_results"] = plugin_results
    return result


@router.delete("/{agent_id}")
async def destroy_agent(
    agent_id: str,
    auth: tuple[User, Account] = Depends(require_active_account),
):
    _, account = auth
    async with get_db_session() as db:
        agent = (await db.execute(
            select(Agent).where(
                Agent.id == uuid.UUID(agent_id),
                Agent.account_id == account.id,
                Agent.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if not agent:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")

        # 039/005: agents are tombstones, never hard-deleted — billing rows
        # (ledger, holds, hosting periods) keep their attribution forever.
        # Runtime/volume cleanup is durable outbox work; the hosting charge
        # for the current period stands (no partial-month refund).
        from cloud.billing import hosting as billing_hosting
        from cloud.billing.worker import enqueue as billing_enqueue

        is_local = local_agents.is_local(agent)
        agent.deleted_at = datetime.now(timezone.utc)
        if is_local:
            # A Luna on a user's Mac has no machine to tear down, and its
            # token is on a computer we do not control: revoke every token in
            # the same transaction as the tombstone, not later in the queued
            # job. This also ends its hosting period and leaves the status at
            # "unlinked" (a local agent is never "stopped").
            await local_agents.unlink_agent(db, agent)
        else:
            agent.status = "stopped"
            await billing_hosting.end_hosting_for_agent(db, agent.id)
        await billing_enqueue(
            db,
            job_type=billing_hosting.TEARDOWN_JOB,
            payload={"agent_id": str(agent.id)},
            dedupe_key=f"teardown:{agent.id}",
        )
        await db.commit()
        deleted_id = agent.id

    if is_local:
        local_agents.drop_agent_caches(deleted_id)
    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────────────
# Detail endpoint (phase 006 — agent detail page)
# ─────────────────────────────────────────────────────────────────────────────


def _fly_event_ts(events: list[dict], event_type: str) -> str | None:
    """Find the most recent Fly event of a given type and return its ISO ts."""
    for ev in events or []:
        if ev.get("type") == event_type or ev.get("status") == event_type:
            ts = ev.get("timestamp")
            if isinstance(ts, (int, float)):
                # Fly returns ms since epoch
                return datetime.fromtimestamp(ts / 1000, tz=timezone.utc).isoformat()
            if isinstance(ts, str):
                return ts
    return None


async def _refresh_metrics(agent: Agent) -> dict:
    """Pull live Fly + R2 stats. Always returns a dict; never raises."""
    compute: dict = {"kind": agent.runtime_kind, "machine_id": agent.runtime_ref}
    storage_r2: dict = {"prefix": f"tenant/{agent.slug}/" if agent.slug else None}
    storage_files: dict | None = None

    # Fly machine describe — always construct a Fly client directly so we get
    # live data even when the deployment uses docker-local for *provisioning*
    # (e.g. an old agent record still pointing at a Fly machine).
    if agent.runtime_kind == "fly-machine" and agent.runtime_ref and os.environ.get("FLY_API_TOKEN"):
        try:
            from cloud.runtime.fly_machines import FlyMachinesRuntime
            fly = FlyMachinesRuntime()
            machine = await fly.describe(agent.runtime_ref)
            if machine is None:
                compute["state"] = "not_found"
                compute["error"] = "Machine not found on Fly"
            else:
                cfg = machine.get("config") or {}
                guest = cfg.get("guest") or {}
                compute.update({
                    "app": os.environ.get("FLY_APP", "luna-agents"),
                    "region": machine.get("region"),
                    "image": cfg.get("image"),
                    "size": {
                        "cpu_kind": guest.get("cpu_kind"),
                        "cpus": guest.get("cpus"),
                        "memory_mb": guest.get("memory_mb"),
                    },
                    "state": machine.get("state"),
                    "created_at": machine.get("created_at"),
                    "last_started_at": _fly_event_ts(machine.get("events") or [], "start"),
                })
                # Plan 025.5: live persistent-volume usage (durable files health).
                mounts = cfg.get("mounts") or []
                workspace = next((m for m in mounts if m.get("path") == "/workspace"), None)
                if workspace and machine.get("state") == "started":
                    usage = await fly.volume_usage(agent.runtime_ref)
                    storage_files = {
                        "backend": "fly",
                        "durable": True,
                        "location": "/workspace/files",
                        **(usage or {}),
                    }
        except Exception as exc:
            log.warning("Fly describe error for agent %s: %s", agent.id, exc)
            compute["state"] = "error"
            compute["error"] = str(exc)

    # R2 prefix stats
    if agent.slug:
        try:
            stats = await list_prefix_stats(f"tenant/{agent.slug}/")
            storage_r2.update(stats)
        except Exception as exc:
            log.warning("R2 stats error for agent %s: %s", agent.id, exc)
            storage_r2.update({"object_count": 0, "size_bytes": 0, "configured": False})
    else:
        storage_r2.update({"object_count": 0, "size_bytes": 0, "configured": r2_configured()})

    return {"compute": compute, "storage_r2": storage_r2, "storage_files": storage_files}


@router.get("/{agent_id}/details")
async def get_agent_details(
    agent_id: str,
    auth: tuple[User, Account] = Depends(require_active_account),
):
    """Detail-page payload: identity + routing + storage + live Fly compute.

    Fly + R2 lookups are cached on the agent row for METRICS_CACHE_TTL so the
    detail page is cheap to reload. Pass ?refresh=1 to bypass the cache.
    """
    _, account = auth
    settings = get_settings()

    async with get_db_session() as db:
        agent = (await db.execute(
            select(Agent).where(
                Agent.id == uuid.UUID(agent_id),
                Agent.account_id == account.id,
                Agent.deleted_at.is_(None),
            )
        )).scalar_one_or_none()
        if not agent:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent not found")
        # The page is about a machine and its storage; a Luna on a Mac has
        # neither, and the refresh below would ask the object store about it.
        local_agents.refuse_if_local(agent, "The machine details page")

        creator = (await db.execute(
            select(User).where(User.id == agent.creator_id)
        )).scalar_one_or_none()

        now = datetime.now(timezone.utc)
        cache_fresh = (
            agent.cached_metrics is not None
            and agent.cached_metrics_at is not None
            and (now - agent.cached_metrics_at) < METRICS_CACHE_TTL
        )

        if cache_fresh:
            metrics = agent.cached_metrics or {}
            cached_at = agent.cached_metrics_at
        else:
            metrics = await _refresh_metrics(agent)
            agent.cached_metrics = metrics
            agent.cached_metrics_at = now
            await db.commit()
            await db.refresh(agent)
            cached_at = agent.cached_metrics_at

    compute = dict(metrics.get("compute") or {})
    if compute.get("region"):
        compute["region_label"] = FLY_REGIONS.get(compute["region"], compute["region"])

    image_tag = compute.get("image", "")
    if image_tag:
        async with get_db_session() as db:
            luna_img = (await db.execute(
                select(LunaImage).where(LunaImage.registry_tag == image_tag)
            )).scalar_one_or_none()
            if luna_img:
                compute["image_version"] = luna_img.version
                compute["image_cache_warmed_at"] = luna_img.cache_warmed_at.isoformat() if luna_img.cache_warmed_at else None

    public_url = f"{settings.base_url.rstrip('/')}/a/{agent.slug}/" if agent.slug else None

    tenant_db_host = (
        os.environ.get("CLOUD_TENANT_DB_HOST")
        or _host_from_url(settings.tenant_database_url or settings.database_url)
    )

    return {
        "agent": _agent_dict(agent),
        "account": {
            "id": str(account.id),
            "slug": account.slug,
            "name": account.name,
            "plan": account.plan,
        },
        "creator": {
            "email": creator.email if creator else None,
            "name": creator.name if creator else None,
        },
        "routing": {
            "public_url": public_url,
            "internal_url": agent.internal_url,
            "slug": agent.slug,
        },
        "storage": {
            "postgres": {
                "host": tenant_db_host,
                "schema": agent.db_schema or (f"luna_user_{agent.slug.replace('-', '_')}" if agent.slug else None),
            },
            "r2": metrics.get("storage_r2") or {
                "prefix": f"tenant/{agent.slug}/" if agent.slug else None,
                "object_count": 0,
                "size_bytes": 0,
                "configured": r2_configured(),
            },
            "volume": {
                "mount": "/workspace",
                "volume_id": agent.volume_id,
                "region": agent.volume_region,
                "size_gb": agent.volume_size_gb,
                "durable": bool(agent.volume_id),
                "files": metrics.get("storage_files"),
            },
            "vault_key_ref": agent.vault_key_ref,
        },
        "compute": compute,
        "metrics_cached_at": cached_at.isoformat() if cached_at else None,
        "coming_soon": {
            "activity": [
                {"key": "messages_this_month", "label": "Messages this month", "phase": "008"},
                {"key": "tool_calls", "label": "Tool calls", "phase": "008"},
                {"key": "active_hours_per_day", "label": "Active hours / day", "phase": "008"},
            ],
            "spend": [
                {"key": "llm_cost", "label": "LLM cost this month", "phase": "008"},
                {"key": "compute_cost", "label": "Compute cost (Fly)", "phase": "008"},
                {"key": "storage_cost", "label": "Storage cost", "phase": "008"},
                {"key": "cost_per_plugin", "label": "Cost per plugin", "phase": "008"},
                {"key": "cost_cap", "label": "Cost cap", "phase": "009"},
            ],
        },
    }


def _host_from_url(url: str) -> str | None:
    """Extract host from a SQLAlchemy/Postgres URL for display."""
    if not url:
        return None
    try:
        from urllib.parse import urlparse
        # SQLAlchemy URLs may have a driver prefix like postgresql+asyncpg://
        u = urlparse(url.replace("+asyncpg", "").replace("+psycopg", ""))
        return u.hostname
    except Exception:
        return None
