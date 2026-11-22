"""Agent-facing gateway discovery (plan 026.1).

One endpoint, authed by the machine's device token (lsv1-…), that returns the
inventory of gateway services for the calling agent — what it's *provisioned*
for (its virtual keys) and what's *available* to add. Secrets-free: never
returns a key value. Consumed by the luna vault (to project virtual keys) and by
the agent's self-service tools. See proposal `026.1-vault-virtual-keys.md`.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import select

from cloud.config import get_settings
from cloud.db import session as db_session
from cloud.db.models import Account, Agent, GatewayService, PluginCatalogEntry
from cloud.gateway import local_agents, local_limits
from cloud.gateway import tokens as token_svc
from cloud.gateway.catalog import effective_plugin_names
from cloud.gateway.keys import has_active_key
from cloud.gateway.policy import deny_reason
from cloud.gateway.registry import parse_auth_style

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agent/gateway", tags=["gateway-agent"])


def _bearer(authorization: str | None, x_token: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return x_token


class ConnectBody(BaseModel):
    slug: str


def _local_refusal(
    status_code: int, code: str, message: str, *, retry_after: int | None = None,
) -> HTTPException:
    """A refusal for a local agent, in the shape of /api/agent/local/*."""
    if retry_after is None:
        return HTTPException(status_code, detail={"code": code, "message": message})
    return HTTPException(
        status_code,
        detail={"code": code, "message": message, "retry_after": retry_after},
        headers={"Retry-After": str(retry_after)},
    )


async def _local_policy_or_none(db, agent: Agent) -> local_agents.LocalAgentPolicy | None:
    """None for a hosted agent, and nothing here runs for one. For a local
    agent (a Luna on a user's Mac): the policy in force, after the checks the
    proxy makes on every call, with the same codes, so that discovery never
    offers what the proxy would refuse: the feature switch and the linked row
    (401), the account (403), and the device routes' request bucket (429)."""
    if not local_agents.is_local(agent):
        return None
    policy = await local_agents.get_policy(db)
    if not policy.enabled:
        raise _local_refusal(
            status.HTTP_401_UNAUTHORIZED, "local_agents_disabled",
            "Luna on a Mac is not available right now.",
        )
    if agent.deleted_at is not None or agent.status != local_agents.STATUS_LINKED:
        raise _local_refusal(
            status.HTTP_401_UNAUTHORIZED, "agent_unlinked",
            "This Mac is no longer linked. Sign in again.",
        )
    account_status = (await db.execute(
        select(Account.status).where(Account.id == agent.account_id)
    )).scalar_one_or_none()
    if account_status != "active":
        raise _local_refusal(
            status.HTTP_403_FORBIDDEN, "account_unavailable", "This account is not available.",
        )
    wait = local_limits.check_device_routes(agent.id)
    if wait is not None:
        raise _local_refusal(
            status.HTTP_429_TOO_MANY_REQUESTS, "rate_limited",
            "This Mac is asking too often. Try again shortly.", retry_after=wait,
        )
    return policy


async def local_policy_for(agent: Agent) -> local_agents.LocalAgentPolicy | None:
    """For the other routers that take an agent token and stay open to a Luna
    on a user's Mac (error reports, feedback, the chat feed). None for a
    hosted agent, with no query. For a local agent: the policy, after the
    checks and the request count of ``_local_policy_or_none``, which raises
    the refusal itself."""
    if not local_agents.is_local(agent):
        return None
    async with db_session.get_session() as db:
        return await _local_policy_or_none(db, agent)


@router.get("/services")
async def discover_services(
    request: Request,
    authorization: str | None = Header(default=None),
    x_luna_gateway_token: str | None = Header(default=None),
):
    token = _bearer(authorization, x_luna_gateway_token)
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing device token")

    base = get_settings().base_url.rstrip("/")
    async with db_session.get_session() as db:
        agent_id = await token_svc.verify_token(db, token)
        if agent_id is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid device token")

        agent = (await db.execute(select(Agent).where(Agent.id == agent_id))).scalar_one_or_none()
        if not agent:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unknown agent")

        local_policy = await _local_policy_or_none(db, agent)
        if local_policy is None:
            # Effective plugins for this agent need the image's baked plugin_set.
            from cloud.api.gateway_env_delta import _agent_image_config
            image_config = await _agent_image_config(db, agent)
        else:
            # A Luna on a Mac runs no hosted image: nothing is baked for it.
            image_config = None
        plugin_names = effective_plugin_names(image_config, agent.config_overrides)

        services = (await db.execute(
            select(GatewayService).where(GatewayService.enabled.is_(True))
        )).scalars().all()
        svc_by_slug = {s.slug: s for s in services}

        catalog = (await db.execute(
            select(PluginCatalogEntry).where(
                PluginCatalogEntry.enabled.is_(True),
                PluginCatalogEntry.service_slug.isnot(None),
            )
        )).scalars().all()

        # slug → True when some plugin this agent runs binds it (its virtual keys).
        provisioned_slugs: set[str] = set()
        purpose_by_slug: dict[str, str] = {}
        advertised: set[str] = set()
        for entry in catalog:
            slug = entry.service_slug
            if slug not in svc_by_slug:
                continue
            advertised.add(slug)
            if entry.category and slug not in purpose_by_slug:
                purpose_by_slug[slug] = entry.category
            if entry.plugin_name.strip().lower() in plugin_names:
                provisioned_slugs.add(slug)

        # LLM/base services provisioned by default are always-on virtual keys.
        for s in services:
            if s.provision_by_default:
                advertised.add(s.slug)
                provisioned_slugs.add(s.slug)

        # Agent-initiated connections (POST /connect → connect_gateway_key tool).
        # These bind a service to *this* agent without a plugin membership.
        for slug in (agent.config_overrides or {}).get("connected_services") or []:
            if slug in svc_by_slug:
                advertised.add(slug)
                provisioned_slugs.add(slug)

        if local_policy is not None:
            # Only what the proxy will serve for a Mac: a virtual key for any
            # other service would be refused there with a 403.
            advertised &= set(local_policy.allowed_services)

        out = []
        for slug in sorted(advertised):
            svc = svc_by_slug[slug]
            try:
                auth = parse_auth_style(svc.auth_style)
            except ValueError:
                auth = None
            has_key = await has_active_key(db, slug, agent_id)
            provisioned = slug in provisioned_slugs
            out.append({
                "slug": slug,
                "display_name": svc.display_name,
                "purpose": purpose_by_slug.get(slug, svc.display_name),
                "proxy_url": f"{base}/proxy/{slug}",
                "auth_header": auth.header if auth else None,
                "auth_scheme": auth.scheme if auth else None,
                "auth_location": auth.location if auth else "header",
                "provisioned": provisioned,
                "has_key": has_key,
                "status": "active" if (provisioned and has_key) else "available",
            })
    return out


@router.post("/connect")
async def connect_service(
    body: ConnectBody,
    authorization: str | None = Header(default=None),
    x_luna_gateway_token: str | None = Header(default=None),
):
    """Bind a gateway service to the calling agent (plan 026.1).

    Backs Luna's ``connect_gateway_key`` tool. Marks the service ``provisioned``
    for this agent so the next discovery surfaces its virtual key — no machine
    restart needed (the single gateway pair + device token already on the box do
    the routing). Honours the per-agent allow/deny policy. Secrets-free.
    """
    token = _bearer(authorization, x_luna_gateway_token)
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing device token")

    slug = body.slug.strip()
    if not slug:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Missing slug")

    async with db_session.get_session() as db:
        agent_id = await token_svc.verify_token(db, token)
        if agent_id is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid device token")
        agent = (await db.execute(select(Agent).where(Agent.id == agent_id))).scalar_one_or_none()
        if not agent:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unknown agent")

        local_policy = await _local_policy_or_none(db, agent)
        if local_policy is not None and slug not in local_policy.allowed_services:
            # Before the lookup: a Mac learns nothing about services outside its list.
            raise _local_refusal(
                status.HTTP_403_FORBIDDEN, "local_service_not_allowed",
                f"Service '{slug}' is not available for a Luna running on a Mac.",
            )

        svc = (await db.execute(
            select(GatewayService).where(
                GatewayService.slug == slug, GatewayService.enabled.is_(True)
            )
        )).scalar_one_or_none()
        if not svc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Unknown service '{slug}'")

        reason = await deny_reason(db, agent_id, slug)
        if reason:
            raise HTTPException(status.HTTP_403_FORBIDDEN, reason)

        overrides = dict(agent.config_overrides or {})
        connected = list(overrides.get("connected_services") or [])
        if slug not in connected:
            connected.append(slug)
            overrides["connected_services"] = connected
            agent.config_overrides = overrides  # reassign so JSONB persists the change
            await db.commit()

        has_key = await has_active_key(db, slug, agent_id)
        return {
            "connected": has_key,
            "provisioned": True,
            "slug": slug,
            "display_name": svc.display_name,
            "has_key": has_key,
            "status": "active" if has_key else "available",
        }
