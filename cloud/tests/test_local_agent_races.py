"""Local agents: what two requests at the same moment do to one account or
one Mac. PostgreSQL only.

The rest of the suite runs on SQLite, where ``FOR UPDATE`` does nothing and
every request shares one connection, so it cannot show that a row lock
serializes anything. These tests run against the local Postgres
(localhost:5435), like test_billing_migrations.py, on a database migrated by
the real Alembic chain, and are skipped when it is not reachable.

How each race is made, without sleeping and hoping: the first request runs
until it has taken its lock and written, and is parked there, before its
commit. The second request is started and the test waits until Postgres itself
reports a backend waiting on a lock (``pg_stat_activity``). Only then is the
first request let go. A test whose second request never waits fails: nothing
serialized the two.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import socket
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from alembic import command
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from cloud.api import gateway_proxy
from cloud.billing import ledger, rating
from cloud.billing import worker as billing_worker
from cloud.billing.models import AgentCreditLimit, AgentLimitPeriod, BillingAccount, BillingHold
from cloud.billing.seed import seed_billing
from cloud.db.migrate import _alembic_config
from cloud.db.models import (
    Account,
    Agent,
    GatewayKey,
    GatewayModel,
    GatewayService,
    GatewayTenantToken,
    User,
)
from cloud.gateway import local_agents, local_limits
from cloud.gateway import tokens as gateway_tokens
from cloud.gateway.crypto import encrypt_key
from cloud.gateway.registry import default_names
from cloud.tests.conftest import device_headers, mac_link_body, mac_sign_in

PG_HOST, PG_PORT = "localhost", 5435
PG_BASE = f"postgresql+asyncpg://luna:luna@{PG_HOST}:{PG_PORT}"


def _pg_available() -> bool:
    try:
        with socket.create_connection((PG_HOST, PG_PORT), timeout=1):
            return True
    except OSError:
        return False


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not _pg_available(), reason="local Postgres (5435) not running"),
]

LINK = "/api/local-agents/link"
ROTATE = "/api/agent/local/rotate"
UNLINK = "/api/agent/local/unlink"
OTHER_DEVICE_ID = "0b6c1f52-3d0e-4a8b-8f1e-6f2f6c1d2e3f"


# ── A migrated Postgres database per test ─────────────────────────────────────

async def _pg_admin(*statements: str) -> None:
    engine = create_async_engine(f"{PG_BASE}/postgres", isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            for stmt in statements:
                await conn.execute(text(stmt))
    finally:
        await engine.dispose()


@pytest.fixture(scope="module")
def pg_template():
    """One database migrated to head by the Alembic chain; every test gets a
    copy of it, which is much faster than migrating each time."""
    name = f"race_tmpl_{uuid.uuid4().hex[:12]}"
    asyncio.run(_pg_admin(f'CREATE DATABASE "{name}"'))
    url = f"{PG_BASE}/{name}"
    try:
        # alembic/env.py prefers CLOUD_DATABASE_URL; conftest points it at SQLite.
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("CLOUD_DATABASE_URL", url)
            command.upgrade(_alembic_config(url), "head")
        yield name
    finally:
        asyncio.run(_pg_admin(f'DROP DATABASE IF EXISTS "{name}" (FORCE)'))


@pytest_asyncio.fixture
async def db_engine(pg_template):
    """Replaces conftest's SQLite engine for this module, so ``db_session``,
    ``_patch_db`` and every client built on them talk to Postgres, each
    request on a connection of its own."""
    name = f"race_{uuid.uuid4().hex[:12]}"
    await _pg_admin(f'CREATE DATABASE "{name}" TEMPLATE "{pg_template}"')
    engine = create_async_engine(f"{PG_BASE}/{name}", pool_size=10, max_overflow=10)
    try:
        yield engine
    finally:
        await engine.dispose()
        await _pg_admin(f'DROP DATABASE IF EXISTS "{name}" (FORCE)')


# ── Making two requests overlap ───────────────────────────────────────────────

class Park:
    """Wraps an async function. The first call runs it and then waits for
    ``release`` before it returns; later calls pass straight through."""

    def __init__(self, fn) -> None:
        self.fn = fn
        self.calls = 0
        self.parked = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, *args, **kwargs):
        self.calls += 1
        first = self.calls == 1
        out = await self.fn(*args, **kwargs)
        if first:
            self.parked.set()
            await self.release.wait()
        return out


async def _lock_waiters(engine) -> int:
    async with engine.connect() as conn:
        return (await conn.execute(text(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND wait_event_type = 'Lock'"
        ))).scalar_one()


async def _overlap(engine, park: Park, first, second):
    """Run ``first`` until it is parked inside its transaction, start
    ``second``, wait until Postgres reports a backend waiting on a lock, then
    let ``first`` go on to its commit. Returns both results, in that order."""
    t1 = asyncio.ensure_future(first)
    t2 = None
    try:
        await asyncio.wait_for(park.parked.wait(), timeout=10)
        t2 = asyncio.ensure_future(second)
        for _ in range(500):
            if await _lock_waiters(engine):
                break
            if t2.done():
                raise AssertionError("the second request finished without waiting: nothing serialized the two")
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("the second request never waited on a lock")
    finally:
        park.release.set()
        pending = [t for t in (t1, t2) if t is not None]
        if t2 is None:
            second.close()
        results = await asyncio.gather(*pending, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results[0], results[1]


# ── Reading the outcome, always from the database ─────────────────────────────

async def _local_agents(db) -> list:
    return (await db.execute(
        select(Agent.id, Agent.status, Agent.deleted_at, Agent.name)
        .where(Agent.runtime_kind == local_agents.LOCAL_RUNTIME_KIND)
        .order_by(Agent.created_at, Agent.id)
    )).all()


async def _live_token_hashes(db, agent_id) -> set[str]:
    rows = (await db.execute(
        select(GatewayTenantToken.token_hash, GatewayTenantToken.expires_at)
        .where(GatewayTenantToken.agent_id == agent_id, GatewayTenantToken.revoked_at.is_(None))
    )).all()
    now = datetime.now(timezone.utc)
    return {h for h, expires_at in rows if expires_at is None or expires_at > now}


async def _token_rows(db, agent_id) -> int:
    return len((await db.execute(
        select(GatewayTenantToken.token_hash).where(GatewayTenantToken.agent_id == agent_id)
    )).all())


def _hash(raw: str) -> str:
    return gateway_tokens._hash(raw)


@pytest_asyncio.fixture
async def signed_in(anon_client, db_session, local_agent_policy, mac_identity):
    """``code, account_id, user_id = await signed_in(**policy)``: the feature
    on, one person signed in on a Mac, the account's billing row present (as
    it is for any account that was ever given or sold credits)."""
    async def _go(*, billing_row: bool = True, **policy):
        await local_agent_policy(enabled=True, **policy)
        code = (await mac_sign_in(anon_client))["code"]
        account_id, user_id = (await db_session.execute(
            select(Account.id, Account.created_by)
        )).one()
        if billing_row:
            await ledger.ensure_billing_account(db_session, account_id)
        await db_session.commit()
        return code, account_id, user_id

    return _go


async def _linked(anon_client, signed_in, **policy):
    """A Mac linked the ordinary way, one request at a time."""
    code, account_id, user_id = await signed_in(**policy)
    r = await anon_client.post(LINK, json=mac_link_body(code))
    assert r.status_code == 200, r.text
    out = r.json()
    return out["credential"]["token"], uuid.UUID(out["agent"]["id"]), account_id, user_id


# ── Link ──────────────────────────────────────────────────────────────────────

async def test_one_code_presented_twice_at_once_links_one_mac_and_refuses_the_other(
    anon_client, db_session, db_engine, signed_in, monkeypatch,
):
    code, _account_id, _user_id = await signed_in()
    park = Park(local_agents.build_local_bundle)
    monkeypatch.setattr(local_agents, "build_local_bundle", park)

    body = mac_link_body(code)
    first, second = await _overlap(
        db_engine, park, anon_client.post(LINK, json=body), anon_client.post(LINK, json=body),
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 409, second.text
    assert second.json()["detail"]["code"] == "code_already_used"
    agents = await _local_agents(db_session)
    assert len(agents) == 1
    agent_id = agents[0].id
    assert str(agent_id) == first.json()["agent"]["id"]
    # One token was minted for the code, and it is the one that was answered.
    assert await _token_rows(db_session, agent_id) == 1
    assert await _live_token_hashes(db_session, agent_id) == {_hash(first.json()["credential"]["token"])}


async def test_one_code_twice_at_once_on_an_account_that_has_no_billing_row_yet(
    anon_client, db_session, db_engine, signed_in, monkeypatch,
):
    """The lock that serializes links is the account's billing row. An account
    that never had one gets it from the first link; the second request must
    then wait for that row and lock it, not fail on it."""
    code, account_id, _user_id = await signed_in(billing_row=False)
    # Sign-up itself makes the billing row today; an account from before
    # billing existed may have none. Take it away to stand in for one.
    await db_session.execute(text("DELETE FROM account_balance_projections WHERE account_id = :a"), {"a": account_id})
    await db_session.execute(text("DELETE FROM billing_accounts WHERE account_id = :a"), {"a": account_id})
    await db_session.commit()
    assert (await db_session.execute(
        select(BillingAccount.account_id).where(BillingAccount.account_id == account_id)
    )).first() is None
    await db_session.commit()
    park = Park(local_agents.build_local_bundle)
    monkeypatch.setattr(local_agents, "build_local_bundle", park)

    body = mac_link_body(code)
    first, second = await _overlap(
        db_engine, park, anon_client.post(LINK, json=body), anon_client.post(LINK, json=body),
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 409, second.text
    assert second.json()["detail"]["code"] == "code_already_used"
    agents = await _local_agents(db_session)
    assert len(agents) == 1
    assert await _token_rows(db_session, agents[0].id) == 1


async def test_the_cap_on_macs_holds_when_two_macs_link_at_once(
    anon_client, db_session, db_engine, signed_in, monkeypatch,
):
    code_a, _account_id, _user_id = await signed_in(max_per_account=1)
    code_b = (await mac_sign_in(anon_client))["code"]
    park = Park(local_agents.build_local_bundle)
    monkeypatch.setattr(local_agents, "build_local_bundle", park)

    first, second = await _overlap(
        db_engine, park,
        anon_client.post(LINK, json=mac_link_body(code_a)),
        anon_client.post(LINK, json=mac_link_body(code_b, device_id=OTHER_DEVICE_ID, label="Second Mac")),
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 409, second.text
    detail = second.json()["detail"]
    assert detail["code"] == "local_agent_limit" and detail["limit"] == 1
    # The refusal already names the Mac that took the place.
    assert [d["agent_id"] for d in detail["devices"]] == [first.json()["agent"]["id"]]
    assert len(await _local_agents(db_session)) == 1


async def test_two_sign_ins_on_one_mac_at_once_make_one_row_with_one_live_token(
    anon_client, db_session, db_engine, signed_in, monkeypatch,
):
    code_a, _account_id, _user_id = await signed_in()
    code_b = (await mac_sign_in(anon_client))["code"]
    park = Park(local_agents.build_local_bundle)
    monkeypatch.setattr(local_agents, "build_local_bundle", park)

    first, second = await _overlap(
        db_engine, park,
        anon_client.post(LINK, json=mac_link_body(code_a)),
        anon_client.post(LINK, json=mac_link_body(code_b)),
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert (first.json()["created"], second.json()["created"]) == (True, False)
    agents = await _local_agents(db_session)
    assert len(agents) == 1 and agents[0].status == local_agents.STATUS_LINKED
    assert second.json()["agent"]["id"] == first.json()["agent"]["id"] == str(agents[0].id)
    # The later sign-in killed the earlier one's token.
    assert await _live_token_hashes(db_session, agents[0].id) == {_hash(second.json()["credential"]["token"])}


# ── Rotate, disconnect ────────────────────────────────────────────────────────

async def test_two_rotates_at_once_leave_the_asking_token_and_one_new_one(
    anon_client, db_session, db_engine, signed_in, monkeypatch,
):
    token, agent_id, _account_id, _user_id = await _linked(anon_client, signed_in)
    park = Park(gateway_tokens.issue_token)
    monkeypatch.setattr(gateway_tokens, "issue_token", park)

    first, second = await _overlap(
        db_engine, park,
        anon_client.post(ROTATE, headers=device_headers(token)),
        anon_client.post(ROTATE, headers=device_headers(token)),
    )

    # The old token is within its grace period, so the second rotate is served
    # too. It ran after the first and revoked the token the first one minted.
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    lost, kept = first.json()["credential"]["token"], second.json()["credential"]["token"]
    assert await _live_token_hashes(db_session, agent_id) == {_hash(token), _hash(kept)}
    assert (await gateway_tokens.inspect_token(db_session, lost)).revoked is True
    assert await _token_rows(db_session, agent_id) == 3
    # The asking token dies on its own at the end of the grace period.
    old = await gateway_tokens.inspect_token(db_session, token)
    assert old.expires_at <= datetime.now(timezone.utc) + timedelta(seconds=600)


async def _disconnect(how: str, anon_client, session_client, token, agent_id, account_id, user_id):
    """The request that disconnects the Mac, not yet sent."""
    if how == "device":
        return anon_client.post(UNLINK, headers=device_headers(token))
    owner = await session_client(user_id, account_id)
    return owner.post(f"/api/local-agents/{agent_id}/revoke")


@pytest.mark.parametrize("how", ["dashboard", "device"])
async def test_a_rotate_that_waits_behind_a_disconnect_mints_nothing(
    anon_client, db_session, db_engine, signed_in, session_client, monkeypatch, how,
):
    token, agent_id, account_id, user_id = await _linked(anon_client, signed_in)
    park = Park(local_agents.unlink_agent)
    monkeypatch.setattr(local_agents, "unlink_agent", park)

    disconnect, rotate = await _overlap(
        db_engine, park,
        await _disconnect(how, anon_client, session_client, token, agent_id, account_id, user_id),
        anon_client.post(ROTATE, headers=device_headers(token)),
    )

    assert disconnect.status_code == 200, disconnect.text
    # The rotate read whose token it was before the disconnect committed, and
    # judged the token only after it held the row.
    assert rotate.status_code == 401, rotate.text
    assert rotate.json()["detail"]["code"] == "token_revoked"
    assert await _live_token_hashes(db_session, agent_id) == set()
    assert await _token_rows(db_session, agent_id) == 1
    assert (await _local_agents(db_session))[0].status == local_agents.STATUS_UNLINKED


@pytest.mark.parametrize("how", ["dashboard", "device"])
async def test_a_disconnect_that_waits_behind_a_rotate_also_kills_the_new_token(
    anon_client, db_session, db_engine, signed_in, session_client, monkeypatch, how,
):
    token, agent_id, account_id, user_id = await _linked(anon_client, signed_in)
    park = Park(gateway_tokens.issue_token)
    monkeypatch.setattr(gateway_tokens, "issue_token", park)

    rotate, disconnect = await _overlap(
        db_engine, park,
        anon_client.post(ROTATE, headers=device_headers(token)),
        await _disconnect(how, anon_client, session_client, token, agent_id, account_id, user_id),
    )

    assert rotate.status_code == 200, rotate.text
    assert disconnect.status_code == 200, disconnect.text
    assert await _token_rows(db_session, agent_id) == 2
    assert await _live_token_hashes(db_session, agent_id) == set()
    assert await gateway_tokens.verify_token(db_session, rotate.json()["credential"]["token"]) is None
    assert (await _local_agents(db_session))[0].status == local_agents.STATUS_UNLINKED


async def test_a_sign_in_that_waits_behind_a_disconnect_ends_linked_with_its_own_token(
    anon_client, db_session, db_engine, signed_in, session_client, monkeypatch,
):
    token, agent_id, account_id, user_id = await _linked(anon_client, signed_in)
    code = (await mac_sign_in(anon_client))["code"]
    park = Park(local_agents.unlink_agent)
    monkeypatch.setattr(local_agents, "unlink_agent", park)

    disconnect, link = await _overlap(
        db_engine, park,
        await _disconnect("dashboard", anon_client, session_client, token, agent_id, account_id, user_id),
        anon_client.post(LINK, json=mac_link_body(code)),
    )

    assert disconnect.status_code == 200, disconnect.text
    assert link.status_code == 200, link.text
    # The sign-in came last: the Mac is linked and holds the only live token.
    agents = await _local_agents(db_session)
    assert len(agents) == 1 and agents[0].status == local_agents.STATUS_LINKED
    assert await _live_token_hashes(db_session, agent_id) == {_hash(link.json()["credential"]["token"])}


async def test_a_disconnect_that_waits_behind_a_sign_in_ends_unlinked_with_no_token(
    anon_client, db_session, db_engine, signed_in, session_client, monkeypatch,
):
    token, agent_id, account_id, user_id = await _linked(anon_client, signed_in)
    code = (await mac_sign_in(anon_client))["code"]
    park = Park(local_agents.build_local_bundle)
    monkeypatch.setattr(local_agents, "build_local_bundle", park)

    link, disconnect = await _overlap(
        db_engine, park,
        anon_client.post(LINK, json=mac_link_body(code)),
        await _disconnect("dashboard", anon_client, session_client, token, agent_id, account_id, user_id),
    )

    assert link.status_code == 200, link.text
    assert disconnect.status_code == 200, disconnect.text
    assert (await _local_agents(db_session))[0].status == local_agents.STATUS_UNLINKED
    assert await _live_token_hashes(db_session, agent_id) == set()


async def test_a_removal_that_waits_behind_a_rotate_also_kills_the_new_token(
    anon_client, db_session, db_engine, signed_in, session_client, monkeypatch,
):
    token, agent_id, account_id, user_id = await _linked(anon_client, signed_in)
    owner = await session_client(user_id, account_id)
    park = Park(gateway_tokens.issue_token)
    monkeypatch.setattr(gateway_tokens, "issue_token", park)

    rotate, removal = await _overlap(
        db_engine, park,
        anon_client.post(ROTATE, headers=device_headers(token)),
        owner.delete(f"/api/agents/{agent_id}"),
    )

    assert rotate.status_code == 200, rotate.text
    assert removal.status_code == 200, removal.text
    row = (await _local_agents(db_session))[0]
    assert row.deleted_at is not None and row.status == local_agents.STATUS_UNLINKED
    # Removing a Mac leaves no token alive, the one minted a moment ago
    # included. The removal takes no lock of its own: it writes the tombstone
    # before it reads the tokens, and that write waits for the rotate's row.
    assert await _token_rows(db_session, agent_id) == 2
    assert await _live_token_hashes(db_session, agent_id) == set()


async def test_a_sign_in_that_waits_behind_a_removal_links_a_new_row(
    anon_client, db_session, db_engine, signed_in, session_client, monkeypatch,
):
    _token, agent_id, account_id, user_id = await _linked(anon_client, signed_in, max_per_account=1)
    owner = await session_client(user_id, account_id)
    code = (await mac_sign_in(anon_client))["code"]
    park = Park(local_agents.unlink_agent)
    monkeypatch.setattr(local_agents, "unlink_agent", park)

    removal, link = await _overlap(
        db_engine, park,
        owner.delete(f"/api/agents/{agent_id}"),
        anon_client.post(LINK, json=mac_link_body(code)),
    )

    assert removal.status_code == 200, removal.text
    # The removed row stays removed and does not count against the cap of 1.
    assert link.status_code == 200, link.text
    assert link.json()["created"] is True and link.json()["agent"]["id"] != str(agent_id)
    old, new = await _local_agents(db_session)
    assert (old.id, old.status) == (agent_id, local_agents.STATUS_UNLINKED) and old.deleted_at is not None
    assert (new.status, new.deleted_at) == (local_agents.STATUS_LINKED, None)
    assert await _live_token_hashes(db_session, agent_id) == set()
    assert await _live_token_hashes(db_session, new.id) == {_hash(link.json()["credential"]["token"])}


# ── The daily limit under two metered requests ────────────────────────────────

NOW = datetime(2026, 7, 14, 12, 0, 0, tzinfo=timezone.utc)
POOL_KEY = "pool-" + secrets.token_urlsafe(18)
_PAYLOAD = {
    "id": "msg_x", "model": "claude-opus-4-6",
    "content": [{"type": "text", "text": "a completion"}],
    # No more than the request allowed, so the charge stays within the estimate.
    "usage": {"input_tokens": 20, "output_tokens": 100},
}
_MSG_BODY = json.dumps({
    "model": "claude-opus-4-6", "max_tokens": 100,
    "messages": [{"role": "user", "content": "a prompt"}],
})


async def _call(client, token):
    return await client.post(
        "/proxy/anthropic/v1/messages", content=_MSG_BODY,
        headers={"x-api-key": token, "content-type": "application/json"},
    )


async def _settle(db) -> None:
    while await billing_worker.run_once(db, worker_id="test"):
        await db.commit()
    await db.commit()


async def test_two_metered_requests_at_once_cannot_both_pass_a_daily_limit_that_fits_one(
    anon_client, db_session, db_engine, signed_in, monkeypatch,
):
    upstream_calls: list[str] = []

    async def _upstream(request: httpx.Request) -> httpx.Response:
        upstream_calls.append(str(request.url))
        return httpx.Response(200, json=_PAYLOAD, headers={"request-id": "req_up1"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(_upstream))
    monkeypatch.setattr(gateway_proxy, "_get_client", lambda: client)

    async def _noop(*_args, **_kwargs):
        return None
    # The proxy's two fire-and-forget writes are not what is raced here.
    monkeypatch.setattr(gateway_proxy, "_mark_key_used_bg", _noop)
    monkeypatch.setattr(gateway_proxy, "_record_token_use", _noop)
    rating.invalidate_rating_caches()

    db_session.add(GatewayService(
        slug="anthropic", display_name="Anthropic", upstream_url="http://upstream.test",
        auth_style="header:x-api-key", **default_names("anthropic"),
    ))
    await db_session.flush()               # the key's foreign key needs the service row
    db_session.add(GatewayKey(
        service_slug="anthropic", scope="global", priority=1,
        api_key_enc=encrypt_key(POOL_KEY), label="main", is_active=True,
    ))
    db_session.add(GatewayModel(
        provider="anthropic", model="claude-opus-4-6", kinds=["reasoning"], aliases=["opus"], enabled=True,
    ))
    await db_session.commit()
    token, agent_id, account_id, _user_id = await _linked(
        anon_client, signed_in, default_daily_limit_credits=1_000_000, trial_default_daily_limit_credits=1_000_000,
    )
    await seed_billing(db_session)
    await ledger.create_grant(
        db_session, account_id=account_id, source_type="gift", source_key=f"test:{uuid.uuid4()}",
        credits=10_000, visible_category="gift", effective_at=NOW - timedelta(days=1), expires_at=None, now=NOW,
    )
    await db_session.commit()

    # One request alone, to learn what a request of this size reserves.
    assert (await _call(anon_client, token)).status_code == 200
    await _settle(db_session)
    estimate = (await db_session.execute(select(BillingHold.estimated_credits))).scalar_one()
    assert estimate > 0
    used = (await db_session.execute(
        select(AgentLimitPeriod.settled_credits + AgentLimitPeriod.open_exposure_credits)
        .where(AgentLimitPeriod.agent_id == agent_id, AgentLimitPeriod.period_kind == "daily")
    )).scalar_one()
    # Room for exactly one more request of this size, not two.
    limit = used + estimate
    limits = await db_session.get(AgentCreditLimit, agent_id, populate_existing=True)
    limits.daily_limit_credits = limit
    await db_session.commit()

    park = Park(ledger.authorize)
    monkeypatch.setattr(ledger, "authorize", park)
    try:
        first, second = await _overlap(
            db_engine, park, _call(anon_client, token), _call(anon_client, token),
        )
    finally:
        await client.aclose()

    assert first.status_code == 200, first.text
    assert second.status_code == 402, second.text
    assert second.json()["error"]["code"] == "luna_daily_limit"
    assert len(upstream_calls) == 2          # the one alone, and the one that fitted
    assert len((await db_session.execute(select(BillingHold.id))).all()) == 2
    await _settle(db_session)
    spent = (await db_session.execute(
        select(AgentLimitPeriod.settled_credits + AgentLimitPeriod.open_exposure_credits)
        .where(AgentLimitPeriod.agent_id == agent_id, AgentLimitPeriod.period_kind == "daily")
    )).scalar_one()
    # Two requests were charged in all: the one alone and the one that fitted.
    assert spent == 2 * used
    assert spent <= limit
    assert local_limits.in_flight(agent_id) == 0
