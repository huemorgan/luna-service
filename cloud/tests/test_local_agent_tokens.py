"""Local agents — token lifecycle (expiry, label, single-use link id) and the
migration that adds the columns.

Hosted tokens must behave exactly as before: no label, no expiry, the same
issue/verify/revoke semantics. The migration test at the bottom runs only
against the local Postgres (localhost:5435), like test_billing_migrations.py.
"""

from __future__ import annotations

import asyncio
import socket
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from cloud.db.models import Agent, GatewayTenantToken
from cloud.gateway import tokens as token_svc
from cloud.gateway.tokens import (
    TokenInfo,
    expire_token_by,
    inspect_token,
    issue_token,
    list_live_tokens,
    revoke_other_tokens,
    revoke_raw_token,
    token_id,
    touch_token,
    verify_token,
)

MIGRATION = "0023"
PREVIOUS = "0022"
NEW_COLUMNS = {"label", "last_used_at", "expires_at", "link_jti"}
LINK_INDEX = "uq_gateway_tenant_tokens_link_jti"


def _utc(**delta) -> datetime:
    return datetime.now(timezone.utc) + timedelta(**delta)


async def _row(db, raw: str) -> GatewayTenantToken:
    return (await db.execute(
        select(GatewayTenantToken).where(GatewayTenantToken.token_hash == token_svc._hash(raw))
    )).scalar_one()


@pytest.fixture
def frozen_now(monkeypatch):
    """Move the token module's clock; returns a setter."""
    def _set(when: datetime) -> None:
        monkeypatch.setattr(token_svc, "_now", lambda: when)
    return _set


# ── Hosted callers are unchanged ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_hosted_issue_token_call_is_unchanged(db_session, sample_agent):
    """The call every hosted path makes: positional agent id, nothing else."""
    raw = await issue_token(db_session, sample_agent.id)
    await db_session.commit()

    assert raw.startswith("lsv1-")
    row = await _row(db_session, raw)
    assert row.agent_id == sample_agent.id
    assert row.revoked_at is None
    # No label, no expiry, no link id, never touched.
    assert row.label is None
    assert row.expires_at is None
    assert row.link_jti is None
    assert row.last_used_at is None
    assert await verify_token(db_session, raw) == sample_agent.id


@pytest.mark.asyncio
async def test_hosted_reissue_still_revokes_and_safe_rotation_still_works(db_session, sample_agent):
    old = await issue_token(db_session, sample_agent.id)
    new = await issue_token(db_session, sample_agent.id)
    await db_session.commit()
    assert await verify_token(db_session, old) is None
    assert await verify_token(db_session, new) == sample_agent.id

    # The provisioning path: mint without revoking, then revoke the others.
    newer = await issue_token(db_session, sample_agent.id, revoke_existing=False)
    await db_session.commit()
    assert await verify_token(db_session, new) == sample_agent.id
    assert await verify_token(db_session, newer) == sample_agent.id
    assert await revoke_other_tokens(db_session, sample_agent.id, newer) == 1
    await db_session.commit()
    assert await verify_token(db_session, new) is None
    assert await verify_token(db_session, newer) == sample_agent.id

    await revoke_raw_token(db_session, newer)
    await db_session.commit()
    assert await verify_token(db_session, newer) is None


@pytest.mark.asyncio
async def test_null_expiry_never_expires(db_session, sample_agent, frozen_now):
    raw = await issue_token(db_session, sample_agent.id)
    await db_session.commit()

    frozen_now(datetime(2199, 1, 1, tzinfo=timezone.utc))
    assert await verify_token(db_session, raw) == sample_agent.id
    info = await inspect_token(db_session, raw)
    assert info is not None and info.expired is False and info.live is True
    assert [t.token_hash for t in await list_live_tokens(db_session, sample_agent.id)] == [info.token_hash]


# ── Expiry ───────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_expiry_is_honoured(db_session, sample_agent, frozen_now):
    expires = datetime(2030, 6, 1, 12, 0, tzinfo=timezone.utc)
    raw = await issue_token(db_session, sample_agent.id, expires_at=expires)
    await db_session.commit()

    frozen_now(expires - timedelta(seconds=1))
    assert await verify_token(db_session, raw) == sample_agent.id

    # Dead from the instant of expiry, not one tick later.
    frozen_now(expires)
    assert await verify_token(db_session, raw) is None

    frozen_now(expires + timedelta(days=1))
    assert await verify_token(db_session, raw) is None


@pytest.mark.asyncio
async def test_expiry_is_per_token(db_session, sample_agent, frozen_now):
    """A live sibling token of the same agent does not keep an expired one alive."""
    expires = datetime(2030, 6, 1, tzinfo=timezone.utc)
    short = await issue_token(db_session, sample_agent.id, expires_at=expires)
    long = await issue_token(db_session, sample_agent.id, revoke_existing=False,
                             expires_at=expires + timedelta(days=30))
    await db_session.commit()

    frozen_now(expires + timedelta(days=1))
    assert await verify_token(db_session, short) is None
    assert await verify_token(db_session, long) == sample_agent.id


@pytest.mark.asyncio
async def test_issue_rejects_a_naive_expiry(db_session, sample_agent):
    with pytest.raises(ValueError):
        await issue_token(db_session, sample_agent.id, expires_at=datetime(2030, 1, 1))
    # Nothing was written and the agent's tokens were not touched.
    assert (await db_session.execute(select(GatewayTenantToken))).scalars().all() == []


@pytest.mark.asyncio
async def test_label_and_expiry_are_stored(db_session, sample_agent):
    expires = _utc(days=90)
    raw = await issue_token(db_session, sample_agent.id, label="Studio Mac",
                            expires_at=expires, link_jti="jti-one")
    await db_session.commit()

    row = await _row(db_session, raw)
    assert row.label == "Studio Mac"
    assert row.link_jti == "jti-one"
    assert token_svc._aware(row.expires_at) == expires
    # The raw token is stored nowhere.
    assert raw not in (row.token_hash, row.label, row.link_jti)


# ── link_jti is single-use ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_link_jti_is_unique(db_session, sample_agent):
    agent_id = sample_agent.id  # read now: a rollback expires the ORM object
    first = await issue_token(db_session, agent_id, link_jti="jti-dup")
    await db_session.commit()

    with pytest.raises(IntegrityError):
        await issue_token(db_session, agent_id, revoke_existing=False, link_jti="jti-dup")
    await db_session.rollback()

    # The first token survived the refused second mint.
    assert await verify_token(db_session, first) == agent_id
    rows = (await db_session.execute(select(GatewayTenantToken))).scalars().all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_many_tokens_without_link_jti_coexist(db_session, sample_agent):
    for _ in range(3):
        await issue_token(db_session, sample_agent.id, revoke_existing=False)
    await db_session.commit()
    rows = (await db_session.execute(select(GatewayTenantToken))).scalars().all()
    assert len(rows) == 3 and all(r.link_jti is None for r in rows)


# ── inspect_token ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_inspect_token_states(db_session, sample_agent, frozen_now):
    expires = datetime(2030, 6, 1, tzinfo=timezone.utc)
    frozen_now(expires - timedelta(days=1))

    # Not a tenant token, and a well-formed token nobody issued.
    assert await inspect_token(db_session, "sk-not-a-tenant-token") is None
    assert await inspect_token(db_session, "lsv1-nobody-issued-this") is None

    raw = await issue_token(db_session, sample_agent.id, label="Studio Mac", expires_at=expires)
    await db_session.commit()

    live = await inspect_token(db_session, raw)
    assert isinstance(live, TokenInfo)
    assert live.agent_id == sample_agent.id
    assert (live.revoked, live.expired, live.live) == (False, False, True)
    assert live.label == "Studio Mac"
    assert live.expires_at == expires
    assert live.created_at is not None and live.created_at.tzinfo is not None
    assert live.last_used_at is None
    assert live.token_hash == token_svc._hash(raw)
    assert live.token_id == token_id(live.token_hash) == live.token_hash[:12]
    assert len(live.token_id) == 12 and raw not in repr(live)

    frozen_now(expires + timedelta(seconds=1))
    expired = await inspect_token(db_session, raw)
    assert (expired.revoked, expired.expired, expired.live) == (False, True, False)

    await revoke_raw_token(db_session, raw)
    await db_session.commit()
    both = await inspect_token(db_session, raw)
    assert (both.revoked, both.expired, both.live) == (True, True, False)

    frozen_now(expires - timedelta(days=1))
    revoked = await inspect_token(db_session, raw)
    assert (revoked.revoked, revoked.expired, revoked.live) == (True, False, False)
    # inspect never makes a dead token valid.
    assert await verify_token(db_session, raw) is None


# ── touch_token ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_touch_token_records_last_use(db_session, sample_agent, frozen_now):
    raw = await issue_token(db_session, sample_agent.id)
    await db_session.commit()
    token_hash = token_svc._hash(raw)

    when = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    frozen_now(when)
    assert await touch_token(db_session, token_hash) is True
    await db_session.commit()
    assert (await inspect_token(db_session, raw)).last_used_at == when

    later = when + timedelta(minutes=10)
    frozen_now(later)
    assert await touch_token(db_session, token_hash) is True
    await db_session.commit()
    assert (await inspect_token(db_session, raw)).last_used_at == later

    assert await touch_token(db_session, "0" * 64) is False


def test_touch_due_says_yes_once_per_interval_and_per_token(monkeypatch):
    at = [5000.0]
    monkeypatch.setattr(token_svc, "_monotonic", lambda: at[0])
    token_svc.reset_touch_throttle()
    one, two = "lsv1-" + "a" * 43, "lsv1-" + "b" * 43

    assert token_svc.touch_due(one) == token_svc._hash(one)
    assert token_svc.touch_due(one) is None
    assert token_svc.touch_due(two) == token_svc._hash(two)    # its own interval
    at[0] += token_svc.TOUCH_INTERVAL_SECONDS - 0.001
    assert token_svc.touch_due(one) is None
    at[0] += 0.001
    assert token_svc.touch_due(one) == token_svc._hash(one)
    assert token_svc.touch_due(one) is None
    assert token_svc.TOUCH_INTERVAL_SECONDS == 300.0

    # Only a tenant token is ever tracked.
    assert token_svc.touch_due("sk-someone-elses-key") is None
    assert token_svc.touch_due("") is None
    assert set(token_svc._touched) == {token_svc._hash(one), token_svc._hash(two)}

    token_svc.reset_touch_throttle()
    assert token_svc.touch_due(one) == token_svc._hash(one)


def test_touch_due_map_stays_bounded(monkeypatch):
    at = [100.0]
    monkeypatch.setattr(token_svc, "_monotonic", lambda: at[0])
    monkeypatch.setattr(token_svc, "_TOUCH_MAP_MAX", 5)
    token_svc.reset_touch_throttle()

    for n in range(5):
        assert token_svc.touch_due(f"lsv1-old-{n}") is not None
    at[0] += token_svc.TOUCH_INTERVAL_SECONDS
    # Full of entries whose interval is over: they go, the new one stays.
    assert token_svc.touch_due("lsv1-new-0") is not None
    assert set(token_svc._touched) == {token_svc._hash("lsv1-new-0")}
    for n in range(1, 5):
        token_svc.touch_due(f"lsv1-new-{n}")
    # Full of live entries: forgetting them all costs one early write each.
    assert token_svc.touch_due("lsv1-new-5") is not None
    assert len(token_svc._touched) == 1
    token_svc.reset_touch_throttle()


# ── expire_token_by ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_expire_token_by_only_brings_expiry_forward(db_session, sample_agent, frozen_now):
    base = datetime(2030, 6, 1, tzinfo=timezone.utc)
    frozen_now(base)

    never = await issue_token(db_session, sample_agent.id)
    far = await issue_token(db_session, sample_agent.id, revoke_existing=False,
                            expires_at=base + timedelta(days=90))
    near = await issue_token(db_session, sample_agent.id, revoke_existing=False,
                             expires_at=base + timedelta(seconds=60))
    await db_session.commit()

    grace = base + timedelta(seconds=600)
    # No expiry yet: it gets one.
    assert await expire_token_by(db_session, never, grace) == grace
    # A later expiry is brought forward.
    assert await expire_token_by(db_session, far, grace) == grace
    # An earlier expiry is kept: rotation never extends a token's life.
    assert await expire_token_by(db_session, near, grace) == base + timedelta(seconds=60)
    await db_session.commit()

    assert await expire_token_by(db_session, "lsv1-nobody-issued-this", grace) is None
    with pytest.raises(ValueError):
        await expire_token_by(db_session, never, datetime(2030, 6, 1))

    # Inside the grace window all three still verify...
    frozen_now(base + timedelta(seconds=30))
    for raw in (never, far, near):
        assert await verify_token(db_session, raw) == sample_agent.id
    # ...the short one dies on its own schedule...
    frozen_now(base + timedelta(seconds=61))
    assert await verify_token(db_session, near) is None
    assert await verify_token(db_session, never) == sample_agent.id
    # ...and the rest die when the grace period ends.
    frozen_now(grace)
    assert await verify_token(db_session, never) is None
    assert await verify_token(db_session, far) is None


# ── list_live_tokens ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_list_live_tokens(db_session, sample_agent, admin_user, account, frozen_now):
    base = datetime(2030, 6, 1, tzinfo=timezone.utc)
    frozen_now(base)

    other = Agent(account_id=account.id, creator_id=admin_user.id, name="Other",
                  slug="test-account-other", status="running")
    db_session.add(other)
    await db_session.flush()

    revoked = await issue_token(db_session, sample_agent.id, label="revoked")
    expired = await issue_token(db_session, sample_agent.id, label="expired",
                                expires_at=base - timedelta(seconds=1))
    live_a = await issue_token(db_session, sample_agent.id, revoke_existing=False, label="a",
                               expires_at=base + timedelta(days=1))
    live_b = await issue_token(db_session, sample_agent.id, revoke_existing=False, label="b")
    await issue_token(db_session, other.id, label="someone else's")
    await db_session.commit()

    # `revoked` was revoked by the mint of `expired` (default revoke_existing).
    assert (await inspect_token(db_session, revoked)).revoked is True

    live = await list_live_tokens(db_session, sample_agent.id)
    assert {t.label for t in live} == {"a", "b"}
    assert {t.token_hash for t in live} == {token_svc._hash(live_a), token_svc._hash(live_b)}
    assert await verify_token(db_session, expired) is None

    assert [t.label for t in await list_live_tokens(db_session, other.id)] == ["someone else's"]
    assert await list_live_tokens(db_session, uuid.uuid4()) == []


# ── revoke_all_tokens, token_agent_id ────────────────────────────────────────

@pytest.mark.asyncio
async def test_revoke_all_tokens_kills_every_token_of_one_agent(
    db_session, sample_agent, admin_user, account, frozen_now,
):
    base = datetime(2030, 6, 1, tzinfo=timezone.utc)
    frozen_now(base)
    other = Agent(account_id=account.id, creator_id=admin_user.id, name="Other",
                  slug="test-account-other", status="running")
    db_session.add(other)
    await db_session.flush()

    old = await issue_token(db_session, sample_agent.id)                      # revoked by the next mint
    live = await issue_token(db_session, sample_agent.id, expires_at=base + timedelta(days=1))
    grace = await issue_token(db_session, sample_agent.id, revoke_existing=False,
                              expires_at=base + timedelta(seconds=30))
    expired = await issue_token(db_session, sample_agent.id, revoke_existing=False,
                                expires_at=base - timedelta(days=1))
    theirs = await issue_token(db_session, other.id)
    await db_session.commit()
    first_revocation = (await _row(db_session, old)).revoked_at

    frozen_now(base + timedelta(seconds=5))
    # Three rows change: the two live ones and the expired one. The row that
    # was revoked before keeps its own time.
    assert await token_svc.revoke_all_tokens(db_session, sample_agent.id) == 3
    await db_session.commit()

    for raw in (old, live, grace, expired):
        assert await verify_token(db_session, raw) is None
        assert (await inspect_token(db_session, raw)).revoked is True
    assert (await _row(db_session, old)).revoked_at == first_revocation
    assert await list_live_tokens(db_session, sample_agent.id) == []
    # Another agent's token is not touched.
    assert await verify_token(db_session, theirs) == other.id

    assert await token_svc.revoke_all_tokens(db_session, sample_agent.id) == 0
    assert await token_svc.revoke_all_tokens(db_session, uuid.uuid4()) == 0


@pytest.mark.asyncio
async def test_token_agent_id_names_the_agent_whatever_the_token_state(
    db_session, sample_agent, frozen_now,
):
    base = datetime(2030, 6, 1, tzinfo=timezone.utc)
    frozen_now(base)
    revoked = await issue_token(db_session, sample_agent.id)
    expired = await issue_token(db_session, sample_agent.id, expires_at=base - timedelta(days=1))
    live = await issue_token(db_session, sample_agent.id, revoke_existing=False)
    await db_session.commit()

    for raw in (revoked, expired, live):
        assert await token_svc.token_agent_id(db_session, raw) == sample_agent.id
    assert await token_svc.token_agent_id(db_session, "lsv1-nobody-issued-this") is None
    assert await token_svc.token_agent_id(db_session, "sk-not-a-tenant-token") is None
    assert await token_svc.token_agent_id(db_session, "") is None


# ── Schema bookkeeping (no database needed) ──────────────────────────────────

def test_new_columns_are_excluded_from_the_legacy_fingerprint():
    """A pre-Alembic database has the 0001 shape of this table. The four new
    columns must be listed as post-baseline, or `python -m cloud.db.migrate`
    refuses to stamp such a database."""
    from cloud.db.migrate import POST_BASELINE_COLUMNS, _expected_core_columns

    assert POST_BASELINE_COLUMNS["gateway_tenant_tokens"] == NEW_COLUMNS
    assert _expected_core_columns()["gateway_tenant_tokens"] == {
        "token_hash", "agent_id", "created_at", "revoked_at",
    }
    assert NEW_COLUMNS <= {c.name for c in GatewayTenantToken.__table__.columns}
    assert all(GatewayTenantToken.__table__.columns[c].nullable for c in NEW_COLUMNS)


def test_migration_is_chained_after_the_previous_head():
    from alembic.script import ScriptDirectory

    from cloud.db.migrate import _alembic_config

    scripts = ScriptDirectory.from_config(_alembic_config("sqlite://"))
    assert scripts.get_revision(MIGRATION).down_revision == PREVIOUS
    # One linear history: a second head would make `upgrade head` ambiguous.
    assert len(scripts.get_heads()) == 1


# ── Migration up and down (local Postgres only) ──────────────────────────────

PG_HOST, PG_PORT = "localhost", 5435
PG_BASE = f"postgresql+asyncpg://luna:luna@{PG_HOST}:{PG_PORT}"


def _pg_available() -> bool:
    try:
        with socket.create_connection((PG_HOST, PG_PORT), timeout=1):
            return True
    except OSError:
        return False


async def _pg_admin(*statements: str) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(f"{PG_BASE}/postgres", isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            for stmt in statements:
                await conn.execute(text(stmt))
    finally:
        await engine.dispose()


async def _pg_token_table(url: str) -> tuple[set[str], dict[str, bool], str | None]:
    """(column names, {index name: unique}, alembic revision) of the token table."""
    from sqlalchemy import inspect, text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            def _read(sync_conn):
                insp = inspect(sync_conn)
                return (
                    {c["name"] for c in insp.get_columns("gateway_tenant_tokens")},
                    {i["name"]: bool(i["unique"]) for i in insp.get_indexes("gateway_tenant_tokens")},
                )
            columns, indexes = await conn.run_sync(_read)
            revision = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
            return columns, indexes, revision
    finally:
        await engine.dispose()


async def _pg_exec(url: str, *statements: str) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            for stmt in statements:
                await conn.execute(text(stmt))
    finally:
        await engine.dispose()


@pytest.mark.skipif(not _pg_available(), reason="local Postgres (5435) not running")
def test_migration_up_and_down_on_postgres(monkeypatch):
    from alembic import command

    from cloud.db.migrate import _alembic_config

    name = f"mig_test_{uuid.uuid4().hex[:12]}"
    asyncio.run(_pg_admin(f'CREATE DATABASE "{name}"'))
    url = f"{PG_BASE}/{name}"
    # alembic/env.py prefers CLOUD_DATABASE_URL; conftest points it at SQLite.
    monkeypatch.setenv("CLOUD_DATABASE_URL", url)
    cfg = _alembic_config(url)
    baseline = {"token_hash", "agent_id", "created_at", "revoked_at"}
    try:
        # A database on the previous head, holding a hosted agent's token.
        command.upgrade(cfg, PREVIOUS)
        columns, indexes, revision = asyncio.run(_pg_token_table(url))
        assert (columns, revision) == (baseline, PREVIOUS)
        assert LINK_INDEX not in indexes
        asyncio.run(_pg_exec(
            url,
            "INSERT INTO users (id, google_sub, email, name, is_admin, created_at) VALUES "
            "('00000000-0000-0000-0000-0000000000a1', 'sub-mig', 'mig@example.com', 'Mig', false, now())",
            "INSERT INTO accounts (id, slug, name, plan, status, created_by, created_at) VALUES "
            "('00000000-0000-0000-0000-0000000000a2', 'mig', 'Mig', 'free', 'active', "
            "'00000000-0000-0000-0000-0000000000a1', now())",
            "INSERT INTO agents (id, account_id, creator_id, name, slug, status, created_at) VALUES "
            "('00000000-0000-0000-0000-0000000000a3', '00000000-0000-0000-0000-0000000000a2', "
            "'00000000-0000-0000-0000-0000000000a1', 'Mig', 'mig-agent', 'running', now())",
            "INSERT INTO gateway_tenant_tokens (token_hash, agent_id, created_at) VALUES "
            "('hash-hosted-1', '00000000-0000-0000-0000-0000000000a3', now()), "
            "('hash-hosted-2', '00000000-0000-0000-0000-0000000000a3', now())",
        ))

        # Up: four nullable columns, no backfill, the unique index.
        command.upgrade(cfg, MIGRATION)
        columns, indexes, revision = asyncio.run(_pg_token_table(url))
        assert (columns, revision) == (baseline | NEW_COLUMNS, MIGRATION)
        assert indexes.get(LINK_INDEX) is True
        # The ORM and the migrated table agree on this table's columns.
        assert columns == {c.name for c in GatewayTenantToken.__table__.columns}

        async def _after_upgrade() -> None:
            from sqlalchemy import text
            from sqlalchemy.ext.asyncio import create_async_engine

            engine = create_async_engine(url)
            try:
                async with engine.begin() as conn:
                    rows = (await conn.execute(text(
                        "SELECT label, last_used_at, expires_at, link_jti FROM gateway_tenant_tokens"
                    ))).all()
                    # Existing hosted tokens: all NULL, and two NULL link ids coexist.
                    assert rows == [(None, None, None, None)] * 2
                    await conn.execute(text(
                        "UPDATE gateway_tenant_tokens SET link_jti = 'jti-x' WHERE token_hash = 'hash-hosted-1'"
                    ))
                with pytest.raises(IntegrityError):
                    async with engine.begin() as conn:
                        await conn.execute(text(
                            "UPDATE gateway_tenant_tokens SET link_jti = 'jti-x' "
                            "WHERE token_hash = 'hash-hosted-2'"
                        ))
            finally:
                await engine.dispose()

        asyncio.run(_after_upgrade())

        # Down: back to the previous shape, the tokens themselves intact.
        command.downgrade(cfg, PREVIOUS)
        columns, indexes, revision = asyncio.run(_pg_token_table(url))
        assert (columns, revision) == (baseline, PREVIOUS)
        assert LINK_INDEX not in indexes

        async def _count() -> int:
            from sqlalchemy import text
            from sqlalchemy.ext.asyncio import create_async_engine

            engine = create_async_engine(url)
            try:
                async with engine.connect() as conn:
                    return (await conn.execute(text("SELECT count(*) FROM gateway_tenant_tokens"))).scalar_one()
            finally:
                await engine.dispose()

        assert asyncio.run(_count()) == 2

        # And up again.
        command.upgrade(cfg, "head")
        columns, indexes, _ = asyncio.run(_pg_token_table(url))
        assert NEW_COLUMNS <= columns and indexes.get(LINK_INDEX) is True
    finally:
        asyncio.run(_pg_admin(f'DROP DATABASE IF EXISTS "{name}" (FORCE)'))
