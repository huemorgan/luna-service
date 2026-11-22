"""The dashboard's and the admin's side of local agents: list, rename and
revoke under /api/local-agents, delete through DELETE /api/agents/{id}, and
the admin list and revoke under /api/admin/local-agents. What they share: the
token on the Mac dies in the request that disconnects it."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select

from cloud.billing import hosting, ledger
from cloud.billing.models import AgentCreditLimit, AgentHostingPeriod, BillingJob
from cloud.billing.seed import seed_billing
from cloud.db.models import Account, Agent, AuditLog, GatewayTenantToken, Membership, User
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
LIST = "/api/local-agents"
ADMIN = "/api/admin/local-agents"
STATUS = "/api/agent/local/status"
OTHER_DEVICE = "9b2f6a55-0d3c-4a43-8f55-1f1f4a3e7c21"
NOT_FOUND = {"detail": {"code": "not_found", "message": "No such Mac in this account."}}


@pytest.fixture
def clock(monkeypatch):
    def _set(when: datetime) -> None:
        monkeypatch.setattr(tokens, "_now", lambda: when)
    _set(NOW)
    return _set


@pytest_asyncio.fixture
async def on(local_agent_policy, mac_identity):
    await local_agent_policy(enabled=True)
    return local_agent_policy


@pytest_asyncio.fixture
async def device(anon_client, on, clock, db_session, session_client):
    """A Mac linked at NOW, and ``owner``: its account's dashboard session."""
    r = await mac_link(anon_client)
    assert r.status_code == 200, r.text
    out = r.json()
    user = (await db_session.execute(
        select(User).where(User.email == "mac.user@example.com")
    )).scalar_one()
    account_id = uuid.UUID(out["account"]["id"])
    return SimpleNamespace(
        out=out, token=out["credential"]["token"], agent_id=uuid.UUID(out["agent"]["id"]),
        account_id=account_id, user_id=user.id, owner=await session_client(user.id, account_id),
    )


@pytest_asyncio.fixture
async def stranger(db_session, regular_user, session_client):
    """A signed-in member of another account."""
    theirs = Account(slug="their-account", name="Theirs", created_by=regular_user.id)
    db_session.add(theirs)
    await db_session.flush()
    db_session.add(Membership(account_id=theirs.id, user_id=regular_user.id, role="owner"))
    await db_session.commit()
    return await session_client(regular_user.id, theirs.id)


async def _agent(db, agent_id) -> Agent:
    return (await db.execute(
        select(Agent).where(Agent.id == agent_id).execution_options(populate_existing=True)
    )).scalar_one()


async def _device_status(http, token) -> tuple[int, str | None]:
    r = await http.get(STATUS, headers=device_headers(token))
    return r.status_code, (r.json()["detail"]["code"] if r.status_code != 200 else None)


async def _hosted(db, account_id, creator_id) -> Agent:
    agent = Agent(account_id=account_id, creator_id=creator_id, name="Hosted",
                  slug=f"hosted-{uuid.uuid4().hex[:8]}", status="running", runtime_kind="fly-machine")
    db.add(agent)
    await db.commit()
    return agent


# ── List ──────────────────────────────────────────────────────────────────────


async def test_list_needs_a_session(anon_client, device):
    assert (await anon_client.get(LIST)).status_code == 401
    r = await anon_client.get(LIST, headers=device_headers(device.token))
    assert r.status_code == 401


async def test_list_shows_the_macs_of_the_account(anon_client, device, clock, db_session):
    await seed_billing(db_session)
    await ledger.ensure_billing_account(db_session, device.account_id)
    hosted = await _hosted(db_session, device.account_id, device.user_id)
    used = NOW + timedelta(minutes=3)
    (row,) = (await db_session.execute(select(GatewayTenantToken))).scalars().all()
    row.last_used_at = used
    db_session.add_all([
        *billed_call(device.account_id, device.agent_id, "op-1", 40, DAY + timedelta(hours=1)),
        *billed_call(device.account_id, device.agent_id, "op-2", 300, DAY - timedelta(days=3)),
        *billed_call(device.account_id, hosted.id, "op-3", 33, DAY + timedelta(hours=2)),
    ])
    await db_session.commit()
    # A rotation: two live tokens for the grace period.
    rotated = (await anon_client.post(
        "/api/agent/local/rotate", headers=device_headers(device.token),
    )).json()["credential"]

    r = await device.owner.get(LIST)
    assert r.status_code == 200, r.text
    out = r.json()
    assert set(out) == {"enabled", "limit", "agents"}
    assert (out["enabled"], out["limit"]) == (True, 3)
    (mac,) = out["agents"]                      # the hosted Luna is not a Mac
    old = device.out["credential"]
    mac["tokens"].sort(key=lambda t: t["token_id"] != rotated["token_id"])
    assert mac == {
        "id": str(device.agent_id),
        "name": "Studio MacBook",
        "slug": "mac-user-studio-macbook",
        "status": "linked",
        "device": {
            "label": "Studio MacBook", "platform": "macos", "os_version": "15.4",
            "app_version": "0.1.0", "arch": "arm64",
        },
        "created_at": device.out["agent"]["created_at"],
        "linked_at": "2026-11-22T10:00:00Z",
        "last_used_at": "2026-11-22T10:03:00Z",
        "tokens": [
            {
                "token_id": rotated["token_id"], "label": "Studio MacBook",
                "created_at": rotated["created_at"], "last_used_at": None,
                "expires_at": rotated["expires_at"],
            },
            {
                "token_id": old["token_id"], "label": "Studio MacBook",
                "created_at": old["created_at"], "last_used_at": "2026-11-22T10:03:00Z",
                "expires_at": "2026-11-22T10:10:00Z",       # its grace period
            },
        ],
        "limits": {"daily_limit_credits": 200, "monthly_limit_credits": None},
        "usage": {"today_credits": 40, "month_credits": 340},
    }
    # Token ids and dates, never a token.
    assert "lsv1-" not in r.text and "token_hash" not in r.text

    # Past its grace period the old token is no longer listed.
    clock(NOW + timedelta(seconds=600))
    (mac,) = (await device.owner.get(LIST)).json()["agents"]
    assert [t["token_id"] for t in mac["tokens"]] == [rotated["token_id"]]
    assert mac["last_used_at"] == "2026-11-22T10:03:00Z"     # the device's, not one token's

    limits = await db_session.get(AgentCreditLimit, device.agent_id)
    limits.daily_limit_credits, limits.monthly_limit_credits = None, 9000
    await db_session.commit()
    (mac,) = (await device.owner.get(LIST)).json()["agents"]
    assert mac["limits"] == {"daily_limit_credits": None, "monthly_limit_credits": 9000}


async def test_list_keeps_a_disconnected_mac_and_drops_a_deleted_one(
    anon_client, device, on, db_session,
):
    second = (await mac_link(anon_client, device_id=OTHER_DEVICE, label="Mac mini")).json()
    out = (await device.owner.get(LIST)).json()
    assert [a["name"] for a in out["agents"]] == ["Studio MacBook", "Mac mini"]     # oldest first

    assert (await device.owner.post(f"{LIST}/{device.agent_id}/revoke")).status_code == 200
    out = (await device.owner.get(LIST)).json()
    assert [(a["name"], a["status"], len(a["tokens"])) for a in out["agents"]] == [
        ("Studio MacBook", "unlinked", 0), ("Mac mini", "linked", 1),
    ]

    assert (await device.owner.delete(f"/api/agents/{second['agent']['id']}")).status_code == 200
    out = (await device.owner.get(LIST)).json()
    assert [a["name"] for a in out["agents"]] == ["Studio MacBook"]

    # Switched off, the list still answers and says so; the account's own cap shows.
    await on(enabled=False, cap_overrides={str(device.account_id): 7})
    out = (await device.owner.get(LIST)).json()
    assert (out["enabled"], out["limit"], len(out["agents"])) == (False, 7, 1)


async def test_list_of_another_account_is_empty(device, stranger):
    assert (await stranger.get(LIST)).json() == {"enabled": True, "limit": 3, "agents": []}


# ── Rename ────────────────────────────────────────────────────────────────────


async def test_rename_changes_the_name_and_nothing_else(anon_client, device, db_session):
    r = await device.owner.patch(f"{LIST}/{device.agent_id}", json={"name": "  Kitchen‮ Mac\n "})
    assert r.status_code == 200, r.text
    mac = r.json()
    assert (mac["id"], mac["name"], mac["slug"]) == (
        str(device.agent_id), "Kitchen Mac", "mac-user-studio-macbook",
    )
    assert mac["device"]["label"] == "Studio MacBook"           # what the Mac called itself
    assert [t["label"] for t in mac["tokens"]] == ["Studio MacBook"]
    assert mac == (await device.owner.get(LIST)).json()["agents"][0]

    agent = await _agent(db_session, device.agent_id)
    assert (agent.name, agent.slug, agent.status) == ("Kitchen Mac", "mac-user-studio-macbook", "linked")
    # The Mac keeps working and sees its new name.
    status = await anon_client.get(STATUS, headers=device_headers(device.token))
    assert status.json()["agent"]["name"] == "Kitchen Mac"

    # A disconnected Mac can be renamed too.
    assert (await device.owner.post(f"{LIST}/{device.agent_id}/revoke")).status_code == 200
    r = await device.owner.patch(f"{LIST}/{device.agent_id}", json={"name": "Old Mac"})
    assert (r.status_code, r.json()["name"], r.json()["status"]) == (200, "Old Mac", "unlinked")


@pytest.mark.parametrize("body", [
    {},
    {"name": ""},
    {"name": "   "},
    {"name": "​\n"},
    {"name": "x" * 65},
    {"name": 7},
    {"name": None},
    {"name": "Fine", "slug": "other"},
    {"name": "Fine", "status": "linked"},
])
async def test_rename_refuses_a_bad_body(device, db_session, body):
    r = await device.owner.patch(f"{LIST}/{device.agent_id}", json=body)
    assert r.status_code == 422, r.text
    agent = await _agent(db_session, device.agent_id)
    assert (agent.name, agent.status) == ("Studio MacBook", "linked")


async def test_rename_accepts_the_longest_name(device):
    r = await device.owner.patch(f"{LIST}/{device.agent_id}", json={"name": "x" * 64})
    assert (r.status_code, r.json()["name"]) == (200, "x" * 64)


# ── Revoke ────────────────────────────────────────────────────────────────────


async def test_revoke_kills_every_token_at_once(anon_client, device, db_session):
    other = (await anon_client.post(
        "/api/agent/local/rotate", headers=device_headers(device.token),
    )).json()["credential"]["token"]
    assert await _device_status(anon_client, other) == (200, None)       # warms the kind cache

    r = await device.owner.post(f"{LIST}/{device.agent_id}/revoke")
    assert (r.status_code, r.json()) == (200, {"revoked_tokens": 2, "status": "unlinked"})

    # No waiting for a cache to expire: the very next call of the Mac fails.
    assert await _device_status(anon_client, device.token) == (401, "token_revoked")
    assert await _device_status(anon_client, other) == (401, "token_revoked")
    assert await tokens.verify_token(db_session, device.token) is None
    assert await tokens.verify_token(db_session, other) is None
    agent = await _agent(db_session, device.agent_id)
    assert (agent.status, agent.deleted_at) == ("unlinked", None)
    assert (await la.agent_kind_cached(db_session, device.agent_id)).status == "unlinked"
    assert (await db_session.execute(select(BillingJob))).scalars().all() == []

    # Again: nothing left to revoke, same answer.
    r = await device.owner.post(f"{LIST}/{device.agent_id}/revoke")
    assert (r.status_code, r.json()) == (200, {"revoked_tokens": 0, "status": "unlinked"})

    # The Mac can sign in again and gets the same row back.
    again = (await mac_link(anon_client)).json()
    assert (again["created"], again["agent"]["id"]) == (False, str(device.agent_id))
    assert await _device_status(anon_client, again["credential"]["token"]) == (200, None)
    assert await _device_status(anon_client, device.token) == (401, "token_revoked")


async def test_revoke_works_while_the_feature_is_switched_off(anon_client, device, on, db_session):
    await on(enabled=False)
    r = await device.owner.post(f"{LIST}/{device.agent_id}/revoke")
    assert (r.status_code, r.json()["revoked_tokens"]) == (200, 1)
    await on(enabled=True)
    assert await _device_status(anon_client, device.token) == (401, "token_revoked")


@pytest.mark.parametrize("how", ["revoke", "delete"])
async def test_standard_hosting_period_ends_when_the_dashboard_disconnects_a_mac(
    anon_client, on, clock, db_session, session_client, monkeypatch, how,
):
    monkeypatch.setattr("cloud.billing.hosting.billing_mode", lambda: "enforce")
    await on(hosting_fee="standard")
    await seed_billing(db_session)
    await db_session.commit()
    code = (await mac_sign_in(anon_client))["code"]
    account = (await db_session.execute(select(Account).where(Account.slug == "mac-user"))).scalar_one()
    user = (await db_session.execute(select(User))).scalar_one()
    await ledger.create_grant(
        db_session, account_id=account.id, source_type="gift", source_key="fund:1", credits=3000,
        visible_category="gift", effective_at=NOW - timedelta(days=1), expires_at=None, now=NOW,
    )
    await db_session.commit()
    out = (await anon_client.post("/api/local-agents/link", json=mac_link_body(code))).json()
    period = (await db_session.execute(select(AgentHostingPeriod))).scalar_one()
    assert period.state == "active"
    balance = await ledger.posted_balance(db_session, account.id)

    owner = await session_client(user.id, account.id)
    if how == "revoke":
        r = await owner.post(f"{LIST}/{out['agent']['id']}/revoke")
    else:
        r = await owner.delete(f"/api/agents/{out['agent']['id']}")
    assert r.status_code == 200, r.text
    await db_session.refresh(period)
    assert period.state == "ended"
    assert await ledger.posted_balance(db_session, account.id) == balance     # no refund


@pytest.mark.parametrize("origin, allowed", [
    ("https://evil.example", False),
    ("http://localhost:8100", True),
])
async def test_mutations_check_the_origin(anon_client, device, db_session, origin, allowed):
    r = await device.owner.patch(
        f"{LIST}/{device.agent_id}", json={"name": "Renamed"}, headers={"Origin": origin},
    )
    assert r.status_code == (200 if allowed else 403)
    r = await device.owner.post(f"{LIST}/{device.agent_id}/revoke", headers={"Origin": origin})
    assert r.status_code == (200 if allowed else 403)
    agent = await _agent(db_session, device.agent_id)
    if allowed:
        assert (agent.name, agent.status) == ("Renamed", "unlinked")
    else:
        assert (agent.name, agent.status) == ("Studio MacBook", "linked")
        assert await _device_status(anon_client, device.token) == (200, None)


async def test_mutations_need_a_session(anon_client, device, db_session):
    for headers in ({}, device_headers(device.token)):
        r = await anon_client.patch(f"{LIST}/{device.agent_id}", json={"name": "X"}, headers=headers)
        assert r.status_code == 401
        r = await anon_client.post(f"{LIST}/{device.agent_id}/revoke", headers=headers)
        assert r.status_code == 401
        r = await anon_client.delete(f"/api/agents/{device.agent_id}", headers=headers)
        assert r.status_code == 401
    assert await tokens.verify_token(db_session, device.token) == device.agent_id


# ── Another account, or not a Mac ─────────────────────────────────────────────


async def test_another_accounts_session_gets_404_and_changes_nothing(
    anon_client, device, stranger, db_session,
):
    r = await stranger.patch(f"{LIST}/{device.agent_id}", json={"name": "Mine now"})
    assert (r.status_code, r.json()) == (404, NOT_FOUND)
    r = await stranger.post(f"{LIST}/{device.agent_id}/revoke")
    assert (r.status_code, r.json()) == (404, NOT_FOUND)
    r = await stranger.delete(f"/api/agents/{device.agent_id}")
    assert r.status_code == 404

    agent = await _agent(db_session, device.agent_id)
    assert (agent.name, agent.status, agent.deleted_at) == ("Studio MacBook", "linked", None)
    assert await tokens.verify_token(db_session, device.token) == device.agent_id
    assert await _device_status(anon_client, device.token) == (200, None)
    assert (await db_session.execute(select(BillingJob))).scalars().all() == []


async def test_a_session_for_an_account_the_user_left_is_refused(device, db_session, session_client):
    """A cookie that names the Mac's account but belongs to a user who is not
    a member of it opens nothing."""
    outsider = User(google_sub="outsider-sub", email="outsider@example.com", name="Outsider")
    db_session.add(outsider)
    await db_session.commit()
    forged = await session_client(outsider.id, device.account_id)
    assert (await forged.get(LIST)).status_code == 403
    assert (await forged.post(f"{LIST}/{device.agent_id}/revoke")).status_code == 403
    assert await tokens.verify_token(db_session, device.token) == device.agent_id


@pytest.mark.parametrize("which", ["hosted", "deleted", "unknown", "not-a-uuid"])
async def test_only_a_mac_of_the_account_can_be_renamed_or_revoked(
    anon_client, device, db_session, which,
):
    if which == "hosted":
        hosted = await _hosted(db_session, device.account_id, device.user_id)
        hosted_token = await tokens.issue_token(db_session, hosted.id)
        await db_session.commit()
        target = str(hosted.id)
    elif which == "deleted":
        agent = await _agent(db_session, device.agent_id)
        agent.deleted_at = NOW
        await db_session.commit()
        target = str(device.agent_id)
    else:
        target = str(uuid.uuid4()) if which == "unknown" else "not-a-uuid"

    r = await device.owner.patch(f"{LIST}/{target}", json={"name": "Renamed"})
    assert (r.status_code, r.json()) == (404, NOT_FOUND)
    r = await device.owner.post(f"{LIST}/{target}/revoke")
    assert (r.status_code, r.json()) == (404, NOT_FOUND)

    if which == "hosted":
        # The machine's token and name are untouched.
        assert await tokens.verify_token(db_session, hosted_token) == hosted.id
        assert (await _agent(db_session, hosted.id)).name == "Hosted"
    if which == "deleted":
        assert (await _agent(db_session, device.agent_id)).name == "Studio MacBook"
        assert await tokens.verify_token(db_session, device.token) == device.agent_id


# ── Delete ────────────────────────────────────────────────────────────────────


async def test_deleting_a_mac_revokes_its_tokens_in_the_same_request(
    anon_client, device, db_session, monkeypatch,
):
    assert await _device_status(anon_client, device.token) == (200, None)     # warms the kind cache

    r = await device.owner.delete(f"/api/agents/{device.agent_id}")
    assert (r.status_code, r.json()) == (200, {"ok": True})

    # Dead before any queued job has run.
    assert await tokens.verify_token(db_session, device.token) is None
    assert await _device_status(anon_client, device.token) == (401, "token_revoked")
    (row,) = (await db_session.execute(
        select(GatewayTenantToken).execution_options(populate_existing=True)
    )).scalars().all()
    assert row.revoked_at is not None
    agent = await _agent(db_session, device.agent_id)
    assert agent.deleted_at is not None
    assert agent.status == "unlinked"             # a local agent is never "stopped"
    assert (await la.agent_kind_cached(db_session, device.agent_id)).deleted is True
    assert (await device.owner.get(LIST)).json()["agents"] == []
    assert (await device.owner.delete(f"/api/agents/{device.agent_id}")).status_code == 404

    # The teardown job is still queued, as for any agent, and has no machine
    # to destroy: it must not build a runtime handle for a Mac.
    (job,) = (await db_session.execute(select(BillingJob))).scalars().all()
    assert (job.job_type, job.payload, job.dedupe_key) == (
        hosting.TEARDOWN_JOB, {"agent_id": str(device.agent_id)}, f"teardown:{device.agent_id}",
    )

    def _no_runtime():
        raise AssertionError("a local agent has no runtime to destroy")

    disconnected = []

    async def _disconnect(agent):
        disconnected.append(agent.id)

    monkeypatch.setattr("cloud.provisioning.workflow._get_runtime", _no_runtime)
    monkeypatch.setattr("cloud.scheduler_svc.provision.disconnect_agent", _disconnect)
    assert await hosting._handle_agent_teardown(db_session, job) == {"torn_down": str(device.agent_id)}
    agent = await _agent(db_session, device.agent_id)
    assert (agent.status, agent.runtime_ref, agent.internal_url) == ("unlinked", None, None)

    # The same Mac signing in afterwards is a new Luna.
    again = (await mac_link(anon_client)).json()
    assert again["created"] is True and again["agent"]["id"] != str(device.agent_id)
    assert await _device_status(anon_client, device.token) == (401, "token_revoked")


async def test_deleting_a_hosted_luna_is_as_before(admin_client, db_session, sample_agent):
    r = await admin_client.delete(f"/api/agents/{sample_agent.id}")
    assert r.status_code == 200
    agent = await _agent(db_session, sample_agent.id)
    assert agent.deleted_at is not None and agent.status == "stopped"
    (job,) = (await db_session.execute(select(BillingJob))).scalars().all()
    assert job.dedupe_key == f"teardown:{sample_agent.id}"


# ── Limits ────────────────────────────────────────────────────────────────────


async def test_the_existing_limits_endpoint_sets_the_limits_of_a_mac(
    anon_client, device, stranger, db_session,
):
    """PUT /api/billing/limits/{agent_id} is not new and not changed; the
    dashboard uses it for a Mac as for any Luna of the account."""
    body = {"daily_limit_credits": 750, "monthly_limit_credits": 9000}
    r = await stranger.put(f"/api/billing/limits/{device.agent_id}", json=body)
    assert r.status_code == 404
    r = await device.owner.put(f"/api/billing/limits/{device.agent_id}", json=body)
    assert r.status_code == 200, r.text

    limits = {"daily_limit_credits": 750, "monthly_limit_credits": 9000}
    (mac,) = (await device.owner.get(LIST)).json()["agents"]
    assert mac["limits"] == limits
    status = (await anon_client.get(STATUS, headers=device_headers(device.token))).json()
    assert {k: status["credits"][k] for k in limits} == limits
    row = await db_session.get(AgentCreditLimit, device.agent_id)
    assert row.updated_by == device.user_id


# ── Admin ─────────────────────────────────────────────────────────────────────


async def test_admin_list_shows_the_macs_of_every_account(
    anon_client, admin_client, device, clock, mac_identity, db_session, sample_agent,
):
    await ledger.ensure_billing_account(db_session, device.account_id)
    (row,) = (await db_session.execute(select(GatewayTenantToken))).scalars().all()
    row.last_used_at = NOW + timedelta(minutes=3)
    db_session.add_all(billed_call(device.account_id, device.agent_id, "op-1", 40, DAY + timedelta(hours=1)))
    db_session.add_all(billed_call(device.account_id, device.agent_id, "op-2", 9, DAY - timedelta(hours=1)))
    await db_session.commit()

    clock(NOW + timedelta(minutes=5))
    mac_identity.sign_in_as("mac-sub-2", "second.person@example.com", "Second Person")
    second = (await mac_link(anon_client, device_id=OTHER_DEVICE, label="Mac mini")).json()
    third = (await mac_link(anon_client, device_id=str(uuid.uuid4()), label="Old Mac")).json()
    gone = await _agent(db_session, uuid.UUID(third["agent"]["id"]))
    gone.deleted_at = NOW
    await db_session.commit()
    assert (await admin_client.post(f"{ADMIN}/{second['agent']['id']}/revoke")).status_code == 200

    r = await admin_client.get(ADMIN)
    assert r.status_code == 200, r.text
    out = r.json()
    assert set(out) == {"agents", "total"} and out["total"] == 2      # no hosted, no deleted
    assert out["agents"] == [                                          # newest first
        {
            "id": second["agent"]["id"], "account_id": second["account"]["id"],
            "account_slug": "second-person", "name": "Mac mini", "status": "unlinked",
            "label": "Mac mini", "last_used_at": None, "today_credits": 0, "live_tokens": 0,
        },
        {
            "id": str(device.agent_id), "account_id": str(device.account_id),
            "account_slug": "mac-user", "name": "Studio MacBook", "status": "linked",
            "label": "Studio MacBook", "last_used_at": "2026-11-22T10:03:00Z",
            "today_credits": 40, "live_tokens": 1,
        },
    ]
    assert "lsv1-" not in r.text

    page = (await admin_client.get(ADMIN, params={"limit": 1, "offset": 1})).json()
    assert (page["total"], [a["name"] for a in page["agents"]]) == (2, ["Studio MacBook"])
    assert (await admin_client.get(ADMIN, params={"limit": 0})).status_code == 422


async def test_admin_revoke_disconnects_a_mac_of_any_account_and_is_audited(
    anon_client, admin_client, admin_user, device, db_session,
):
    assert await _device_status(anon_client, device.token) == (200, None)
    r = await admin_client.post(f"{ADMIN}/{device.agent_id}/revoke")
    assert (r.status_code, r.json()) == (200, {"revoked_tokens": 1, "status": "unlinked"})
    assert await _device_status(anon_client, device.token) == (401, "token_revoked")
    assert await tokens.verify_token(db_session, device.token) is None
    assert (await _agent(db_session, device.agent_id)).status == "unlinked"

    r = await admin_client.post(f"{ADMIN}/{device.agent_id}/revoke")
    assert (r.status_code, r.json()) == (200, {"revoked_tokens": 0, "status": "unlinked"})

    rows = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == "local_agents.revoked").order_by(AuditLog.created_at)
    )).scalars().all()
    assert len(rows) == 2
    first = rows[0]
    assert (first.actor_user_id, first.target, first.account_id) == (
        admin_user.id, str(device.agent_id), device.account_id,
    )
    assert first.metadata_ == {"revoked_tokens": 1}
    assert (first.before_state, first.after_state) == ({"status": "linked"}, {"status": "unlinked"})
    assert rows[1].before_state == {"status": "unlinked"}


async def test_admin_revoke_reaches_a_deleted_mac(admin_client, device, db_session):
    """A tombstone whose token somehow survived can still be switched off."""
    agent = await _agent(db_session, device.agent_id)
    agent.deleted_at = NOW
    await db_session.commit()
    r = await admin_client.post(f"{ADMIN}/{device.agent_id}/revoke")
    assert (r.status_code, r.json()["revoked_tokens"]) == (200, 1)
    assert await tokens.verify_token(db_session, device.token) is None


@pytest.mark.parametrize("which", ["hosted", "unknown", "not-a-uuid"])
async def test_admin_revoke_is_404_for_anything_but_a_local_agent(
    admin_client, db_session, sample_agent, which,
):
    token = await tokens.issue_token(db_session, sample_agent.id)
    await db_session.commit()
    target = {"hosted": str(sample_agent.id), "unknown": str(uuid.uuid4())}.get(which, which)
    r = await admin_client.post(f"{ADMIN}/{target}/revoke")
    assert r.status_code == 404 and r.json()["detail"]["code"] == "not_found"
    assert await tokens.verify_token(db_session, token) == sample_agent.id
    assert (await _agent(db_session, sample_agent.id)).status == "running"
    assert (await db_session.execute(select(AuditLog))).scalars().all() == []


async def test_admin_endpoints_are_for_admins(anon_client, regular_client, admin_client, device, db_session):
    for http, expected in ((anon_client, 401), (regular_client, 403), (device.owner, 403)):
        assert (await http.get(ADMIN)).status_code == expected
        assert (await http.post(f"{ADMIN}/{device.agent_id}/revoke")).status_code == expected
    r = await anon_client.get(ADMIN, headers=device_headers(device.token))
    assert r.status_code == 401
    r = await admin_client.post(
        f"{ADMIN}/{device.agent_id}/revoke", headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 403
    assert await tokens.verify_token(db_session, device.token) == device.agent_id
    assert (await db_session.execute(select(AuditLog))).scalars().all() == []
