"""SQLAlchemy models for the control-plane database."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _new_uuid() -> uuid.UUID:
    return uuid.uuid4()


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    google_sub: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    email: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str | None] = mapped_column(Text)
    avatar_url: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # 044: version of the Terms of Service in force when the user last
    # signed in through the consent-bearing login flow.
    tos_version: Mapped[str | None] = mapped_column(Text)
    tos_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    memberships: Mapped[list[Membership]] = relationship(back_populates="user", cascade="all, delete-orphan")


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    slug: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    plan: Mapped[str] = mapped_column(Text, nullable=False, default="free")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")
    created_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    memberships: Mapped[list[Membership]] = relationship(back_populates="account", cascade="all, delete-orphan")
    agents: Mapped[list[Agent]] = relationship(back_populates="account", cascade="all, delete-orphan")


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("account_id", "user_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    account_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(Text, nullable=False, default="owner")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    account: Mapped[Account] = relationship(back_populates="memberships")
    user: Mapped[User] = relationship(back_populates="memberships")


class Agent(Base):
    __tablename__ = "agents"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    account_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"))
    creator_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(Text, nullable=False, default="My Luna")
    slug: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    runtime_kind: Mapped[str | None] = mapped_column(Text)
    runtime_ref: Mapped[str | None] = mapped_column(Text)
    internal_url: Mapped[str | None] = mapped_column(Text)
    db_schema: Mapped[str | None] = mapped_column(Text)
    vault_key_ref: Mapped[str | None] = mapped_column(Text)
    # Plan 025.5: per-agent persistent Fly volume backing plugin-files.
    volume_id: Mapped[str | None] = mapped_column(Text)
    volume_region: Mapped[str | None] = mapped_column(Text)
    volume_size_gb: Mapped[int | None] = mapped_column(Integer)
    error_message: Mapped[str | None] = mapped_column(Text)
    error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_active_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    image_version: Mapped[str | None] = mapped_column(Text)
    cached_metrics: Mapped[dict | None] = mapped_column(JSONB)
    cached_metrics_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Plan 016: per-agent overrides on top of LunaImage.image_config. Same
    # nested shape as image_config (e.g. {"services": {"composio": {...}}}).
    # NULL means "inherit everything from the image".
    config_overrides: Mapped[dict | None] = mapped_column(JSONB)
    # Plan 038: dashboard card accent color (#RRGGBB). NULL falls back to a
    # deterministic palette color derived from the agent id.
    color: Mapped[str | None] = mapped_column(Text)
    # luna-control plan 002: whether the phone feed may show a last-message preview
    # for this Luna. Off = the index keeps titles, times and counts only.
    chat_previews: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    # 039/005: soft-delete tombstone. Billing rows (ledger, holds, hosting
    # periods) reference agents with ON DELETE RESTRICT — financial
    # attribution is permanent, so agents are never hard-deleted once billed.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    account: Mapped[Account] = relationship(back_populates="agents")


class LunaImage(Base):
    __tablename__ = "luna_images"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    version: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    registry_tag: Mapped[str] = mapped_column(Text, nullable=False)
    is_main: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    build_status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    build_run_id: Mapped[str | None] = mapped_column(Text)
    build_error: Mapped[str | None] = mapped_column(Text)
    git_sha: Mapped[str | None] = mapped_column(Text)
    # Luna git branch this image was built from ("main" for releases; a feature
    # branch for experimental builds). NULL = legacy/main.
    git_branch: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    built_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    image_config: Mapped[dict | None] = mapped_column(JSONB)
    cache_warmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 024: upgrade-preview contract. `sdk_major`/`sdk_min_major` are the target
    # band passed to a tenant's /api/plugins/upgrade-check; `release_notes` is a
    # succinct changelog captured at build time. All best-effort/nullable.
    sdk_major: Mapped[int | None] = mapped_column(Integer)
    sdk_min_major: Mapped[int | None] = mapped_column(Integer)
    release_notes: Mapped[str | None] = mapped_column(Text)


class GatewayService(Base):
    """Registry of external keyed services the credential gateway can proxy.

    Adding a service is a data operation — the proxy route, key pool, and
    provisioning all key off these rows.
    """

    __tablename__ = "gateway_services"

    slug: Mapped[str] = mapped_column(Text, primary_key=True)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    upstream_url: Mapped[str] = mapped_column(Text, nullable=False)
    # "header:x-api-key" or "header:Authorization:Bearer"
    auth_style: Mapped[str] = mapped_column(Text, nullable=False)
    luna_credential_name: Mapped[str] = mapped_column(Text, nullable=False)
    luna_env_key_var: Mapped[str] = mapped_column(Text, nullable=False)
    luna_env_base_url_var: Mapped[str] = mapped_column(Text, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    provision_by_default: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Extra env vars injected on machines that run a plugin bound to this
    # service (e.g. OAuth app credentials like LUNA_MONDAY_CLIENT_ID/_SECRET).
    # Values are AES-GCM encrypted (gateway/crypto) — never stored in clear.
    extra_env: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class PluginCatalogEntry(Base):
    """Plan 026 — plugin↔gateway-service binding catalog.

    One row per plugin we know how to key. `tier` makes the two admin lists:
    `default` mirrors the baked plugin_set, `supported` is the opt-in catalog.
    `service_slug` points at the GatewayService whose pool key the plugin uses;
    `key_mode` is "proxy" (token + base-url, key stays server-side) or "env"
    (real key injected on the machine — admin opt-in, compromises the key).
    `suggested` caches the auto-derived service proposal for one-click setup.
    """

    __tablename__ = "plugin_catalog"

    plugin_name: Mapped[str] = mapped_column(Text, primary_key=True)  # "plugin-monday"
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    marketplace_url: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(Text)
    tier: Mapped[str] = mapped_column(Text, nullable=False, default="default")  # default | supported
    service_slug: Mapped[str | None] = mapped_column(
        Text, ForeignKey("gateway_services.slug", ondelete="SET NULL")
    )
    key_mode: Mapped[str] = mapped_column(Text, nullable=False, default="proxy")  # proxy | env
    suggested: Mapped[dict | None] = mapped_column(JSONB)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class GatewayModel(Base):
    """Plan 018 — the system model catalog injected into tenants as
    LUNA_MODEL_CATALOG. One row per supported model. `enabled` = in/out of the
    catalog (selectable). Shape mirrors Luna's ModelCatalogEntry.
    """

    __tablename__ = "gateway_models"
    __table_args__ = (UniqueConstraint("provider", "model"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str | None] = mapped_column(Text)
    context_window: Mapped[int | None] = mapped_column(Integer)
    # purposes this model may serve: reasoning | summarization | embedding.
    # JSONB list (not pg ARRAY) so the same model works on the SQLite test engine;
    # membership checks happen in Python, never in SQL.
    kinds: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    aliases: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    tier: Mapped[str | None] = mapped_column(Text)
    input_cost: Mapped[float | None] = mapped_column(Float)
    output_cost: Mapped[float | None] = mapped_column(Float)
    recommended_default: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    deprecated: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class GatewayKey(Base):
    """Pool of real provider keys. Two scopes: 'global' or 'agent:<agent_id>'.

    Resolution: agent-scoped first, then global, priority ascending within
    each scope. Keys on cooldown are skipped.
    """

    __tablename__ = "gateway_keys"
    __table_args__ = (
        UniqueConstraint("service_slug", "scope", "priority"),
        Index("ix_gateway_keys_service_scope", "service_slug", "scope"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    service_slug: Mapped[str] = mapped_column(Text, ForeignKey("gateway_services.slug", ondelete="CASCADE"))
    scope: Mapped[str] = mapped_column(Text, nullable=False, default="global")
    priority: Mapped[int] = mapped_column(nullable=False, default=1)
    api_key_enc: Mapped[str] = mapped_column(Text, nullable=False)  # AES-GCM, base64
    label: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class GatewayTenantToken(Base):
    """Tenant tokens (lsv1-…) injected into machines. Hash at rest only.

    Local agents: a token minted for a Luna running on a user's own Mac also
    carries a device label, an expiry and the id of the sign-in hand-off code
    that minted it. Tokens of hosted machines leave all four columns NULL,
    which means "no label, never expires".
    """

    __tablename__ = "gateway_tenant_tokens"
    __table_args__ = (
        # A sign-in hand-off code mints at most one token. NULLs (hosted and
        # rotated tokens) are exempt.
        Index("uq_gateway_tenant_tokens_link_jti", "link_jti", unique=True),
    )

    token_hash: Mapped[str] = mapped_column(Text, primary_key=True)  # sha256 hex
    agent_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Device label at mint time (local agents).
    label: Mapped[str | None] = mapped_column(Text)
    # Written at most every few minutes per token (local agents).
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # NULL = never expires (every hosted token).
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Id of the hand-off code that minted this token; makes the code single-use.
    link_jti: Mapped[str | None] = mapped_column(Text)


class LocalAgentDeviceLink(Base):
    """A Luna for Mac link by one-time code (luna-mac plan 028).

    The app asks for a link (``POST /api/local-agents/device-link``) with a
    PKCE challenge, shows the code, and opens ``/link/mac?code=…`` in the
    browser; a signed-in person approves it there, and the app's poll (with
    the verifier) gets the device token, minted then. The code is kept as a
    sha256 only. ``status``: pending, approved, denied, cancelled, used.
    """

    __tablename__ = "local_agent_device_links"
    __table_args__ = (
        Index("uq_local_agent_device_links_code", "user_code_hash", unique=True),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_code_hash: Mapped[str] = mapped_column(Text)
    challenge: Mapped[str] = mapped_column(Text)
    device: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(Text, default="pending")
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"))
    account_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LocalLuna(Base):
    """Plan 085: one Luna on a Mac, as the Mac's tunnel connection reported it.

    ``agent_id`` is the Mac (a local agent). ``luna_key`` is the Luna's stable
    id on that Mac. ``remote_enabled`` mirrors the switch in the Mac app; the
    Mac enforces it, this copy is for listing and for refusing early.
    """

    __tablename__ = "local_lunas"
    __table_args__ = (
        Index("uq_local_lunas_agent_key", "agent_id", "luna_key", unique=True),
        Index("uq_local_lunas_slug", "slug", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    agent_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"))
    luna_key: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    slug: Mapped[str] = mapped_column(Text)
    remote_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RemoteClient(Base):
    """Plan 085: a phone or a browser that asked to open a Luna on a Mac.

    The Mac holds the approvals; this row gives the client an id the Mac can
    approve, and lets the dashboard list and revoke. The secret is kept as a
    sha256 only.
    """

    __tablename__ = "remote_clients"
    __table_args__ = (Index("ix_remote_clients_account", "account_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    account_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(Text)
    label: Mapped[str] = mapped_column(Text)
    secret_hash: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RemoteAccessLog(Base):
    """Plan 085: who was given, refused or lost access to a Luna on a Mac, and
    when. No paths and no content."""

    __tablename__ = "remote_access_log"
    __table_args__ = (Index("ix_remote_access_log_account_at", "account_id", "at"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    account_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"))
    agent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    local_luna_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    client_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    event: Mapped[str] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class UsageEvent(Base):
    """One row per proxied request. billable=False for BYOK passthrough."""

    __tablename__ = "usage_events"
    __table_args__ = (
        Index("ix_usage_events_agent_created", "agent_id", "created_at"),
        Index("ix_usage_events_service_created", "service_slug", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("agents.id", ondelete="SET NULL"))
    service_slug: Mapped[str] = mapped_column(Text, nullable=False)
    billable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    key_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    status_code: Mapped[int | None] = mapped_column()
    request_count: Mapped[int] = mapped_column(nullable=False, default=1)
    input_tokens: Mapped[int | None] = mapped_column()
    output_tokens: Mapped[int | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ComposioAccountLink(Base):
    """connected_account_id → agent routing for the trigger relay (plan 015).

    Rows are captured from gateway responses (source='gateway') or entered
    by an admin (source='admin'). The relay routes ONLY from this table —
    never from labels inside a webhook payload.
    """

    __tablename__ = "composio_account_links"

    connected_account_id: Mapped[str] = mapped_column(Text, primary_key=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    app_name: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text, nullable=False, default="gateway")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RelayDelivery(Base):
    """Outbox row per accepted Composio webhook delivery (plan 015)."""

    __tablename__ = "relay_deliveries"
    __table_args__ = (
        Index("ix_relay_deliveries_status_next", "status", "next_attempt_at"),
        Index("ix_relay_deliveries_created", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    webhook_id: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    connected_account_id: Mapped[str | None] = mapped_column(Text)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="SET NULL")
    )
    # pending | delivered | dead | unroutable
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(nullable=False, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status_code: Mapped[int | None] = mapped_column()
    last_error: Mapped[str | None] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text, nullable=False)  # raw JSON payload (≤200 KB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Machine route to deliver to; NULL = legacy composio events path (plan 076).
    target_path: Mapped[str | None] = mapped_column(Text)


class WebhookEndpoint(Base):
    """A minted inbound-webhook URL for one agent (plan 076).

    Public URL is /api/webhooks/hooks/{agent_slug}/{hook_slug}. The ingress
    does no auth beyond slug knowledge — the tenant plugin verifies the
    per-hook HMAC (`secret`), same trust model as the scheduler fire relay.
    """

    __tablename__ = "webhook_endpoints"
    __table_args__ = (
        UniqueConstraint("agent_id", "plugin", "name"),
        Index("ix_webhook_endpoints_agent", "agent_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    hook_slug: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    plugin: Mapped[str] = mapped_column(Text, nullable=False)
    target_path: Mapped[str] = mapped_column(Text, nullable=False)  # must start /api/p/
    # sync = forward inline (wake + wait-ready + retry once); queue = outbox row
    mode: Mapped[str] = mapped_column(Text, nullable=False, default="sync")
    secret: Mapped[str] = mapped_column(Text, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_delivery_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivery_count: Mapped[int] = mapped_column(nullable=False, default=0)
    last_status_code: Mapped[int | None] = mapped_column()


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (
        Index("ix_audit_log_account_id", "account_id"),
        Index("ix_audit_log_action", "action"),
        Index("ix_audit_log_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    account_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("accounts.id"))
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSONB)
    actor_ip: Mapped[str | None] = mapped_column(Text)
    before_state: Mapped[dict | None] = mapped_column(JSONB)
    after_state: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class FeedbackTicket(Base):
    """Plan 046 — one owner/agent feedback thread to the Luna team.

    Ticket state lives on the control plane (never the agent's own DB). The
    agent is resolved from the tenant token server-side; `account_id` is
    denormalized at create for admin filtering. Agents soft-delete, so the FK
    is ON DELETE SET NULL — feedback history outlives the install (mirrors
    RelayDelivery).
    """

    __tablename__ = "feedback_tickets"
    __table_args__ = (
        Index("ix_feedback_tickets_status_updated", "status", "updated_at"),
        Index("ix_feedback_tickets_agent_updated", "agent_id", "updated_at"),
        Index("ix_feedback_tickets_created", "created_at"),
        # 078/7b: idempotent creates — NULLs (pre-0.7.0 clients) are exempt
        Index("ux_feedback_tickets_client_ref", "client_ref", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="SET NULL")
    )
    account_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    # user (owner wrote/dictated it) | agent (agent-initiated)
    origin: Mapped[str] = mapped_column(Text, nullable=False, default="user")
    # cost | bug | frustration | feature | praise | other
    category: Mapped[str] = mapped_column(Text, nullable=False, default="other")
    severity: Mapped[str] = mapped_column(Text, nullable=False, default="normal")
    # open (new / client replied) | answered (admin had last word) | closed
    status: Mapped[str] = mapped_column(Text, nullable=False, default="open")
    title: Mapped[str] = mapped_column(Text, nullable=False)
    # client block under context.client, server enrichment under context.server
    context: Mapped[dict | None] = mapped_column(JSONB)
    # 078/7b: client-supplied idempotency key (plugin-feedback ≥0.7.0 sends
    # uuid5 over sha256(host|title|body)); duplicate create → existing ticket.
    client_ref: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )
    last_admin_reply_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_client_reply_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    agent_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # last time an admin opened/replied to the ticket — drives the admin unread badge
    admin_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    messages: Mapped[list[FeedbackMessage]] = relationship(
        back_populates="ticket", cascade="all, delete-orphan",
        order_by="FeedbackMessage.created_at",
    )


class FeedbackMessage(Base):
    """Plan 046 — one message in a feedback thread. The opening message is a
    row too (author = the ticket's origin)."""

    __tablename__ = "feedback_messages"
    __table_args__ = (
        Index("ix_feedback_messages_ticket_created", "ticket_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    ticket_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("feedback_tickets.id", ondelete="CASCADE"), nullable=False
    )
    # user | agent | admin
    author: Mapped[str] = mapped_column(Text, nullable=False)
    admin_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    body: Mapped[str] = mapped_column(Text, nullable=False)
    # e.g. {conversation_excerpt: [...], technical: {...}} on the opening message
    meta: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    ticket: Mapped[FeedbackTicket] = relationship(back_populates="messages")


class ErrorEvent(Base):
    """Plan 051 — one captured error from anywhere in the runtime.

    Three writers, one table: browser UI + agent runtime (via plugin-feedback,
    plan 007, through `POST /api/agent/errors`) and luna-service itself (via
    the in-process error sink). Rows are immutable raw events; grouping is a
    query over `fingerprint`. Agents soft-delete, so the FK is ON DELETE SET
    NULL and `account_id` is denormalized at ingest (mirrors FeedbackTicket).
    """

    __tablename__ = "error_events"
    __table_args__ = (
        Index("ix_error_events_fingerprint", "fingerprint"),
        Index("ix_error_events_source_created", "source", "created_at"),
        Index("ix_error_events_agent_created", "agent_id", "created_at"),
        Index("ix_error_events_severity_created", "severity", "created_at"),
        Index("ix_error_events_kind_created", "kind", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    # agent | ui | service
    source: Mapped[str] = mapped_column(Text, nullable=False)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="SET NULL")
    )
    account_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    # js_error | unhandled_rejection | page_load_failed | resource_error |
    # fetch_error | http_5xx | timeout | proxy_502 | proxy_read_timeout |
    # agent_wake_failed | plugin_exception | llm_timeout | embed_error |
    # agent_report | unhandled_exception | gateway_auth | upstream_4xx
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    # info | warning | error | critical
    severity: Mapped[str] = mapped_column(Text, nullable=False, default="error")
    message: Mapped[str] = mapped_column(Text, nullable=False)
    # sha1(kind + normalized_message + route/target), ids/numbers normalized
    # out — computed server-side at ingest, never trusted from the client.
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    # client block under context.client, server enrichment under context.server
    context: Mapped[dict | None] = mapped_column(JSONB)
    # source/client-side time; created_at is control-plane receive time
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ErrorGroupStatus(Base):
    """Plan 065 — triage state for one error fingerprint group.

    One row per fingerprint an admin has touched; groups with no row are
    open by default (no backfill, ingest path untouched). "Regressed"
    (resolved but events arrived after resolved_at) is derived at query
    time in the admin list — never stored — so the error sink stays
    write-only and storm-safe.
    """

    __tablename__ = "error_group_status"

    fingerprint: Mapped[str] = mapped_column(Text, primary_key=True)
    # open | resolved
    status: Mapped[str] = mapped_column(Text, nullable=False, default="open", server_default="open")
    note: Mapped[str | None] = mapped_column(Text)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class AppSetting(Base):
    """Generic singleton key/value store for control-plane settings (Plan 020).

    Currently holds the admin-editable image defaults under key
    ``image_defaults`` (default model + default plugin set). Reused for future
    global singletons rather than one column per setting.
    """

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

class ServiceApiKey(Base):
    """Plan 088 — generated API keys for luna-service admin APIs.

    A key is a machine credential (e.g. a Luna keeps it in its vault) with a
    coarse scope list. Only the sha256 of the secret is stored; the clear
    secret is returned once at creation. Revoked rows are kept for audit.
    """

    __tablename__ = "service_api_keys"
    __table_args__ = (
        Index("ix_service_api_keys_created", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    key_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    # First characters of the secret ("lsk_ab12cd34"), for display only.
    key_prefix: Mapped[str] = mapped_column(Text, nullable=False)
    # Coarse permission strings, e.g. ["feedback:full"].
    scopes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChatIndexRow(Base):
    """Plan 002 (luna-control): one row per conversation on a Luna, for the phone's feed.

    Written only by `cloud.chat.index.apply_events` from the events a Luna sends; never
    read from the tenant DB. Holds a short preview at most, never message bodies.
    """

    __tablename__ = "chat_index"
    __table_args__ = (Index("ix_chat_index_agent_last", "agent_id", "last_message_at"),)

    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True
    )
    conversation_id: Mapped[str] = mapped_column(Text, primary_key=True)
    title: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str | None] = mapped_column(Text)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_role: Mapped[str | None] = mapped_column(Text)
    preview: Mapped[str | None] = mapped_column(Text)
    message_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ChatEvent(Base):
    """Raw feed events (30-day retention). Unread and pending approvals are counted from
    here rather than kept as counters, so a lost or repeated event can't make them drift."""

    __tablename__ = "chat_events"
    __table_args__ = (
        UniqueConstraint("agent_id", "event_id", name="uq_chat_events_agent_event"),
        Index("ix_chat_events_conv", "agent_id", "conversation_id", "occurred_at"),
        Index("ix_chat_events_approval", "agent_id", "approval_id"),
        Index("ix_chat_events_created", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_new_uuid)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[str] = mapped_column(Text, nullable=False)
    # message | conversation | conversation.deleted | approval.requested | approval.decided | turn.ended
    type: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_id: Mapped[str | None] = mapped_column(Text)
    approval_id: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str | None] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    payload: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ChatReadMarker(Base):
    """Per person, so two members of one account each have their own unread."""

    __tablename__ = "chat_read_markers"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True
    )
    conversation_id: Mapped[str] = mapped_column(Text, primary_key=True)
    last_read_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
