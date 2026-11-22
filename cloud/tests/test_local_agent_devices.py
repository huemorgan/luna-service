"""/api/agent/local/*: what a linked Mac can ask with its gateway token:
status, config, rotate, unlink. Also the ``credits`` object of the link
response, which is the same object status returns."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select

from cloud.api import local_agent_routes
from cloud.billing import ledger, rating
from cloud.billing.models import AgentCreditLimit, AgentHostingPeriod, AgentLimitPeriod, BillingJob
from cloud.billing.seed import seed_billing
from cloud.db.models import Account, Agent, GatewayTenantToken, User
from cloud.gateway import local_agents as la
from cloud.gateway import tokens
from cloud.tests.conftest import (
    billed_call,
    device_headers,
    mac_link,
    mac_link_body,
    mac_sign_in,
)

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 11, 22, 10, 0, 0, tzinfo=timezone.utc)
DAY = datetime(2026, 11, 22, tzinfo=timezone.utc)
STATUS, CONFIG = ("GET", "/api/agent/local/status"), ("GET", "/api/agent/local/config")
ROTATE, UNLINK = ("POST", "/api/agent/local/rotate"), ("POST", "/api/agent/local/unlink")
ROUTES = [STATUS, CONFIG, ROTATE, UNLINK]
# Every route but unlink: giving access up is never refused for these reasons.
STAYING = [STATUS, CONFIG, ROTATE]


@pytest.fixture(autouse=True)
def _fresh_rating_caches():
    rating.invalidate_rating_caches()
    yield
    rating.invalidate_rating_caches()


@pytest.fixture
def clock(monkeypatch):
    """Set the clock tokens and the local-agent routes read."""
    def _set(when: datetime) -> None:
        monkeypatch.setattr(tokens, "_now", lambda: when)
    _set(NOW)
    return _set


@pytest_asyncio.fixture
async def on(local_agent_policy, mac_identity):
    """The feature switched on, with the stand-in identity provider."""
    await local_agent_policy(enabled=True)
    return local_agent_policy


@pytest_asyncio.fixture
async def device(anon_client, on, clock):
    """A Mac linked at NOW."""
    r = await mac_link(anon_client)
    assert r.status_code == 200, r.text
    out = r.json()
    token = out["credential"]["token"]
    return SimpleNamespace(
        out=out, token=token, headers=device_headers(token),
        agent_id=uuid.UUID(out["agent"]["id"]), account_id=uuid.UUID(out["account"]["id"]),
    )


async def _call(http, route, token=None, **kwargs):
    method, path = route
    headers = {**(device_headers(token) if token else {}), **kwargs.pop("headers", {})}
    return await http.request(method, path, headers=headers, **kwargs)


def _code(r) -> tuple[int, str]:
    detail = r.json()["detail"]
    assert set(detail) == {"code", "message"} and detail["message"], detail
    return r.status_code, detail["code"]


async def _agent(db, agent_id) -> Agent:
    return (await db.execute(
        select(Agent).where(Agent.id == agent_id).execution_options(populate_existing=True)
    )).scalar_one()


async def _token_rows(db) -> list[GatewayTenantToken]:
    return list((await db.execute(
        select(GatewayTenantToken).execution_options(populate_existing=True)
    )).scalars().all())


# ── Status ────────────────────────────────────────────────────────────────────


async def test_status_says_who_the_mac_is_and_what_it_may_spend(anon_client, device, clock):
    clock(NOW + timedelta(minutes=5))
    r = await _call(anon_client, STATUS, device.token)
    assert r.status_code == 200, r.text
    out, linked = r.json(), device.out

    assert set(out) == {
        "agent", "account", "credential", "credits", "billing", "config_version", "urls",
        "server_time",
    }
    assert out["agent"] == linked["agent"]
    assert out["agent"]["status"] == "linked"
    # The person who signed in on this Mac.
    assert out["account"] == linked["account"]
    assert out["account"]["email"] == "mac.user@example.com"
    # The credential is described, never repeated.
    assert out["credential"] == {
        **{k: v for k, v in linked["credential"].items() if k != "token"},
        "last_used_at": None,
    }
    assert out["credential"]["expires_at"] == "2027-02-20T10:00:00Z"
    assert out["config_version"] == linked["config"]["version"]
    assert out["billing"] == {"mode": "enforce", "payments_enabled": False}
    assert out["urls"] == linked["urls"]
    assert out["server_time"] == "2026-11-22T10:05:00Z"
    # Billing is not seeded here: no gift, so nothing to spend.
    assert out["credits"] == {
        "balance_credits": 0,
        "today_credits": 0,
        "month_credits": 0,
        "account_today_credits": 0,
        "daily_limit_credits": 200,          # trial_default_daily_limit_credits
        "monthly_limit_credits": None,
        "daily_resets_at": "2026-11-23T00:00:00Z",
        "monthly_resets_at": "2026-12-01T00:00:00Z",
        "low_balance_credits": 200,
        "state": "exhausted",
        "usd_per_credit": 0.01,
    }

    assert r.headers["cache-control"] == "no-store"
    assert "set-cookie" not in r.headers
    assert "lsv1-" not in r.text and device.token not in r.text


async def test_link_returns_the_same_credits_object_as_status(anon_client, device):
    assert "credits" in device.out
    status = (await _call(anon_client, STATUS, device.token)).json()
    assert device.out["credits"] == status["credits"]


async def test_status_reads_only(anon_client, device, db_session):
    before = [(t.token_hash, t.last_used_at, t.expires_at, t.revoked_at) for t in await _token_rows(db_session)]
    for _ in range(2):
        assert (await _call(anon_client, STATUS, device.token)).status_code == 200
    after = [(t.token_hash, t.last_used_at, t.expires_at, t.revoked_at) for t in await _token_rows(db_session)]
    assert after == before


@pytest.mark.parametrize("route", ROUTES)
async def test_every_route_is_also_served_under_proxy_and_takes_the_token_header(
    anon_client, device, route,
):
    method, path = route
    r = await anon_client.request(
        method, "/proxy" + path, headers={"X-Luna-Gateway-Token": device.token},
    )
    assert r.status_code == 200, r.text


async def test_status_credits_follow_usage_balance_and_limits(
    anon_client, on, clock, db_session, admin_user,
):
    await seed_billing(db_session)
    await db_session.commit()
    out = (await mac_link(anon_client)).json()      # sign-up gift: 1,800 credits
    token = out["credential"]["token"]
    agent_id, account_id = uuid.UUID(out["agent"]["id"]), uuid.UUID(out["account"]["id"])
    assert out["credits"]["balance_credits"] == 1800 and out["credits"]["state"] == "ok"

    hosted = Agent(account_id=account_id, creator_id=admin_user.id, name="Hosted",
                   slug="mac-user-hosted", status="running", runtime_kind="fly-machine")
    db_session.add(hosted)
    await db_session.flush()
    db_session.add_all([
        *billed_call(account_id, agent_id, "op-1", 40, DAY + timedelta(hours=1)),
        *billed_call(account_id, agent_id, "op-2", 18, DAY + timedelta(hours=2), attempts=2),
        *billed_call(account_id, agent_id, "op-3", 300, DAY - timedelta(days=3)),    # this month
        *billed_call(account_id, agent_id, "op-4", 999, DAY - timedelta(days=40)),   # before it
        *billed_call(account_id, hosted.id, "op-5", 33, DAY + timedelta(hours=3)),   # another Luna
    ])
    await db_session.commit()

    credits = (await _call(anon_client, STATUS, token)).json()["credits"]
    assert (credits["today_credits"], credits["month_credits"]) == (58, 358)
    assert credits["account_today_credits"] == 91
    assert (credits["daily_limit_credits"], credits["monthly_limit_credits"]) == (200, None)
    assert (credits["balance_credits"], credits["state"]) == (1800, "ok")

    # What the gateway meters against the daily limit: settled plus open holds.
    db_session.add(AgentLimitPeriod(
        agent_id=agent_id, period_kind="daily", period_start=DAY,
        period_end=DAY + timedelta(days=1), settled_credits=150, open_exposure_credits=50,
    ))
    await db_session.commit()
    credits = (await _call(anon_client, STATUS, token)).json()["credits"]
    assert (credits["today_credits"], credits["state"]) == (58, "daily_limit")

    # The owner raises the daily limit and sets a monthly one below the month's spend.
    limits = await db_session.get(AgentCreditLimit, agent_id)
    limits.daily_limit_credits, limits.monthly_limit_credits = 5000, 358
    await db_session.commit()
    credits = (await _call(anon_client, STATUS, token)).json()["credits"]
    assert (credits["monthly_limit_credits"], credits["state"]) == (358, "monthly_limit")

    limits.monthly_limit_credits = None
    await db_session.commit()
    await on(low_balance_credits=1800)
    assert (await _call(anon_client, STATUS, token)).json()["credits"]["state"] == "low"

    # Tomorrow the day starts again.
    clock(NOW + timedelta(days=1))
    credits = (await _call(anon_client, STATUS, token)).json()["credits"]
    assert (credits["today_credits"], credits["month_credits"]) == (0, 358)
    assert credits["daily_resets_at"] == "2026-11-24T00:00:00Z"


@pytest.mark.parametrize("values, expected", [
    (dict(balance=1000), "ok"),
    (dict(balance=201), "ok"),
    (dict(balance=200), "low"),
    (dict(balance=1), "low"),
    (dict(balance=0), "exhausted"),
    (dict(balance=-5), "exhausted"),
    (dict(balance=1000, today=499, daily_limit=500), "ok"),
    (dict(balance=1000, today=500, daily_limit=500), "daily_limit"),
    (dict(balance=1000, today=0, daily_limit=0), "daily_limit"),
    (dict(balance=1000, month=900, monthly_limit=900), "monthly_limit"),
    # Order: exhausted, daily, monthly, low.
    (dict(balance=0, today=500, daily_limit=500, month=900, monthly_limit=900), "exhausted"),
    (dict(balance=100, today=500, daily_limit=500, month=900, monthly_limit=900), "daily_limit"),
    (dict(balance=100, month=900, monthly_limit=900), "monthly_limit"),
])
async def test_credits_state(values, expected):
    args = dict(balance=0, today=0, month=0, daily_limit=None, monthly_limit=None)
    assert local_agent_routes.credits_state(**{**args, **values}, policy=la.DEFAULT_POLICY) == expected


async def test_credits_state_uses_the_overdraft_floor_of_the_policy():
    policy = la.effective_policy({"overdraft_floor_credits": 100, "low_balance_credits": 0})
    args = dict(today=0, month=0, daily_limit=None, monthly_limit=None, policy=policy)
    assert local_agent_routes.credits_state(balance=-99, **args) == "low"
    assert local_agent_routes.credits_state(balance=-100, **args) == "exhausted"
    assert local_agent_routes.credits_state(balance=1, **args) == "ok"


async def test_status_names_whoever_signed_in_last_on_that_mac(
    anon_client, on, clock, mac_identity, db_session,
):
    """Two members of one account, one Mac: the second sign-in is who the Mac
    is signed in as, although the first one created the row."""
    first = (await mac_link(anon_client)).json()
    account_id = uuid.UUID(first["account"]["id"])

    mac_identity.sign_in_as("mac-sub-2", "second.person@example.com", "Second Person")
    code = (await mac_sign_in(anon_client))["code"]      # creates the second user
    second_user = (await db_session.execute(
        select(User).where(User.email == "second.person@example.com")
    )).scalar_one()
    # Hand-off code of the second user for the first user's account, which
    # the second user has joined.
    from cloud.api import auth_routes
    from cloud.db.models import Membership

    db_session.add(Membership(account_id=account_id, user_id=second_user.id, role="member"))
    await db_session.commit()
    data = auth_routes.load_mac_handoff(code)
    code = auth_routes._signer(auth_routes.MAC_HANDOFF_SALT).dumps(
        {**data, "a": str(account_id), "j": "second-sign-in"}
    )
    r = await anon_client.post("/api/local-agents/link", json=mac_link_body(code))
    assert r.status_code == 200, r.text
    again = r.json()
    assert (again["created"], again["agent"]["id"]) == (False, first["agent"]["id"])

    agent = await _agent(db_session, uuid.UUID(first["agent"]["id"]))
    assert agent.creator_id != second_user.id
    assert agent.config_overrides["local"]["linked_by"] == str(second_user.id)
    status = (await _call(anon_client, STATUS, again["credential"]["token"])).json()
    assert status["account"]["email"] == "second.person@example.com"
    assert status["account"]["user_name"] == "Second Person"

    # A row from before the linking user was recorded falls back to its creator.
    overrides = dict(agent.config_overrides)
    overrides["local"] = {k: v for k, v in overrides["local"].items() if k != "linked_by"}
    agent.config_overrides = overrides
    await db_session.commit()
    status = (await _call(anon_client, STATUS, again["credential"]["token"])).json()
    assert status["account"]["email"] == "mac.user@example.com"


# ── Config ────────────────────────────────────────────────────────────────────


async def test_config_returns_the_bundle_with_its_version_as_etag(anon_client, device):
    r = await _call(anon_client, CONFIG, device.token)
    assert r.status_code == 200, r.text
    assert r.json() == {"config": device.out["config"]}
    version = device.out["config"]["version"]
    assert r.headers["etag"] == f'"{version}"'
    assert r.headers["cache-control"] == "private, no-cache"
    assert "lsv1-" not in r.text


async def test_config_answers_304_when_the_mac_already_has_this_version(anon_client, device, on):
    version = device.out["config"]["version"]
    etag = f'"{version}"'
    for sent in (etag, version, f"W/{etag}", f'"sha256:other", {etag}', "*"):
        r = await _call(anon_client, CONFIG, device.token, headers={"If-None-Match": sent})
        assert r.status_code == 304, sent
        assert r.content == b"" and r.headers["etag"] == etag

    for sent in ('"sha256:other"', "", etag[:-2] + '"'):
        r = await _call(anon_client, CONFIG, device.token, headers={"If-None-Match": sent})
        assert r.status_code == 200, sent
        assert r.json()["config"]["version"] == version

    # The policy changes what a Mac receives: a new version, so no more 304.
    await on(host_name="Other credits")
    r = await _call(anon_client, CONFIG, device.token, headers={"If-None-Match": etag})
    assert r.status_code == 200
    new = r.json()["config"]
    assert new["host_name"] == "Other credits" and new["version"] != version
    assert r.headers["etag"] == f'"{new["version"]}"'
    # Status announces the change without sending the bundle.
    status = (await _call(anon_client, STATUS, device.token)).json()
    assert status["config_version"] == new["version"]


async def test_config_304_still_needs_a_valid_token(anon_client, device):
    etag = f'"{device.out["config"]["version"]}"'
    r = await anon_client.get("/api/agent/local/config", headers={"If-None-Match": etag})
    assert _code(r) == (401, "token_missing")
    r = await _call(anon_client, CONFIG, "lsv1-nobody-issued-this", headers={"If-None-Match": etag})
    assert _code(r) == (401, "token_unknown")


# ── Rotate ────────────────────────────────────────────────────────────────────


async def test_rotate_mints_a_full_lifetime_token_and_leaves_the_old_one_a_grace_period(
    anon_client, device, clock, db_session,
):
    stray = await tokens.issue_token(db_session, device.agent_id, revoke_existing=False, label="stray")
    await db_session.commit()
    later = NOW + timedelta(days=61)          # past refresh_after (day 60)
    clock(later)

    r = await _call(anon_client, ROTATE, device.token)
    assert r.status_code == 200, r.text
    out = r.json()
    assert set(out) == {"credential", "previous_token_expires_at"}
    cred = out["credential"]
    assert set(cred) == {"token", "token_id", "label", "created_at", "expires_at", "refresh_after"}
    new = cred["token"]
    assert new.startswith("lsv1-") and new != device.token
    assert r.text.count("lsv1-") == 1
    assert r.headers["cache-control"] == "no-store" and "set-cookie" not in r.headers
    assert cred["expires_at"] == la.iso_utc(later + timedelta(days=90))
    assert cred["refresh_after"] == la.iso_utc(later + timedelta(days=60))
    assert cred["label"] == "Studio MacBook"
    assert out["previous_token_expires_at"] == la.iso_utc(later + timedelta(seconds=600))

    # Both verify now; every other token of the device is gone.
    assert await tokens.verify_token(db_session, new) == device.agent_id
    assert await tokens.verify_token(db_session, device.token) == device.agent_id
    assert await tokens.verify_token(db_session, stray) is None
    live = await tokens.list_live_tokens(db_session, device.agent_id)
    assert {t.token_hash[:12] for t in live} == {cred["token_id"], device.out["credential"]["token_id"]}
    row = next(t for t in await _token_rows(db_session) if t.token_hash[:12] == cred["token_id"])
    assert row.link_jti is None and row.label == "Studio MacBook" and new not in row.token_hash

    # Inside the grace period the old token still works everywhere.
    clock(later + timedelta(seconds=599))
    assert (await _call(anon_client, STATUS, device.token)).status_code == 200
    # Then it dies on its own.
    clock(later + timedelta(seconds=600))
    assert _code(await _call(anon_client, STATUS, device.token)) == (401, "token_expired")
    assert await tokens.verify_token(db_session, device.token) is None
    status = await _call(anon_client, STATUS, new)
    assert status.status_code == 200
    assert status.json()["credential"]["token_id"] == cred["token_id"]
    assert [t.token_hash[:12] for t in await tokens.list_live_tokens(db_session, device.agent_id)] == [
        cred["token_id"]
    ]


async def test_rotate_again_with_the_old_token_replaces_the_answer_that_was_lost(
    anon_client, device, clock, db_session,
):
    """The Mac crashed before it stored the new token: the old one is still
    good for the grace period, and asking again must leave two live tokens,
    not three, without stretching the old token's life."""
    first = (await _call(anon_client, ROTATE, device.token)).json()
    clock(NOW + timedelta(seconds=300))
    second = (await _call(anon_client, ROTATE, device.token)).json()

    assert second["previous_token_expires_at"] == first["previous_token_expires_at"] == la.iso_utc(
        NOW + timedelta(seconds=600)
    )
    assert await tokens.verify_token(db_session, first["credential"]["token"]) is None
    assert await tokens.verify_token(db_session, second["credential"]["token"]) == device.agent_id
    live = await tokens.list_live_tokens(db_session, device.agent_id)
    assert {t.token_hash[:12] for t in live} == {
        device.out["credential"]["token_id"], second["credential"]["token_id"],
    }
    assert _code(await _call(anon_client, STATUS, first["credential"]["token"])) == (401, "token_revoked")


async def test_rotate_with_the_new_token_retires_the_old_one_at_once(anon_client, device, db_session):
    first = (await _call(anon_client, ROTATE, device.token)).json()["credential"]["token"]
    second = (await _call(anon_client, ROTATE, first)).json()["credential"]["token"]
    assert await tokens.verify_token(db_session, device.token) is None     # was in its grace period
    assert await tokens.verify_token(db_session, first) == device.agent_id  # now in its own
    assert await tokens.verify_token(db_session, second) == device.agent_id
    assert len(await tokens.list_live_tokens(db_session, device.agent_id)) == 2


async def test_rotate_with_no_grace_kills_the_old_token_in_the_same_call(
    anon_client, device, on, db_session,
):
    await on(rotate_grace_seconds=0)
    out = (await _call(anon_client, ROTATE, device.token)).json()
    assert out["previous_token_expires_at"] == "2026-11-22T10:00:00Z"
    assert await tokens.verify_token(db_session, device.token) is None
    assert _code(await _call(anon_client, STATUS, device.token)) == (401, "token_expired")
    assert await tokens.verify_token(db_session, out["credential"]["token"]) == device.agent_id


async def test_rotate_never_stretches_a_token_that_expires_sooner_than_the_grace(
    anon_client, device, clock, db_session,
):
    almost = NOW + timedelta(days=90) - timedelta(seconds=30)
    clock(almost)
    out = (await _call(anon_client, ROTATE, device.token)).json()
    assert out["previous_token_expires_at"] == "2027-02-20T10:00:00Z"   # its own expiry
    clock(almost + timedelta(seconds=30))
    assert await tokens.verify_token(db_session, device.token) is None
    assert await tokens.verify_token(db_session, out["credential"]["token"]) == device.agent_id


async def test_rotate_takes_the_ttl_from_the_policy_of_the_moment(anon_client, device, on):
    await on(token_ttl_days=10, token_refresh_window_days=3)
    cred = (await _call(anon_client, ROTATE, device.token)).json()["credential"]
    assert cred["expires_at"] == "2026-12-02T10:00:00Z"
    assert cred["refresh_after"] == "2026-11-29T10:00:00Z"


# ── Unlink ────────────────────────────────────────────────────────────────────


async def test_unlink_revokes_every_token_and_keeps_the_row(anon_client, device, db_session):
    other = (await _call(anon_client, ROTATE, device.token)).json()["credential"]["token"]
    assert (await la.agent_kind_cached(db_session, device.agent_id)).status == "linked"

    r = await _call(anon_client, UNLINK, device.token)
    assert (r.status_code, r.json()) == (200, {"unlinked": True})

    assert await tokens.verify_token(db_session, device.token) is None
    assert await tokens.verify_token(db_session, other) is None
    assert await tokens.list_live_tokens(db_session, device.agent_id) == []
    assert all(t.revoked_at is not None for t in await _token_rows(db_session))
    agent = await _agent(db_session, device.agent_id)
    assert (agent.status, agent.deleted_at) == ("unlinked", None)
    assert agent.config_overrides["local"]["device_id"]            # the device is remembered
    assert await db_session.get(AgentCreditLimit, device.agent_id) is not None
    # The cached kind was dropped, not left to expire.
    assert (await la.agent_kind_cached(db_session, device.agent_id)).status == "unlinked"
    assert (await db_session.execute(select(BillingJob))).scalars().all() == []

    # A second call is refused; the app reads that as "already signed out".
    assert _code(await _call(anon_client, UNLINK, device.token)) == (401, "token_revoked")
    for route in STAYING:
        assert _code(await _call(anon_client, route, device.token)) == (401, "token_revoked")
        assert _code(await _call(anon_client, route, other)) == (401, "token_revoked")


async def test_a_mac_that_unlinked_can_sign_in_again_and_gets_its_row_back(
    anon_client, device, db_session,
):
    limits = await db_session.get(AgentCreditLimit, device.agent_id)
    limits.daily_limit_credits = 42
    await db_session.commit()
    assert (await _call(anon_client, UNLINK, device.token)).status_code == 200

    again = (await mac_link(anon_client)).json()
    assert (again["created"], again["agent"]["id"], again["agent"]["status"]) == (
        False, device.out["agent"]["id"], "linked",
    )
    assert again["credits"]["daily_limit_credits"] == 42
    assert (await _call(anon_client, STATUS, again["credential"]["token"])).status_code == 200
    assert _code(await _call(anon_client, STATUS, device.token)) == (401, "token_revoked")


async def test_standard_hosting_period_ends_on_unlink_and_reopens_on_the_next_link(
    anon_client, on, clock, db_session, monkeypatch,
):
    monkeypatch.setattr("cloud.billing.hosting.billing_mode", lambda: "enforce")
    await on(hosting_fee="standard")
    await seed_billing(db_session)
    await db_session.commit()
    code = (await mac_sign_in(anon_client))["code"]
    account = (await db_session.execute(select(Account).where(Account.slug == "mac-user"))).scalar_one()
    await ledger.create_grant(
        db_session, account_id=account.id, source_type="gift", source_key="fund:1", credits=3000,
        visible_category="gift", effective_at=NOW - timedelta(days=1), expires_at=None, now=NOW,
    )
    await db_session.commit()
    before = await ledger.posted_balance(db_session, account.id)

    out = (await anon_client.post("/api/local-agents/link", json=mac_link_body(code))).json()
    period = (await db_session.execute(select(AgentHostingPeriod))).scalar_one()
    assert period.state == "active"
    assert await ledger.posted_balance(db_session, account.id) == before - 999

    assert (await _call(anon_client, UNLINK, out["credential"]["token"])).status_code == 200
    await db_session.refresh(period)
    assert period.state == "ended"
    # The month that was paid stays paid: no refund, and nothing queued.
    assert await ledger.posted_balance(db_session, account.id) == before - 999
    assert (await db_session.execute(select(BillingJob))).scalars().all() == []

    # Signing in again in the same month reopens that period and charges nothing.
    clock(NOW + timedelta(days=2))
    assert (await mac_link(anon_client)).status_code == 200
    await db_session.refresh(period)
    assert period.state == "active"
    assert len((await db_session.execute(select(AgentHostingPeriod))).scalars().all()) == 1
    assert await ledger.posted_balance(db_session, account.id) == before - 999


# ── Refusals ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": "Bearer "},
    {"Authorization": "Basic dXNlcjpwYXNz"},
    {"X-Luna-Gateway-Token": ""},
])
async def test_no_credential_is_401_token_missing(anon_client, device, route, headers):
    method, path = route
    assert _code(await anon_client.request(method, path, headers=headers)) == (401, "token_missing")


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("value", ["lsv1-nobody-issued-this", "sk-some-provider-key", "x"])
async def test_a_token_nobody_issued_is_401_token_unknown(anon_client, device, route, value):
    assert _code(await _call(anon_client, route, value)) == (401, "token_unknown")


@pytest.mark.parametrize("route", ROUTES)
async def test_a_session_token_is_not_a_device_credential(anon_client, device, route):
    from cloud.tests.conftest import _make_session_cookie

    session = _make_session_cookie(str(uuid.uuid4()), str(device.account_id))
    assert _code(await _call(anon_client, route, session)) == (401, "token_unknown")


@pytest.mark.parametrize("route", ROUTES)
async def test_a_revoked_token_is_401_token_revoked(anon_client, device, db_session, route):
    await tokens.revoke_all_tokens(db_session, device.agent_id)
    await db_session.commit()
    assert _code(await _call(anon_client, route, device.token)) == (401, "token_revoked")
    assert len(await _token_rows(db_session)) == 1


@pytest.mark.parametrize("route", ROUTES)
async def test_an_expired_token_is_401_token_expired(anon_client, device, clock, db_session, route):
    clock(NOW + timedelta(days=90))                      # the instant it expires
    assert _code(await _call(anon_client, route, device.token)) == (401, "token_expired")
    # Nothing was minted for it and nothing changed.
    (row,) = await _token_rows(db_session)
    assert row.revoked_at is None
    assert (await _agent(db_session, device.agent_id)).status == "linked"


@pytest.mark.parametrize("route", ROUTES)
async def test_a_hosted_agents_token_is_403_not_a_local_agent(
    anon_client, on, db_session, sample_agent, route,
):
    hosted = await tokens.issue_token(db_session, sample_agent.id)
    await db_session.commit()
    assert _code(await _call(anon_client, route, hosted)) == (403, "not_a_local_agent")
    # Not rotated, not unlinked: the machine's token and status are as they were.
    assert await tokens.verify_token(db_session, hosted) == sample_agent.id
    assert len(await _token_rows(db_session)) == 1
    assert (await _agent(db_session, sample_agent.id)).status == "running"


@pytest.mark.parametrize("route", STAYING)
async def test_switched_off_is_401_local_agents_disabled(anon_client, device, on, db_session, route):
    await on(enabled=False)
    assert _code(await _call(anon_client, route, device.token)) == (401, "local_agents_disabled")
    assert len(await _token_rows(db_session)) == 1
    # Switched on again, the same token works: the switch revokes nothing.
    await on(enabled=True)
    assert (await _call(anon_client, STATUS, device.token)).status_code == 200


@pytest.mark.parametrize("route", STAYING)
@pytest.mark.parametrize("how", ["unlinked", "deleted"])
async def test_a_live_token_of_an_unlinked_or_deleted_agent_is_401_agent_unlinked(
    anon_client, device, db_session, route, how,
):
    agent = await _agent(db_session, device.agent_id)
    if how == "unlinked":
        agent.status = la.STATUS_UNLINKED
    else:
        agent.deleted_at = NOW
    await db_session.commit()
    assert _code(await _call(anon_client, route, device.token)) == (401, "agent_unlinked")
    assert len(await _token_rows(db_session)) == 1


@pytest.mark.parametrize("route", STAYING)
async def test_an_account_that_is_not_active_is_403_account_unavailable(
    anon_client, device, db_session, route,
):
    account = await db_session.get(Account, device.account_id)
    account.status = "suspended"
    await db_session.commit()
    assert _code(await _call(anon_client, route, device.token)) == (403, "account_unavailable")
    assert len(await _token_rows(db_session)) == 1


@pytest.mark.parametrize("how", ["disabled", "unlinked", "deleted", "suspended"])
async def test_unlink_always_works_for_a_live_token_of_a_local_agent(
    anon_client, device, on, db_session, how,
):
    """Giving access up is never refused: with the feature switched off the
    token would otherwise come back to life when it is switched on again."""
    agent = await _agent(db_session, device.agent_id)
    if how == "disabled":
        await on(enabled=False)
    elif how == "unlinked":
        agent.status = la.STATUS_UNLINKED
    elif how == "deleted":
        agent.deleted_at = NOW
    else:
        (await db_session.get(Account, device.account_id)).status = "suspended"
    await db_session.commit()

    r = await _call(anon_client, UNLINK, device.token)
    assert (r.status_code, r.json()) == (200, {"unlinked": True})
    assert await tokens.verify_token(db_session, device.token) is None
    assert (await _agent(db_session, device.agent_id)).status == "unlinked"
    await on(enabled=True)
    assert _code(await _call(anon_client, STATUS, device.token)) == (401, "token_revoked")


async def test_a_refused_rotate_mints_nothing(anon_client, device, on, db_session):
    await on(enabled=False)
    r = await _call(anon_client, ROTATE, device.token)
    assert r.status_code == 401 and "lsv1-" not in r.text
    (row,) = await _token_rows(db_session)
    assert tokens._aware(row.expires_at) == NOW + timedelta(days=90)


async def test_device_routes_never_accept_a_session(anon_client, device, session_client, db_session):
    """The dashboard's session is not a device credential, and a device token
    opens nothing of the account API."""
    user = (await db_session.execute(select(User))).scalar_one()
    member = await session_client(user.id, device.account_id)
    for route in ROUTES:
        assert _code(await _call(member, route)) == (401, "token_missing")
    for path in ("/api/auth/me", "/api/agents", "/api/billing/summary"):
        r = await anon_client.get(path, headers={
            **device.headers, "X-Luna-Session": device.token,
        })
        assert r.status_code == 401, path


# ── The request bucket of the device routes ──────────────────────────────────

@pytest.fixture
def limiter_clock(monkeypatch):
    """A clock for the limiter that only moves when told to."""
    from cloud.gateway import local_limits

    at = [9000.0]
    monkeypatch.setattr(local_limits, "_monotonic", lambda: at[0])

    def _advance(seconds: float) -> None:
        at[0] += seconds
    return _advance


async def test_the_four_routes_share_one_bucket_of_sixty_a_minute(
    anon_client, device, limiter_clock,
):
    from cloud.gateway import local_limits

    for n in range(local_limits.DEVICE_ROUTES_BURST):
        r = await _call(anon_client, (STATUS, CONFIG)[n % 2], device.token)
        assert r.status_code == 200, r.text

    for route in ROUTES:
        r = await _call(anon_client, route, device.token)
        assert r.status_code == 429, route
        assert r.headers["retry-after"] == "1"
        assert r.json() == {"detail": {
            "code": "rate_limited",
            "message": "This Mac is asking too often. Try again shortly.",
            "retry_after": 1,
        }}

    # One a second from then on; the refused rotate and unlink did nothing:
    # the token the Mac holds is still the good one.
    limiter_clock(1)
    assert (await _call(anon_client, STATUS, device.token)).status_code == 200
    assert (await _call(anon_client, STATUS, device.token)).status_code == 429
    limiter_clock(0.5)
    assert (await _call(anon_client, CONFIG, device.token)).status_code == 429
    limiter_clock(0.5)
    assert (await _call(anon_client, CONFIG, device.token)).status_code == 200

    # A minute of silence fills the bucket, and no more than the bucket.
    limiter_clock(3600)
    for _ in range(local_limits.DEVICE_ROUTES_BURST):
        assert (await _call(anon_client, STATUS, device.token)).status_code == 200
    assert (await _call(anon_client, STATUS, device.token)).status_code == 429


async def test_the_bucket_is_per_device_and_apart_from_the_proxys(
    anon_client, device, limiter_clock,
):
    from cloud.gateway import local_limits

    other = await mac_link(anon_client, device_id=str(uuid.uuid4()), label="Second Mac")
    assert other.status_code == 200, other.text
    other_token = other.json()["credential"]["token"]
    assert uuid.UUID(other.json()["agent"]["id"]) != device.agent_id

    for _ in range(local_limits.DEVICE_ROUTES_BURST):
        assert (await _call(anon_client, STATUS, device.token)).status_code == 200
    assert (await _call(anon_client, STATUS, device.token)).status_code == 429
    # The other Mac of the same account is not held back …
    assert (await _call(anon_client, STATUS, other_token)).status_code == 200
    # … and neither are this Mac's calls through the proxy.
    slot = local_limits.acquire(device.agent_id, per_minute=60, burst=5, max_concurrent=1)
    assert isinstance(slot, local_limits.Slot)


async def test_a_dead_token_counts_in_its_devices_bucket_and_an_unknown_one_in_none(
    anon_client, device, limiter_clock,
):
    from cloud.gateway import local_limits

    again = await mac_link(anon_client)          # the same Mac signs in again
    assert again.status_code == 200, again.text
    fresh = again.json()["credential"]["token"]

    for _ in range(local_limits.DEVICE_ROUTES_BURST):
        r = await _call(anon_client, STATUS, device.token)
        assert r.status_code == 401 and r.json()["detail"]["code"] == "token_revoked"
    r = await _call(anon_client, STATUS, device.token)
    assert r.status_code == 429 and r.json()["detail"]["code"] == "rate_limited"
    # One device, one bucket: its good token waits too.
    assert (await _call(anon_client, STATUS, fresh)).status_code == 429
    limiter_clock(1)
    assert (await _call(anon_client, STATUS, fresh)).status_code == 200

    # A token nobody issued belongs to no device.
    for _ in range(local_limits.DEVICE_ROUTES_BURST + 10):
        r = await _call(anon_client, STATUS, "lsv1-" + "u" * 43)
        assert r.status_code == 401 and r.json()["detail"]["code"] == "token_unknown"
    # Nor does a request with no token at all.
    for _ in range(local_limits.DEVICE_ROUTES_BURST + 10):
        r = await _call(anon_client, STATUS)
        assert r.status_code == 401 and r.json()["detail"]["code"] == "token_missing"
