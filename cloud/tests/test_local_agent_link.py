"""POST /api/local-agents/link: the Mac app trades its one-time hand-off code
and PKCE verifier for a per-device gateway token and its configuration."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from sqlalchemy import select

from cloud.api import auth_routes, local_agent_routes
from cloud.billing import hosting, ledger, rating
from cloud.billing.models import AgentCreditLimit, AgentHostingPeriod, BillingJob
from cloud.billing.seed import seed_billing
from cloud.db.models import Account, Agent, GatewayTenantToken, Membership, User
from cloud.gateway import local_agents as la
from cloud.gateway import tokens
from cloud.tests.conftest import MAC_VERIFIER, mac_challenge, mac_sign_in

pytestmark = pytest.mark.asyncio

DEVICE_A = "5f0c2d0e-7b1a-4c7e-9a53-2f6f1c1b9a10"
DEVICE_B = "0d9f6c1e-3a52-4b7d-8f10-6a1b2c3d4e5f"
NOW = datetime(2026, 11, 22, 10, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _fresh_rating_caches():
    rating.invalidate_rating_caches()
    yield
    rating.invalidate_rating_caches()


@pytest.fixture(autouse=True)
def _never_provision(monkeypatch):
    """Linking a Mac must never start a machine. Any attempt fails the test."""
    calls: list = []

    async def boom(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("link tried to provision a machine")

    monkeypatch.setattr("cloud.provisioning.workflow.provision_luna_for_account", boom)
    monkeypatch.setattr("cloud.provisioning.workflow._provision_core", boom)
    yield calls
    assert calls == []


def _body(code: str, **over) -> dict:
    return {
        "code": code, "verifier": MAC_VERIFIER, "device_id": DEVICE_A,
        "label": "Studio MacBook", "platform": "macos", "os_version": "15.4",
        "app_version": "0.1.0", "arch": "arm64", **over,
    }


async def _link(http, **over):
    """Sign in, then link. ``code=`` skips the sign-in."""
    code = over.pop("code") if "code" in over else (await mac_sign_in(http))["code"]
    return await http.post("/api/local-agents/link", json=_body(code, **over))


async def _account(db) -> Account:
    return (await db.execute(select(Account).where(Account.slug == "mac-user"))).scalar_one()


async def _agents(db) -> list[Agent]:
    """Every agent row, re-read from the database."""
    return list((await db.execute(
        select(Agent).order_by(Agent.created_at, Agent.slug).execution_options(populate_existing=True)
    )).scalars().all())


async def _make_paying(db, account_id) -> None:
    await ledger.ensure_billing_account(db, account_id)
    await ledger.create_grant(
        db, account_id=account_id, source_type="topup", source_key=f"paid:{uuid.uuid4()}",
        credits=5000, visible_category="topup", effective_at=NOW - timedelta(days=1),
        expires_at=None, now=NOW,
    )
    await db.commit()


def _detail(r) -> dict:
    return r.json()["detail"]


@pytest_asyncio.fixture
async def on(local_agent_policy, mac_identity):
    """The feature switched on, with the stand-in identity provider."""
    await local_agent_policy(enabled=True)
    return local_agent_policy


# ── First link ────────────────────────────────────────────────────────────────


async def test_link_creates_a_local_agent_and_returns_token_and_config(
    anon_client, on, db_session, monkeypatch,
):
    monkeypatch.setattr(tokens, "_now", lambda: NOW)
    r = await _link(anon_client)
    assert r.status_code == 200, r.text
    out = r.json()

    assert set(out) == {
        "created", "agent", "account", "credential", "config", "credits", "billing", "urls",
    }
    assert out["created"] is True
    assert r.headers["cache-control"] == "no-store"
    assert "set-cookie" not in r.headers

    (agent,) = await _agents(db_session)
    user = (await db_session.execute(select(User))).scalar_one()
    account = await _account(db_session)
    assert agent.runtime_kind == "local" and la.is_local(agent)
    assert agent.status == "linked"
    assert (agent.runtime_ref, agent.internal_url, agent.volume_id) == (None, None, None)
    assert (agent.account_id, agent.creator_id) == (account.id, user.id)
    assert agent.name == "Studio MacBook"
    assert agent.slug == "mac-user-studio-macbook"
    assert agent.color and agent.deleted_at is None
    assert agent.config_overrides == {
        "local": {
            "device_id": DEVICE_A, "label": "Studio MacBook", "platform": "macos",
            "os_version": "15.4", "app_version": "0.1.0", "arch": "arm64",
            "linked_at": "2026-11-22T10:00:00Z", "linked_by": str(user.id),
        },
        "gateway": {"monthly_request_cap": 20000},
    }

    assert out["agent"] == {
        "id": str(agent.id), "name": "Studio MacBook", "slug": "mac-user-studio-macbook",
        "runtime_kind": "local", "status": "linked",
        "created_at": la.iso_utc(agent.created_at), "linked_at": "2026-11-22T10:00:00Z",
    }
    assert out["account"] == {
        "id": str(account.id), "slug": "mac-user", "name": "Mac User",
        "email": "mac.user@example.com", "user_name": "Mac User",
    }
    assert out["billing"] == {"mode": "enforce", "payments_enabled": False}
    # What the Mac may spend, the object GET /api/agent/local/status returns
    # (test_local_agent_devices.py covers its numbers and states).
    assert set(out["credits"]) == {
        "balance_credits", "today_credits", "month_credits", "account_today_credits",
        "daily_limit_credits", "monthly_limit_credits", "daily_resets_at", "monthly_resets_at",
        "low_balance_credits", "state", "usd_per_credit",
    }
    assert out["credits"]["daily_limit_credits"] == 200
    assert out["urls"] == {
        "buy_credits": "http://localhost:8100/dashboard/billing",
        "manage": "http://localhost:8100/dashboard",
        "usage": "http://localhost:8100/dashboard/usage",
    }
    assert out["config"]["gateway_url"] == "http://localhost:8100/proxy"
    assert out["config"]["version"].startswith("sha256:")
    assert set(out["config"]) == {
        "version", "gateway_url", "host_name", "providers", "model_catalog_json", "default_heads",
    }

    # The credential: one live token, labelled, expiring, tied to this code.
    cred = out["credential"]
    assert set(cred) == {"token", "token_id", "label", "created_at", "expires_at", "refresh_after"}
    assert cred["token"].startswith("lsv1-")
    assert await tokens.verify_token(db_session, cred["token"]) == agent.id
    (row,) = (await db_session.execute(select(GatewayTenantToken))).scalars().all()
    assert cred["token_id"] == row.token_hash[:12]
    assert cred["token"] not in row.token_hash and len(row.token_hash) == 64
    assert (row.label, cred["label"]) == ("Studio MacBook", "Studio MacBook")
    assert cred["expires_at"] == "2027-02-20T10:00:00Z"      # + token_ttl_days (90)
    assert cred["refresh_after"] == "2027-01-21T10:00:00Z"   # - token_refresh_window_days (30)
    assert row.link_jti and row.revoked_at is None and row.last_used_at is None
    assert r.text.count(cred["token"]) == 1

    # No hosting, no provisioning job, nothing queued.
    assert (await db_session.execute(select(AgentHostingPeriod))).scalars().all() == []
    assert (await db_session.execute(select(BillingJob))).scalars().all() == []


async def test_link_needs_no_session_and_gives_none(anon_client, on):
    r = await _link(anon_client)
    assert r.status_code == 200
    assert anon_client.cookies.get("luna_session") is None
    me = await anon_client.get("/api/auth/me", headers={"X-Luna-Session": r.json()["credential"]["token"]})
    assert me.status_code == 401


async def test_trial_account_gets_the_trial_daily_limit_with_updated_by(anon_client, on, db_session):
    r = await _link(anon_client)
    agent_id = uuid.UUID(r.json()["agent"]["id"])
    user = (await db_session.execute(select(User))).scalar_one()
    limits = await db_session.get(AgentCreditLimit, agent_id)
    assert (limits.daily_limit_credits, limits.monthly_limit_credits) == (200, None)
    assert limits.updated_by == user.id  # so the limit binds whatever the account holds


async def test_paying_account_gets_the_default_limits(anon_client, on, db_session):
    await on(default_monthly_limit_credits=9000)
    code = (await mac_sign_in(anon_client))["code"]
    await _make_paying(db_session, (await _account(db_session)).id)
    r = await _link(anon_client, code=code)
    limits = await db_session.get(AgentCreditLimit, uuid.UUID(r.json()["agent"]["id"]))
    assert (limits.daily_limit_credits, limits.monthly_limit_credits) == (500, 9000)
    assert limits.updated_by is not None


async def test_no_limits_row_when_the_policy_sets_none(anon_client, on, db_session):
    await on(trial_default_daily_limit_credits=None, monthly_request_cap=None)
    r = await _link(anon_client)
    agent_id = uuid.UUID(r.json()["agent"]["id"])
    assert await db_session.get(AgentCreditLimit, agent_id) is None
    (agent,) = await _agents(db_session)
    assert "gateway" not in agent.config_overrides


async def test_label_is_cleaned_and_defaults_to_my_mac(anon_client, on, db_session):
    r = await _link(anon_client, label="  Roy‮'s\n Mac\x1b[0m\t ", platform=" \x00 ")
    assert r.status_code == 200, r.text
    assert r.json()["agent"]["name"] == "Roy's Mac[0m"
    (agent,) = await _agents(db_session)
    assert agent.config_overrides["local"]["platform"] is None

    body = _body((await mac_sign_in(anon_client))["code"], device_id=DEVICE_B)
    del body["label"]
    r = await anon_client.post("/api/local-agents/link", json=body)
    assert r.json()["agent"]["name"] == "My Mac"
    assert r.json()["credential"]["label"] == "My Mac"


@pytest.mark.parametrize("over", [
    {"device_id": "not-a-uuid"},
    {"label": ""},
    {"label": " \n\t "},
    {"label": "x" * 65},
    {"platform": "p" * 33},
    {"arch": 7},
    {"verifier": "short"},
    {"verifier": "v" * 129},
    {"verifier": "v" * 42 + "!"},
    {"code": ""},
])
async def test_link_validates_its_body(anon_client, on, db_session, over):
    r = await _link(anon_client, code=over.pop("code", "x"), **over)
    assert r.status_code == 422
    assert await _agents(db_session) == []


# ── Re-link ───────────────────────────────────────────────────────────────────


async def test_relink_reuses_the_row_and_revokes_older_tokens(anon_client, on, db_session):
    first = (await _link(anon_client)).json()
    agent_id = uuid.UUID(first["agent"]["id"])

    # What the owner or the user changed in between is kept.
    limits = await db_session.get(AgentCreditLimit, agent_id)
    limits.daily_limit_credits = 50
    (agent,) = await _agents(db_session)
    agent.config_overrides = {**agent.config_overrides, "gateway": {"monthly_request_cap": 7, "deny": ["x"]}}
    await db_session.commit()
    await on(trial_default_daily_limit_credits=999, monthly_request_cap=123)

    second = (await _link(anon_client, label="Renamed Mac", os_version="16.0")).json()

    assert second["created"] is False
    assert second["agent"]["id"] == first["agent"]["id"]
    assert second["agent"]["slug"] == first["agent"]["slug"]
    assert second["agent"]["name"] == "Renamed Mac"
    (agent,) = await _agents(db_session)
    assert agent.config_overrides["local"]["os_version"] == "16.0"
    assert agent.config_overrides["local"]["label"] == "Renamed Mac"
    assert agent.config_overrides["gateway"] == {"monthly_request_cap": 7, "deny": ["x"]}
    limits = await db_session.get(AgentCreditLimit, agent_id, populate_existing=True)
    assert (limits.daily_limit_credits, limits.monthly_limit_credits) == (50, None)

    assert second["credential"]["token"] != first["credential"]["token"]
    assert await tokens.verify_token(db_session, first["credential"]["token"]) is None
    assert await tokens.verify_token(db_session, second["credential"]["token"]) == agent_id
    live = await tokens.list_live_tokens(db_session, agent_id)
    assert [t.token_hash[:12] for t in live] == [second["credential"]["token_id"]]
    assert live[0].label == "Renamed Mac"


async def test_relink_of_an_unlinked_device_links_it_again_and_drops_the_kind_cache(
    anon_client, on, db_session,
):
    first = (await _link(anon_client)).json()
    agent_id = uuid.UUID(first["agent"]["id"])
    (agent,) = await _agents(db_session)
    agent.status = la.STATUS_UNLINKED
    await db_session.commit()
    la.invalidate_agent_kind_cache()
    assert (await la.agent_kind_cached(db_session, agent_id)).status == "unlinked"

    second = (await _link(anon_client)).json()
    assert (second["created"], second["agent"]["status"]) == (False, "linked")
    assert (await la.agent_kind_cached(db_session, agent_id)).status == "linked"


async def test_same_device_id_in_another_account_is_another_agent(anon_client, on, mac_identity, db_session):
    first = (await _link(anon_client)).json()
    mac_identity.sign_in_as("mac-sub-2", "second.person@example.com", "Second Person")
    second = (await _link(anon_client)).json()
    assert second["created"] is True
    assert second["agent"]["id"] != first["agent"]["id"]
    assert second["account"]["id"] != first["account"]["id"]
    assert await tokens.verify_token(db_session, first["credential"]["token"]) is not None


async def test_two_devices_with_one_label_get_distinct_slugs(anon_client, on):
    a = (await _link(anon_client)).json()
    b = (await _link(anon_client, device_id=DEVICE_B)).json()
    assert (a["agent"]["slug"], b["agent"]["slug"]) == ("mac-user-studio-macbook", "mac-user-studio-macbook-2")


# ── The code: single use, bound to the verifier, short-lived, Mac only ────────


async def test_replayed_code_is_409_and_harms_nothing(anon_client, on, db_session):
    code = (await mac_sign_in(anon_client))["code"]
    first = await _link(anon_client, code=code)
    again = await _link(anon_client, code=code)
    assert again.status_code == 409
    assert _detail(again)["code"] == "code_already_used"
    assert "lsv1-" not in again.text
    # The replay did not revoke the token the first call minted.
    agent_id = uuid.UUID(first.json()["agent"]["id"])
    assert await tokens.verify_token(db_session, first.json()["credential"]["token"]) == agent_id
    assert len((await db_session.execute(select(GatewayTenantToken))).scalars().all()) == 1


async def test_two_links_racing_on_one_code_mint_one_token(anon_client, on, db_session, monkeypatch):
    """Both requests pass the "was it used" check; the unique index on
    link_jti stops the second, and everything it wrote is rolled back."""
    real = tokens.issue_token

    async def racing(db, agent_id, **kw):
        await real(db, agent_id, revoke_existing=False, link_jti=kw["link_jti"])
        return await real(db, agent_id, **kw)

    monkeypatch.setattr(local_agent_routes.gateway_tokens, "issue_token", racing)
    r = await _link(anon_client)
    assert r.status_code == 409
    assert _detail(r)["code"] == "code_already_used"
    assert await _agents(db_session) == []
    assert (await db_session.execute(select(GatewayTenantToken))).scalars().all() == []
    assert (await db_session.execute(select(AgentCreditLimit))).scalars().all() == []


async def test_wrong_verifier_is_400_and_does_not_burn_the_code(anon_client, on, db_session):
    code = (await mac_sign_in(anon_client))["code"]
    r = await _link(anon_client, code=code, verifier="x" * 64)
    assert r.status_code == 400
    assert _detail(r)["code"] == "verifier_mismatch"
    assert await _agents(db_session) == []
    assert (await _link(anon_client, code=code)).status_code == 200


async def test_expired_code_is_400(anon_client, on, db_session, monkeypatch):
    code = (await mac_sign_in(anon_client))["code"]
    monkeypatch.setattr(auth_routes, "HANDOFF_MAX_AGE", -1)
    r = await _link(anon_client, code=code)
    assert r.status_code == 400
    assert _detail(r)["code"] == "invalid_code"
    assert await _agents(db_session) == []


async def test_forged_code_is_400(anon_client, on):
    code = (await mac_sign_in(anon_client))["code"]
    for bad in ("garbage", code[:-2] + ("AA" if not code.endswith("AA") else "BB")):
        r = await _link(anon_client, code=bad)
        assert (r.status_code, _detail(r)["code"]) == (400, "invalid_code")


async def test_an_ios_code_cannot_link(anon_client, on, db_session):
    r = await anon_client.get("/auth/login", params={"client": "ios", "challenge": mac_challenge()})
    hop = urlsplit(r.headers["location"])
    r = await anon_client.get(hop.path, params=parse_qs(hop.query))
    ios_code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
    # The iPhone code is good where it belongs ...
    ok = await anon_client.post("/auth/mobile/token", json={"code": ios_code, "verifier": MAC_VERIFIER})
    assert ok.status_code == 200
    # ... and worthless here, with the right verifier.
    r = await _link(anon_client, code=ios_code)
    assert (r.status_code, _detail(r)["code"]) == (400, "invalid_code")
    assert await _agents(db_session) == []


async def test_a_mac_code_cannot_become_a_session(anon_client, on):
    code = (await mac_sign_in(anon_client))["code"]
    r = await anon_client.post("/auth/mobile/token", json={"code": code, "verifier": MAC_VERIFIER})
    assert r.status_code == 400
    assert (await _link(anon_client, code=code)).status_code == 200


# ── Policy ────────────────────────────────────────────────────────────────────


async def test_disabled_is_403_before_anything_else(anon_client, on, db_session):
    code = (await mac_sign_in(anon_client))["code"]
    await on(enabled=False)
    for c in (code, "garbage"):
        r = await _link(anon_client, code=c)
        assert (r.status_code, _detail(r)["code"]) == (403, "local_agents_disabled")
    assert await _agents(db_session) == []
    await on(enabled=True)
    assert (await _link(anon_client, code=code)).status_code == 200


async def test_allowed_emails_refuses_everyone_else(anon_client, on, db_session):
    code = (await mac_sign_in(anon_client))["code"]
    await on(allowed_emails=["someone.else@example.com"])
    r = await _link(anon_client, code=code)
    assert (r.status_code, _detail(r)["code"]) == (403, "not_allowed")
    assert await _agents(db_session) == []
    await on(allowed_emails=["someone.else@example.com", "mac.user@example.com"])
    assert (await _link(anon_client, code=code)).status_code == 200


async def test_allow_trial_accounts_false_refuses_a_trial_account(anon_client, on, db_session):
    await on(allow_trial_accounts=False)
    code = (await mac_sign_in(anon_client))["code"]
    r = await _link(anon_client, code=code)
    assert (r.status_code, _detail(r)["code"]) == (403, "trial_not_allowed")
    assert await _agents(db_session) == []
    await _make_paying(db_session, (await _account(db_session)).id)
    assert (await _link(anon_client, code=code)).status_code == 200


@pytest.mark.parametrize("how", ["membership", "account", "user"])
async def test_account_no_longer_available_is_403(anon_client, on, db_session, how):
    code = (await mac_sign_in(anon_client))["code"]
    account = await _account(db_session)
    if how == "membership":
        m = (await db_session.execute(select(Membership))).scalar_one()
        m.status = "revoked"
    elif how == "account":
        account.status = "suspended"
    else:
        code = auth_routes._signer(auth_routes.MAC_HANDOFF_SALT).dumps(
            {"u": str(uuid.uuid4()), "a": str(account.id), "c": mac_challenge(), "j": "j" * 22},
        )
    await db_session.commit()
    r = await _link(anon_client, code=code)
    assert (r.status_code, _detail(r)["code"]) == (403, "account_unavailable")
    assert await _agents(db_session) == []


async def test_device_cap_is_409_with_the_device_list(anon_client, on, db_session):
    await on(max_per_account=1)
    first = (await _link(anon_client)).json()
    row = (await db_session.execute(select(GatewayTenantToken))).scalar_one()
    row.last_used_at = NOW
    await db_session.commit()

    r = await _link(anon_client, device_id=DEVICE_B, label="Second Mac")
    assert r.status_code == 409
    assert _detail(r) == {
        "code": "local_agent_limit",
        "message": "This account can link 1 Mac. Remove one in the dashboard to link another.",
        "limit": 1,
        "devices": [{
            "agent_id": first["agent"]["id"], "label": "Studio MacBook",
            "status": "linked", "last_used_at": "2026-11-22T10:00:00Z",
        }],
    }
    assert len(await _agents(db_session)) == 1
    # The first device's token is untouched, and it can still sign in again.
    assert await tokens.verify_token(db_session, first["credential"]["token"]) is not None
    assert (await _link(anon_client)).json()["created"] is False


async def test_cap_counts_unlinked_devices_but_not_deleted_or_hosted_ones(
    anon_client, on, db_session,
):
    await on(max_per_account=1)
    first = (await _link(anon_client)).json()
    account = await _account(db_session)
    user = (await db_session.execute(select(User))).scalar_one()
    (agent,) = await _agents(db_session)
    agent.status = la.STATUS_UNLINKED
    db_session.add(Agent(
        account_id=account.id, creator_id=user.id, name="Hosted", slug="mac-user-hosted",
        status="running", runtime_kind="fly-machine", runtime_ref="machine-1",
    ))
    await db_session.commit()
    r = await _link(anon_client, device_id=DEVICE_B)
    assert (r.status_code, _detail(r)["devices"][0]["status"]) == (409, "unlinked")

    agent.deleted_at = NOW
    await db_session.commit()
    r = await _link(anon_client, device_id=DEVICE_B)
    assert r.status_code == 200 and r.json()["created"] is True
    # A deleted device that signs in again is a new device.
    r = await _link(anon_client)
    assert (r.status_code, _detail(r)["code"]) == (409, "local_agent_limit")


async def test_cap_override_for_one_account(anon_client, on, db_session):
    code = (await mac_sign_in(anon_client))["code"]
    account = await _account(db_session)
    await on(max_per_account=1, cap_overrides={str(account.id): 2})
    assert (await _link(anon_client, code=code)).status_code == 200
    assert (await _link(anon_client, device_id=DEVICE_B)).status_code == 200
    await on(cap_overrides={str(account.id): 0})
    r = await _link(anon_client, device_id=str(uuid.uuid4()))
    assert (r.status_code, _detail(r)["limit"]) == (409, 0)


# ── hosting_fee ───────────────────────────────────────────────────────────────


def _set_mode(monkeypatch, mode: str) -> None:
    monkeypatch.setattr("cloud.billing.hosting.billing_mode", lambda: mode)


async def _seed_and_fund(db, anon_client, credits: int) -> tuple[str, Account]:
    """Seed billing, sign in (which creates the account), then fund it."""
    await seed_billing(db)
    await db.commit()
    code = (await mac_sign_in(anon_client))["code"]
    account = await _account(db)
    if credits:
        await ledger.create_grant(
            db, account_id=account.id, source_type="gift", source_key=f"fund:{uuid.uuid4()}",
            credits=credits, visible_category="gift",
            effective_at=datetime.now(timezone.utc) - timedelta(days=1), expires_at=None,
        )
        await db.commit()
    return code, account


async def test_default_hosting_fee_opens_no_period_even_with_billing_enforced(
    anon_client, on, db_session, monkeypatch,
):
    _set_mode(monkeypatch, "enforce")
    code, account = await _seed_and_fund(db_session, anon_client, 0)
    before = await ledger.posted_balance(db_session, account.id)
    assert (await _link(anon_client, code=code)).status_code == 200
    assert (await db_session.execute(select(AgentHostingPeriod))).scalars().all() == []
    assert await ledger.posted_balance(db_session, account.id) == before


async def test_standard_hosting_fee_opens_and_charges_a_period_without_a_provision_job(
    anon_client, on, db_session, monkeypatch,
):
    _set_mode(monkeypatch, "enforce")
    await on(hosting_fee="standard")
    code, account = await _seed_and_fund(db_session, anon_client, 3000)
    before = await ledger.posted_balance(db_session, account.id)

    r = await _link(anon_client, code=code)
    assert r.status_code == 200, r.text
    period = (await db_session.execute(select(AgentHostingPeriod))).scalar_one()
    assert str(period.agent_id) == r.json()["agent"]["id"]
    assert (period.state, period.price_credits) == ("active", 999)
    assert period.charge_transaction_id is not None
    assert await ledger.posted_balance(db_session, account.id) == before - 999
    # start_hosting would have queued "hosting_provision", which builds a machine.
    assert (await db_session.execute(select(BillingJob))).scalars().all() == []

    # Signing in again does not charge the month again.
    assert (await _link(anon_client)).status_code == 200
    assert len((await db_session.execute(select(AgentHostingPeriod))).scalars().all()) == 1
    assert await ledger.posted_balance(db_session, account.id) == before - 999


async def test_standard_hosting_fee_unaffordable_is_402_and_links_nothing(
    anon_client, on, db_session, monkeypatch,
):
    _set_mode(monkeypatch, "enforce")
    await on(hosting_fee="standard")
    await seed_billing(db_session)
    await db_session.commit()
    code = (await mac_sign_in(anon_client))["code"]
    account = await _account(db_session)
    balance = await ledger.posted_balance(db_session, account.id)
    # Whatever the sign-up gift was, leave less than a month of hosting.
    if balance >= 999:
        await ledger.charge(
            db_session, account_id=account.id, idempotency_key="test:drain",
            credits=balance - 10, reason="test", actor="test",
        )
        await db_session.commit()

    r = await _link(anon_client, code=code)
    assert (r.status_code, _detail(r)["code"]) == (402, "credits_exhausted")
    assert await _agents(db_session) == []
    assert (await db_session.execute(select(GatewayTenantToken))).scalars().all() == []
    assert (await db_session.execute(select(AgentHostingPeriod))).scalars().all() == []


async def test_standard_hosting_fee_observe_mode_opens_a_period_and_moves_no_money(
    anon_client, on, db_session, monkeypatch,
):
    _set_mode(monkeypatch, "observe")
    await on(hosting_fee="standard")
    code, account = await _seed_and_fund(db_session, anon_client, 0)
    before = await ledger.posted_balance(db_session, account.id)
    assert (await _link(anon_client, code=code)).status_code == 200
    period = (await db_session.execute(select(AgentHostingPeriod))).scalar_one()
    assert (period.state, period.charge_transaction_id) == ("active", None)
    assert await ledger.posted_balance(db_session, account.id) == before


async def test_standard_hosting_fee_without_a_price_refuses_the_link(anon_client, on, db_session):
    await on(hosting_fee="standard")  # billing is not seeded here: no price exists
    r = await _link(anon_client)
    assert (r.status_code, _detail(r)["code"]) == (503, "hosting_unavailable")
    assert await _agents(db_session) == []


async def test_local_hosting_reopens_a_period_ended_inside_its_month(
    db_session, account, admin_user, monkeypatch,
):
    """Unlink ends the period (next package); linking again inside the paid
    month must not charge that month twice."""
    _set_mode(monkeypatch, "enforce")
    await seed_billing(db_session)
    await ledger.ensure_billing_account(db_session, account.id)
    await ledger.create_grant(
        db_session, account_id=account.id, source_type="gift", source_key="fund:1",
        credits=3000, visible_category="gift", effective_at=NOW - timedelta(days=1),
        expires_at=None, now=NOW,
    )
    agent = Agent(
        account_id=account.id, creator_id=admin_user.id, name="My Mac", slug="test-account-my-mac",
        status="linked", runtime_kind="local",
    )
    db_session.add(agent)
    await db_session.commit()

    first = await hosting.start_local_hosting(db_session, agent_id=agent.id, account_id=account.id, now=NOW)
    assert await ledger.posted_balance(db_session, account.id) == 3000 - 999
    await hosting.end_hosting_for_agent(db_session, agent.id, now=NOW + timedelta(days=2))
    assert first.state == "ended"

    again = await hosting.start_local_hosting(
        db_session, agent_id=agent.id, account_id=account.id, now=NOW + timedelta(days=3),
    )
    assert (again.id, again.state) == (first.id, "active")
    assert await ledger.posted_balance(db_session, account.id) == 3000 - 999

    # After the month is over, a new month is a new period and a new charge.
    await hosting.end_hosting_for_agent(db_session, agent.id)
    later = await hosting.start_local_hosting(
        db_session, agent_id=agent.id, account_id=account.id, now=NOW + timedelta(days=40),
    )
    assert later.id != first.id and later.state == "active"
    assert await ledger.posted_balance(db_session, account.id) == 3000 - 2 * 999
    assert (await db_session.execute(select(BillingJob))).scalars().all() == []
