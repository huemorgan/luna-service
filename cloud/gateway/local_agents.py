"""Local agents: a Luna running inside the Luna for Mac app on a user's own machine.

A local agent has no Fly machine. It signs in with the user's account, receives
a per-device gateway token and spends the account's credits through the same
proxy and the same ledger as a hosted Luna. This module owns:

- the policy, stored in ``app_settings["local_agents"]``: code defaults, bounds
  and a 30 s cache. ``enabled`` defaults to False, so shipping this code changes
  nothing until the owner turns the feature on, and turning it off again is the
  kill switch;
- small helpers shared by the routes: ``is_local``, ``agent_kind_cached``,
  ``refuse_if_local``, ``iso_utc``;
- ``unlink_agent``, the one way a local agent loses its access;
- ``build_local_bundle``, the only producer of configuration for a local
  agent. It never returns a real provider key.

Everything here fails closed: a stored policy that does not validate switches
the feature off, it never falls back to something more permissive.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import HTTPException, status
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from cloud import config as cloud_config
from cloud.billing import hosting as billing_hosting
from cloud.db.models import Agent, AppSetting, GatewayService
from cloud.gateway import policy as gateway_policy
from cloud.gateway import tokens as gateway_tokens
from cloud.gateway.keys import has_active_key
from cloud.provisioning.image_defaults import resolved_default_config
from cloud.provisioning.model_catalog import (
    FAST_KIND,
    PRIMARY_KIND,
    _in_catalog,
    cached_system_catalog,
    resolve_default_heads,
    system_catalog,
)

log = logging.getLogger(__name__)

SETTINGS_KEY = "local_agents"

# agents.runtime_kind of a local agent, and the two statuses it can have.
LOCAL_RUNTIME_KIND = "local"
STATUS_LINKED = "linked"
STATUS_UNLINKED = "unlinked"

DEFAULT_ALLOWED_SERVICES = ("anthropic", "openai", "xai", "moonshot", "qwen", "openrouter")

MAX_ALLOWED_EMAILS = 200
MAX_ALLOWED_SERVICES = 100
MAX_CAP_OVERRIDES = 500

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_HEAD_RE = re.compile(r"^[a-z0-9][a-z0-9-]*:\S+$")

# Environment variable names a bundle may carry. The Mac app applies a bundle
# only when every name has this shape, so a service whose names do not fit is
# left out here rather than making the app reject the whole bundle.
_BASE_URL_ENV_RE = re.compile(r"^(LUNA_)?[A-Z0-9]+(_[A-Z0-9]+)*_BASE_URL$")
_KEY_ENV_RE = re.compile(r"^(LUNA_)?[A-Z0-9]+(_[A-Z0-9]+)*_API_KEY$")


# ── Policy ────────────────────────────────────────────────────────────────────


class LocalAgentPolicy(BaseModel):
    """Effective policy for local agents: code defaults overlaid by what the
    owner stored. Types are strict (``"3"`` is not 3, ``1`` is not true): a
    value that is not exactly what the key expects is refused, never guessed.
    Instances are immutable and shared through the cache."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Master switch and kill switch.
    enabled: StrictBool = False
    # When non-empty only these users may link. Lowercase.
    allowed_emails: tuple[str, ...] = ()
    # False refuses link for accounts that never bought credits.
    allow_trial_accounts: StrictBool = True
    # Cap on non-deleted local agents per account; separate from the hosted cap.
    max_per_account: StrictInt = Field(3, ge=1, le=50)
    # Per-account cap, {account_id: n}. 0 lets that account link nothing.
    cap_overrides: dict[str, int] = Field(default_factory=dict)
    hosting_fee: Literal["none", "standard"] = "none"
    # Credit limits written for a device on its first link. None = no limit.
    default_daily_limit_credits: StrictInt | None = Field(500, ge=1, le=1_000_000)
    trial_default_daily_limit_credits: StrictInt | None = Field(200, ge=1, le=1_000_000)
    default_monthly_limit_credits: StrictInt | None = Field(None, ge=1, le=10_000_000)
    # "enforce": every metered call of a local agent runs in enforce mode.
    # "account": follow the account's effective billing mode.
    enforcement: Literal["enforce", "account"] = "enforce"
    # Blocked when the posted balance is at or below minus this value.
    overdraft_floor_credits: StrictInt = Field(0, ge=0, le=2000)
    # False: "x-luna-context: direct" from a local agent is ignored.
    honor_direct_context: StrictBool = False
    # Only these services are proxied for a local agent and listed in its bundle.
    allowed_services: tuple[str, ...] = DEFAULT_ALLOWED_SERVICES
    monthly_request_cap: StrictInt | None = Field(20_000, ge=1, le=10_000_000)
    rate_limit_per_minute: StrictInt = Field(180, ge=1, le=6000)
    rate_limit_burst: StrictInt = Field(40, ge=1, le=1000)
    max_concurrent_requests: StrictInt = Field(8, ge=1, le=64)
    token_ttl_days: StrictInt = Field(90, ge=1, le=365)
    token_refresh_window_days: StrictInt = Field(30, ge=1, le=180)
    rotate_grace_seconds: StrictInt = Field(600, ge=0, le=3600)
    low_balance_credits: StrictInt = Field(200, ge=0, le=100_000)
    # Optional heads for local agents, "provider:model". None = resolve as usual.
    default_primary_model: str | None = None
    default_fast_model: str | None = None
    # Label sent in the bundle; the runtime shows it as "Included with ...".
    host_name: str = "Luna credits"
    accept_error_reports: StrictBool = True
    accept_feedback: StrictBool = True
    accept_chat_feed: StrictBool = False
    # Plan 085: reaching a Luna on a Mac from a phone or a browser, through the
    # tunnel service. Master switch and kill switch of that alone.
    remote_enabled: StrictBool = False
    # When non-empty only these users may connect a Mac to the tunnel or open
    # a Luna through it. Lowercase.
    remote_allowed_emails: tuple[str, ...] = ()
    # Open requests per Mac at one time.
    remote_max_streams: StrictInt = Field(32, ge=1, le=256)
    # How long a phone's approval on the Mac lasts without being used.
    remote_session_minutes: StrictInt = Field(720, ge=5, le=43_200)

    @field_validator("allowed_emails", "remote_allowed_emails", mode="before")
    @classmethod
    def _check_emails(cls, v: Any) -> Any:
        if not isinstance(v, (list, tuple)):
            raise ValueError("must be a list of email addresses")
        out: list[str] = []
        for item in v:
            email = item.strip().lower() if isinstance(item, str) else ""
            if not email or len(email) > 254 or not _EMAIL_RE.match(email):
                raise ValueError("every entry must be an email address")
            if email not in out:
                out.append(email)
        if len(out) > MAX_ALLOWED_EMAILS:
            raise ValueError(f"at most {MAX_ALLOWED_EMAILS} addresses")
        return tuple(out)

    @field_validator("allowed_services", mode="before")
    @classmethod
    def _check_services(cls, v: Any) -> Any:
        if not isinstance(v, (list, tuple)):
            raise ValueError("must be a list of service slugs")
        out: list[str] = []
        for item in v:
            if not isinstance(item, str) or len(item) > 64 or not _SLUG_RE.match(item):
                raise ValueError("every entry must be a service slug (a-z, 0-9, '-')")
            if item not in out:
                out.append(item)
        if len(out) > MAX_ALLOWED_SERVICES:
            raise ValueError(f"at most {MAX_ALLOWED_SERVICES} services")
        return tuple(out)

    @field_validator("cap_overrides", mode="before")
    @classmethod
    def _check_cap_overrides(cls, v: Any) -> Any:
        if not isinstance(v, dict):
            raise ValueError("must be an object of account id to cap")
        out: dict[str, int] = {}
        for key, cap in v.items():
            try:
                account_id = str(uuid.UUID(key)) if isinstance(key, str) else None
            except ValueError:
                account_id = None
            if account_id is None:
                raise ValueError("every key must be an account id (UUID)")
            if isinstance(cap, bool) or not isinstance(cap, int) or not 0 <= cap <= 50:
                raise ValueError("every cap must be a whole number from 0 to 50")
            out[account_id] = cap
        if len(out) > MAX_CAP_OVERRIDES:
            raise ValueError(f"at most {MAX_CAP_OVERRIDES} accounts")
        return out

    @field_validator("default_primary_model", "default_fast_model", mode="before")
    @classmethod
    def _check_head(cls, v: Any) -> Any:
        if v is None:
            return None
        if not isinstance(v, str) or len(v) > 200 or not _HEAD_RE.match(v):
            raise ValueError('must be null or "provider:model"')
        return v

    @field_validator("host_name", mode="before")
    @classmethod
    def _check_host_name(cls, v: Any) -> Any:
        if not isinstance(v, str):
            raise ValueError("must be text of 1 to 40 characters")
        name = v.strip()
        if not 1 <= len(name) <= 40 or not name.isprintable():
            raise ValueError("must be text of 1 to 40 characters")
        return name

    @model_validator(mode="after")
    def _check_refresh_window(self) -> "LocalAgentPolicy":
        if self.token_refresh_window_days >= self.token_ttl_days:
            raise ValueError("token_refresh_window_days must be less than token_ttl_days")
        return self

    def email_allowed(self, email: str | None) -> bool:
        """True when this user may link. An empty list allows everyone the
        other rules allow; a non-empty list allows only its members."""
        if not self.allowed_emails:
            return True
        return bool(email) and email.strip().lower() in self.allowed_emails

    def remote_email_allowed(self, email: str | None) -> bool:
        """The same rule as ``email_allowed``, for remote access (plan 085)."""
        if not self.remote_allowed_emails:
            return True
        return bool(email) and email.strip().lower() in self.remote_allowed_emails

    def cap_for(self, account_id: uuid.UUID | str) -> int:
        """Most local agents this account may hold."""
        return self.cap_overrides.get(str(account_id), self.max_per_account)

    def public_dict(self) -> dict:
        """JSON-ready form (lists, not tuples), keys in declaration order."""
        return self.model_dump(mode="json")


POLICY_KEYS = frozenset(LocalAgentPolicy.model_fields)

# Code defaults. ``enabled`` is False in them, so this is also the value used
# when the stored policy cannot be trusted.
DEFAULT_POLICY = LocalAgentPolicy()


class PolicyError(ValueError):
    """A policy update was refused. ``errors`` is a list of
    ``{"loc": [...], "msg": "...", "type": "..."}`` with no input values in it."""

    def __init__(self, errors: list[dict]):
        super().__init__("invalid local agents policy")
        self.errors = errors


def _public_errors(exc: ValidationError) -> list[dict]:
    return [
        {"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]}
        for e in exc.errors(include_input=False, include_url=False, include_context=False)
    ]


def effective_policy(stored: Any) -> LocalAgentPolicy:
    """Code defaults overlaid by the stored object.

    Fails closed. A stored key this code does not know (written by a newer
    version) is ignored: it cannot widen anything this code does. A stored
    value this code refuses switches the feature off (code defaults,
    ``enabled`` False) until an admin corrects it. Stored values are never
    logged; the allow list holds email addresses."""
    if stored is None or stored == {}:
        return DEFAULT_POLICY
    if not isinstance(stored, dict):
        log.error("local agents policy: stored value is not an object; the feature is off")
        return DEFAULT_POLICY
    unknown = sorted(k for k in stored if k not in POLICY_KEYS)
    if unknown:
        log.warning("local agents policy: ignoring unknown stored keys %s", unknown)
    try:
        return LocalAgentPolicy(**{k: v for k, v in stored.items() if k in POLICY_KEYS})
    except ValidationError as exc:
        bad = sorted({str(e["loc"][0]) if e["loc"] else "(policy)" for e in exc.errors()})
        log.error("local agents policy: stored value is invalid at %s; the feature is off", bad)
        return DEFAULT_POLICY


def merge_patch(stored: Any, patch: Any) -> tuple[LocalAgentPolicy, dict]:
    """Apply a partial update. Returns the new effective policy and the new
    stored object (only the keys that were ever set, normalised). Raises
    ``PolicyError`` for an unknown key or a value out of bounds; nothing is
    half-applied."""
    if not isinstance(patch, dict):
        raise PolicyError([{"loc": [], "msg": "Input should be an object", "type": "dict_type"}])
    unknown = sorted(str(k) for k in patch if k not in POLICY_KEYS)
    if unknown:
        raise PolicyError([
            {"loc": [k], "msg": "Unknown setting", "type": "extra_forbidden"} for k in unknown
        ])
    base = stored if isinstance(stored, dict) else {}
    merged = {**{k: v for k, v in base.items() if k in POLICY_KEYS}, **patch}
    try:
        policy = LocalAgentPolicy(**merged)
    except ValidationError as exc:
        raise PolicyError(_public_errors(exc)) from None
    dumped = policy.public_dict()
    return policy, {k: dumped[k] for k in dumped if k in merged}


def split_head(value: str | None) -> tuple[str, str] | None:
    """``"provider:model"`` → ``(provider, model)``; None stays None."""
    if not value:
        return None
    provider, _, model = value.partition(":")
    return provider, model


_HEAD_KINDS = (
    ("default_primary_model", "primary", PRIMARY_KIND),
    ("default_fast_model", "fast", FAST_KIND),
)


async def read_stored_policy(db: AsyncSession) -> tuple[Any, datetime | None]:
    """The stored object as it is in the database (``{}`` when never set) and
    when it was last written. Not cached."""
    row = (await db.execute(
        select(AppSetting).where(AppSetting.key == SETTINGS_KEY)
    )).scalar_one_or_none()
    if row is None:
        return {}, None
    return row.value, row.updated_at


async def update_stored_policy(db: AsyncSession, patch: Any) -> tuple[dict, dict, LocalAgentPolicy]:
    """Validate ``patch`` and store the result. Returns ``(before, after,
    effective)``. Raises ``PolicyError`` and writes nothing when the patch is
    refused. The caller commits and then calls ``invalidate_policy_cache``."""
    row = (await db.execute(
        select(AppSetting).where(AppSetting.key == SETTINGS_KEY).with_for_update()
    )).scalar_one_or_none()
    before = dict(row.value) if row is not None and isinstance(row.value, dict) else {}
    policy, after = merge_patch(before, patch)

    # A head must name a model the catalog offers for that purpose. Checked for
    # the keys in this update only: a head stored earlier whose model has since
    # left the catalog must not block unrelated changes (the bundle falls back
    # to the normal resolution for it).
    catalog = None
    errors: list[dict] = []
    for key, _role, kind in _HEAD_KINDS:
        head = split_head(getattr(policy, key)) if key in patch else None
        if head is None:
            continue
        if catalog is None:
            catalog = await system_catalog(db)
        if not _in_catalog(catalog, head[0], head[1], kind):
            errors.append({
                "loc": [key],
                "msg": f"Not in the model catalog as a {kind} model",
                "type": "value_error",
            })
    if errors:
        raise PolicyError(errors)

    if row is None:
        db.add(AppSetting(key=SETTINGS_KEY, value=after))
    else:
        row.value = after  # a new dict: JSONB is not tracked in place
    await db.flush()
    return before, after, policy


# ── Caches ────────────────────────────────────────────────────────────────────
# Both are per process. With more than one worker a change reaches the other
# workers when their entry expires, at most _TTL_SECONDS later.

_TTL_SECONDS = 30.0
_monotonic = time.monotonic  # one place for tests to move the clock
_policy_cache: tuple[float, LocalAgentPolicy] | None = None


async def get_policy(db: AsyncSession) -> LocalAgentPolicy:
    """The effective policy, cached for 30 s."""
    global _policy_cache
    now = _monotonic()
    hit = _policy_cache
    if hit is not None and hit[0] > now:
        return hit[1]
    stored, _ = await read_stored_policy(db)
    policy = effective_policy(stored)
    _policy_cache = (now + _TTL_SECONDS, policy)
    return policy


def invalidate_policy_cache() -> None:
    """Drop the cached policy (call after every write of the setting)."""
    global _policy_cache
    _policy_cache = None


@dataclass(frozen=True)
class AgentKind:
    """What the proxy needs to know about the agent behind a token."""

    is_local: bool
    status: str | None
    deleted: bool


_KIND_CACHE_MAX = 20_000
_kind_cache: dict[uuid.UUID, tuple[float, AgentKind]] = {}


async def agent_kind_cached(db: AsyncSession, agent_id: uuid.UUID) -> AgentKind:
    """Whether an agent is local, its status and whether it is deleted, cached
    for 30 s per agent. An agent that does not exist is reported as not local
    and deleted, and is not cached."""
    now = _monotonic()
    hit = _kind_cache.get(agent_id)
    if hit is not None and hit[0] > now:
        return hit[1]
    row = (await db.execute(
        select(Agent.runtime_kind, Agent.status, Agent.deleted_at).where(Agent.id == agent_id)
    )).one_or_none()
    if row is None:
        _kind_cache.pop(agent_id, None)
        return AgentKind(is_local=False, status=None, deleted=True)
    kind = AgentKind(
        is_local=row[0] == LOCAL_RUNTIME_KIND,
        status=row[1],
        deleted=row[2] is not None,
    )
    if len(_kind_cache) >= _KIND_CACHE_MAX:
        for key in [k for k, v in _kind_cache.items() if v[0] <= now]:
            del _kind_cache[key]
        if len(_kind_cache) >= _KIND_CACHE_MAX:
            _kind_cache.clear()
    _kind_cache[agent_id] = (now + _TTL_SECONDS, kind)
    return kind


def invalidate_agent_kind_cache(agent_id: uuid.UUID | None = None) -> None:
    """Call on link, unlink, revoke and delete of a local agent."""
    if agent_id is None:
        _kind_cache.clear()
    else:
        _kind_cache.pop(agent_id, None)


# ── Helpers ───────────────────────────────────────────────────────────────────


def is_local(agent: Any) -> bool:
    """True for an agent row that is a Luna on a user's own machine."""
    return getattr(agent, "runtime_kind", None) == LOCAL_RUNTIME_KIND


def hosted_only() -> Any:
    """SQL condition for "not a Luna on a user's own machine". A hosted row
    may have no ``runtime_kind`` yet (it is set when the machine exists), and
    ``!=`` alone would drop those rows."""
    return or_(Agent.runtime_kind.is_(None), Agent.runtime_kind != LOCAL_RUNTIME_KIND)


def refuse_if_local(agent: Any, feature: str) -> None:
    """Guard for hosted-only paths: 409 for a local agent, no-op otherwise."""
    if is_local(agent):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "not_available_for_local_agent",
                "message": f"{feature} is not available for a Luna running on a Mac.",
            },
        )


async def unlink_agent(db: AsyncSession, agent: Agent, *, now: datetime | None = None) -> int:
    """End a local agent's access, in the caller's transaction: revoke every
    token it has, mark the row unlinked and end its hosting period if it has
    one. The row, its limits and its usage history stay, so the same Mac can
    sign in again. Returns how many tokens were revoked.

    Unlink from the app, revoke from the dashboard or by an admin, and delete
    all go through here. Token checks are not cached, so from the caller's
    commit on no token of the agent is accepted anywhere. The caller commits
    and then calls ``drop_agent_caches``."""
    if not is_local(agent):
        raise ValueError("unlink_agent is for local agents only")
    revoked = await gateway_tokens.revoke_all_tokens(db, agent.id)
    agent.status = STATUS_UNLINKED
    await billing_hosting.end_hosting_for_agent(db, agent.id, now=now)
    await db.flush()
    return revoked


def drop_agent_caches(agent_id: uuid.UUID) -> None:
    """After a commit that linked, unlinked, revoked or deleted a local
    agent: forget what this process cached about it (its kind and status, and
    its gateway guardrail)."""
    gateway_policy.invalidate_policy_cache(agent_id)
    invalidate_agent_kind_cache(agent_id)


def iso_utc(dt: datetime | None) -> str | None:
    """``2026-11-22T10:00:00Z``. A naive value (SQLite in tests) is read as UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── Config bundle ─────────────────────────────────────────────────────────────


def _env_names(name: str, shape: re.Pattern[str]) -> list[str] | None:
    """The row's variable name plus its alias without the ``LUNA_`` prefix
    (the SDK-standard name). None when a name does not have the allowed shape."""
    names = [name]
    if name.startswith("LUNA_"):
        names.append(name.removeprefix("LUNA_"))
    if not all(shape.match(n) for n in names):
        return None
    return names


async def build_local_bundle(db: AsyncSession, agent: Agent, policy: LocalAgentPolicy) -> dict:
    """Configuration for a local agent: where the gateway is, which providers
    it may use through it, the model catalog and the default heads.

    It holds no secret. The device's token is returned next to the bundle by
    the caller, never inside it. This function deliberately does not use the
    hosted env builder (``provision_env.build_gateway_env``): that one copies
    real keys from the control plane's environment, from ``extra_env`` and from
    env-mode plugin bindings. Here only four plain columns of
    ``gateway_services`` are selected, the key pool is asked a yes/no question,
    and neither the process environment nor any decrypt function is touched.
    """
    base = cloud_config.get_settings().base_url.rstrip("/")
    allowed = set(policy.allowed_services)

    rows = (await db.execute(
        select(
            GatewayService.slug,
            GatewayService.display_name,
            GatewayService.luna_env_base_url_var,
            GatewayService.luna_env_key_var,
        ).where(GatewayService.enabled.is_(True)).order_by(GatewayService.slug)
    )).all()

    providers: list[dict] = []
    for slug, display_name, base_url_var, key_var in rows:
        if slug not in allowed:
            continue
        if not await has_active_key(db, slug, agent.id):
            continue
        base_url_env = _env_names(base_url_var, _BASE_URL_ENV_RE)
        key_env = _env_names(key_var, _KEY_ENV_RE)
        if base_url_env is None or key_env is None:
            log.warning("local bundle: service %s left out, its env names are not usable", slug)
            continue
        providers.append({
            "slug": slug,
            "display_name": display_name,
            "base_url": f"{base}/proxy/{slug}",
            "base_url_env": base_url_env,
            "key_env": key_env,
        })

    offered = {p["slug"] for p in providers}
    catalog = [e for e in await cached_system_catalog(db) if e.get("provider") in offered]

    heads = resolve_default_heads(
        catalog, None, agent.config_overrides, await resolved_default_config(db),
    )
    for key, role, kind in _HEAD_KINDS:
        head = split_head(getattr(policy, key))
        if head is not None and _in_catalog(catalog, head[0], head[1], kind):
            heads[role] = {"provider": head[0], "model": head[1]}

    body = {
        "gateway_url": f"{base}/proxy",
        "host_name": policy.host_name,
        "providers": providers,
        # Same serialisation as LUNA_MODEL_CATALOG on a hosted machine, so the
        # app can pass the string through without re-encoding it.
        "model_catalog_json": json.dumps(catalog),
        "default_heads": heads,
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return {"version": "sha256:" + hashlib.sha256(canonical.encode()).hexdigest(), **body}
