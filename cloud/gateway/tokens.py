"""Tenant token issue/verify. Raw tokens exist only at issue time."""

from __future__ import annotations

import hashlib
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cloud.db.models import GatewayTenantToken

TOKEN_PREFIX = "lsv1-"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    """SQLite (tests) returns naive datetimes; Postgres returns aware. Normalize."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _is_expired(expires_at: datetime | None, now: datetime) -> bool:
    """NULL never expires. A token is dead from the instant ``expires_at``."""
    expires_at = _aware(expires_at)
    return expires_at is not None and expires_at <= now


def is_tenant_token(credential: str) -> bool:
    return credential.startswith(TOKEN_PREFIX)


def token_id(token_hash: str) -> str:
    """Short public id of a token: the first 12 hex characters of its stored
    hash. Safe to show and to log; it cannot be turned back into the token."""
    return token_hash[:12]


@dataclass(frozen=True)
class TokenInfo:
    """What is known about a presented token, whether or not it is still valid."""

    token_hash: str
    agent_id: uuid.UUID
    revoked: bool
    expired: bool
    label: str | None = None
    created_at: datetime | None = None
    expires_at: datetime | None = None
    last_used_at: datetime | None = None

    @property
    def token_id(self) -> str:
        return token_id(self.token_hash)

    @property
    def live(self) -> bool:
        return not (self.revoked or self.expired)


async def issue_token(
    db: AsyncSession,
    agent_id: uuid.UUID,
    *,
    revoke_existing: bool = True,
    label: str | None = None,
    expires_at: datetime | None = None,
    link_jti: str | None = None,
) -> str:
    """Issue a fresh token for an agent.

    The raw value goes into the machine env and is never stored. With
    ``revoke_existing=False`` the agent's current tokens stay valid — use this
    when re-provisioning a RUNNING machine, then call ``revoke_other_tokens``
    only after the new token has actually been pushed. Revoking before the push
    lands leaves the machine with a dead token if the push fails.

    ``label``, ``expires_at`` and ``link_jti`` are for local agents (a Luna on
    a user's Mac); hosted callers leave them out and get a token with no label
    that never expires, exactly as before. ``link_jti`` is unique: a second
    token with the same value fails the flush with an ``IntegrityError``.
    """
    if expires_at is not None and expires_at.tzinfo is None:
        raise ValueError("expires_at must be timezone-aware")

    if revoke_existing:
        now = datetime.now(timezone.utc)
        existing = (await db.execute(
            select(GatewayTenantToken).where(
                GatewayTenantToken.agent_id == agent_id,
                GatewayTenantToken.revoked_at.is_(None),
            )
        )).scalars().all()
        for t in existing:
            t.revoked_at = now

    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    db.add(GatewayTenantToken(
        token_hash=_hash(raw), agent_id=agent_id,
        label=label, expires_at=expires_at, link_jti=link_jti,
    ))
    await db.flush()
    return raw


async def revoke_other_tokens(db: AsyncSession, agent_id: uuid.UUID, keep_raw: str) -> int:
    """Revoke every unrevoked token for the agent except ``keep_raw``.
    Call after ``keep_raw`` is confirmed live on the machine."""
    keep_hash = _hash(keep_raw)
    now = datetime.now(timezone.utc)
    rows = (await db.execute(
        select(GatewayTenantToken).where(
            GatewayTenantToken.agent_id == agent_id,
            GatewayTenantToken.revoked_at.is_(None),
        )
    )).scalars().all()
    revoked = 0
    for t in rows:
        if t.token_hash != keep_hash:
            t.revoked_at = now
            revoked += 1
    await db.flush()
    return revoked


async def revoke_all_tokens(db: AsyncSession, agent_id: uuid.UUID) -> int:
    """Revoke every unrevoked token of the agent, expired ones included.
    Returns how many rows changed. This is what ends a local agent's access
    (unlink, revoke, delete): from the caller's commit on, no token of the
    agent verifies. The caller commits."""
    now = _now()
    rows = (await db.execute(
        select(GatewayTenantToken).where(
            GatewayTenantToken.agent_id == agent_id,
            GatewayTenantToken.revoked_at.is_(None),
        )
    )).scalars().all()
    for t in rows:
        t.revoked_at = now
    await db.flush()
    return len(rows)


async def revoke_raw_token(db: AsyncSession, raw: str) -> None:
    """Revoke one token by raw value — cleanup for a token that was issued but
    never delivered to a machine."""
    row = (await db.execute(
        select(GatewayTenantToken).where(
            GatewayTenantToken.token_hash == _hash(raw),
            GatewayTenantToken.revoked_at.is_(None),
        )
    )).scalar_one_or_none()
    if row is not None:
        row.revoked_at = datetime.now(timezone.utc)
        await db.flush()


async def verify_token(db: AsyncSession, token: str) -> uuid.UUID | None:
    """Return the agent_id for a valid, unrevoked, unexpired token; None otherwise."""
    if not is_tenant_token(token):
        return None
    row = (await db.execute(
        select(GatewayTenantToken).where(
            GatewayTenantToken.token_hash == _hash(token),
            GatewayTenantToken.revoked_at.is_(None),
        )
    )).scalar_one_or_none()
    if row is None or _is_expired(row.expires_at, _now()):
        return None
    return row.agent_id


async def token_agent_id(db: AsyncSession, raw: str) -> uuid.UUID | None:
    """The agent a presented token belongs to, whatever the token's state;
    None when the value is not a tenant token or no row matches. It reads one
    column and loads no row, so a caller can lock the agent first and judge
    the token afterwards on fresh data. Never a substitute for
    ``verify_token``."""
    if not is_tenant_token(raw):
        return None
    return (await db.execute(
        select(GatewayTenantToken.agent_id).where(GatewayTenantToken.token_hash == _hash(raw))
    )).scalar_one_or_none()


async def inspect_token(db: AsyncSession, raw: str) -> TokenInfo | None:
    """Describe a presented token without judging it: None when the value is
    not a tenant token or no row matches its hash, else the row's agent and
    whether it is revoked or expired. Callers use this to tell a client why a
    token was refused; ``verify_token`` stays the only authority on validity."""
    if not is_tenant_token(raw):
        return None
    row = (await db.execute(
        select(GatewayTenantToken).where(GatewayTenantToken.token_hash == _hash(raw))
    )).scalar_one_or_none()
    if row is None:
        return None
    return TokenInfo(
        token_hash=row.token_hash,
        agent_id=row.agent_id,
        revoked=row.revoked_at is not None,
        expired=_is_expired(row.expires_at, _now()),
        label=row.label,
        created_at=_aware(row.created_at),
        expires_at=_aware(row.expires_at),
        last_used_at=_aware(row.last_used_at),
    )


async def touch_token(db: AsyncSession, token_hash: str) -> bool:
    """Record that a token was just used. Returns False when no row matches.
    The caller throttles (this is a write per call) and commits."""
    row = (await db.execute(
        select(GatewayTenantToken).where(GatewayTenantToken.token_hash == token_hash)
    )).scalar_one_or_none()
    if row is None:
        return False
    row.last_used_at = _now()
    await db.flush()
    return True


# How often one process writes a token's ``last_used_at``, at most.
TOUCH_INTERVAL_SECONDS = 300.0
_TOUCH_MAP_MAX = 50_000
_monotonic = time.monotonic  # the throttle's clock; tests patch it
_touched: dict[str, float] = {}


def touch_due(raw: str) -> str | None:
    """The throttle in front of ``touch_token``: the token's hash when this
    process has not recorded a use of it in the last
    ``TOUCH_INTERVAL_SECONDS``, else None. Answering with the hash starts the
    interval, so the caller is expected to write now; a write that fails is
    not retried before the next interval. The map is per process: with N
    workers a token is written at most N times per interval."""
    if not is_tenant_token(raw):
        return None
    now = _monotonic()
    token_hash = _hash(raw)
    last = _touched.get(token_hash)
    if last is not None and now - last < TOUCH_INTERVAL_SECONDS:
        return None
    if len(_touched) >= _TOUCH_MAP_MAX:
        for key in [k for k, at in _touched.items() if now - at >= TOUCH_INTERVAL_SECONDS]:
            del _touched[key]
        if len(_touched) >= _TOUCH_MAP_MAX:
            _touched.clear()
    _touched[token_hash] = now
    return token_hash


def reset_touch_throttle() -> None:
    """Forget which tokens were written recently (tests)."""
    _touched.clear()


async def expire_token_by(db: AsyncSession, raw: str, when: datetime) -> datetime | None:
    """Make a token expire no later than ``when``. An expiry is only ever
    brought forward, never pushed back. Returns the resulting expiry, or None
    when no row matches. Used by rotation: the old token keeps working for a
    short grace period, then dies on its own."""
    if when.tzinfo is None:
        raise ValueError("when must be timezone-aware")
    row = (await db.execute(
        select(GatewayTenantToken).where(GatewayTenantToken.token_hash == _hash(raw))
    )).scalar_one_or_none()
    if row is None:
        return None
    current = _aware(row.expires_at)
    if current is None or when < current:
        row.expires_at = when
        await db.flush()
        return when
    return current


async def list_live_tokens(db: AsyncSession, agent_id: uuid.UUID) -> list[GatewayTenantToken]:
    """The agent's tokens that still verify (unrevoked, unexpired), oldest first."""
    rows = (await db.execute(
        select(GatewayTenantToken).where(
            GatewayTenantToken.agent_id == agent_id,
            GatewayTenantToken.revoked_at.is_(None),
        ).order_by(GatewayTenantToken.created_at, GatewayTenantToken.token_hash)
    )).scalars().all()
    now = _now()
    return [r for r in rows if not _is_expired(r.expires_at, now)]
