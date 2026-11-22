"""A local agent (a Luna on a user's Mac) is kept out of every hosted-only
path: the agent routes, the hosted web address, the channel routers, the
provisioning workflow and the hosting job handlers. Each test that refuses a
Mac also shows the hosted agent of the same account going through as before.
Nothing here may reach a runtime, a machine or another host: the fixtures
below make every such call fail the test."""

from __future__ import annotations

import importlib
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from cloud.api import agent_routes, feed_routes
from cloud.api import proxy as proxy_mod
from cloud.billing import benchmark, hosting, ledger
from cloud.billing.models import AgentHostingPeriod, BillingJob
from cloud.billing.seed import seed_billing
from cloud.db.models import Agent, ErrorEvent, FeedbackTicket, GatewayTenantToken, User
from cloud.gateway import local_agents as la
from cloud.gateway import local_limits, provision_env, tokens
from cloud.provisioning import workflow
from cloud.runtime import reconcile
from cloud.tests.conftest import mac_link

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 11, 22, 10, 0, 0, tzinfo=timezone.utc)


def refusal(feature: str) -> dict:
    return {"detail": {
        "code": "not_available_for_local_agent",
        "message": f"{feature} is not available for a Luna running on a Mac.",
    }}


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


class _NoOutboundClient:
    """``httpx`` as a module sees it, without a client to dial out with."""

    def __getattr__(self, name):
        if name == "AsyncClient":
            raise AssertionError("an outbound HTTP client must not be reached")
        return getattr(httpx, name)


@pytest.fixture(autouse=True)
def nothing_leaves(monkeypatch):
    """No runtime, no machine, no provisioning, no scheduler service. A test
    that wants one of them puts its own fake in place after this."""
    def _boom(what):
        def _raise(*a, **kw):
            raise AssertionError(f"{what} must not be reached")
        return _raise

    monkeypatch.setattr(workflow, "_get_runtime", _boom("a runtime"))
    monkeypatch.setattr(workflow, "provision_tenant_database", _boom("tenant database provisioning"))
    monkeypatch.setattr("cloud.runtime.fly_machines.FlyMachinesRuntime", _boom("the Fly client"))
    monkeypatch.setattr("cloud.scheduler_svc.provision.disconnect_agent", _boom("the scheduler service"))
    monkeypatch.setattr(agent_routes, "_tenant_request", _boom("a tenant request"))
    monkeypatch.setattr(agent_routes, "list_prefix_stats", _boom("the object store"))
    monkeypatch.setattr(proxy_mod, "_get_http_client", _boom("the proxy's HTTP client"))
    # Every module below dials out with ``httpx.AsyncClient``: here it cannot.
    for name in ("api.telegram_routes", "api.whatsapp_routes", "api.scheduler_routes",
                 "telegram.provision", "whatsapp.provision", "scheduler_svc.provision"):
        monkeypatch.setattr(importlib.import_module(f"cloud.{name}"), "httpx", _NoOutboundClient())


@pytest_asyncio.fixture
async def mac(db_session, admin_user, account, local_agent_policy):
    """A linked Mac in the test account, next to the hosted ``sample_agent``,
    with a live device token. The feature is switched on."""
    await local_agent_policy(enabled=True)
    agent = Agent(
        account_id=account.id, creator_id=admin_user.id, name="Studio Mac",
        slug="test-account-studio-mac", status=la.STATUS_LINKED,
        runtime_kind=la.LOCAL_RUNTIME_KIND,
        config_overrides={"local": {"device_id": str(uuid.uuid4()), "label": "Studio Mac"}},
    )
    db_session.add(agent)
    await db_session.flush()
    token = await tokens.issue_token(
        db_session, agent.id, label="Studio Mac",
        expires_at=datetime.now(timezone.utc) + timedelta(days=90),
    )
    await db_session.commit()
    return SimpleNamespace(agent=agent, id=agent.id, slug=agent.slug, token=token)


@pytest_asyncio.fixture
async def hosted_token(db_session, sample_agent):
    token = await tokens.issue_token(db_session, sample_agent.id)
    await db_session.commit()
    return token


async def _fresh(db, agent_id) -> Agent:
    return (await db.execute(
        select(Agent).where(Agent.id == agent_id).execution_options(populate_existing=True)
    )).scalar_one()


async def _count(db, model) -> int:
    return (await db.execute(select(func.count()).select_from(model))).scalar_one()


# ── /api/agents/{id}: start, stop, retry, upgrade, details ───────────────────

AGENT_ROUTES = [
    ("post", "start", "Starting a machine"),
    ("post", "stop", "Stopping a machine"),
    ("post", "retry", "Retrying provisioning"),
    ("get", "upgrade-check", "Upgrading a machine"),
    ("post", "upgrade", "Upgrading a machine"),
    ("get", "details", "The machine details page"),
]


@pytest.mark.parametrize("method,action,feature", AGENT_ROUTES)
async def test_hosted_only_agent_routes_refuse_a_mac(
    admin_client, db_session, mac, monkeypatch, method, action, feature,
):
    started = AsyncMock()
    monkeypatch.setattr(workflow, "provision_luna_for_account", started)
    r = await getattr(admin_client, method)(f"/api/agents/{mac.id}/{action}")
    assert (r.status_code, r.json()) == (409, refusal(feature))
    # Nothing was written and nothing was started: retry matters most.
    agent = await _fresh(db_session, mac.id)
    assert (agent.status, agent.runtime_ref, agent.error_message) == (la.STATUS_LINKED, None, None)
    assert agent.cached_metrics is None
    started.assert_not_called()
    assert await _count(db_session, BillingJob) == 0


async def test_the_same_routes_serve_the_hosted_agent_as_before(
    admin_client, db_session, sample_agent, mac, monkeypatch,
):
    base = f"/api/agents/{sample_agent.id}"
    r = await admin_client.post(f"{base}/start")          # already running: answered at once
    assert (r.status_code, r.json()["status"]) == (200, "running")

    r = await admin_client.get(f"{base}/upgrade-check")   # no main image in this database
    assert r.json() == {"upgradable": False, "reason": "No newer image is available."}
    r = await admin_client.post(f"{base}/upgrade")
    assert (r.status_code, r.json()) == (400, {"detail": "No image available to upgrade to"})

    metrics = AsyncMock(return_value={"compute": {"kind": "fly-machine"}, "storage_r2": {}, "storage_files": None})
    monkeypatch.setattr(agent_routes, "_refresh_metrics", metrics)
    r = await admin_client.get(f"{base}/details")
    assert r.status_code == 200 and r.json()["agent"]["id"] == str(sample_agent.id)
    metrics.assert_awaited_once()

    stopped = []

    class _Runtime:
        async def stop(self, handle):
            stopped.append((handle.runtime_kind, handle.runtime_ref))

    monkeypatch.setattr(workflow, "_get_runtime", _Runtime)
    r = await admin_client.post(f"{base}/stop")
    assert (r.status_code, r.json()["status"]) == (200, "stopped")
    assert stopped == [("fly-machine", "machine-123")]

    started = AsyncMock()
    monkeypatch.setattr(workflow, "provision_luna_for_account", started)
    r = await admin_client.post(f"{base}/retry")
    assert (r.status_code, r.json()["status"]) == (200, "provisioning")
    started.assert_called_once_with(str(sample_agent.account_id), agent_id=str(sample_agent.id))


# ── GET /api/agents and the two caps ─────────────────────────────────────────


async def test_the_list_hides_a_mac_unless_asked(admin_client, db_session, admin_user, account, sample_agent, mac):
    # A hosted row that has no runtime_kind yet (still provisioning) is listed.
    db_session.add(Agent(account_id=account.id, creator_id=admin_user.id, name="New",
                         slug="test-account-new", status="provisioning"))
    await db_session.commit()

    def names(r):
        return sorted(a["name"] for a in r.json())

    assert names(await admin_client.get("/api/agents")) == ["New", "Test Agent"]
    assert names(await admin_client.get("/api/agents?include_local=0")) == ["New", "Test Agent"]
    r = await admin_client.get("/api/agents?include_local=1")
    assert names(r) == ["New", "Studio Mac", "Test Agent"]
    kinds = {a["name"]: a["runtime_kind"] for a in r.json()}
    assert kinds == {"New": None, "Studio Mac": "local", "Test Agent": "fly-machine"}


async def test_the_hosted_cap_does_not_count_a_mac(
    admin_client, db_session, account, sample_agent, mac, monkeypatch,
):
    monkeypatch.setattr("cloud.billing.hosting.billing_mode", lambda: "enforce")
    await seed_billing(db_session)
    billing_account = await ledger.ensure_billing_account(db_session, account.id)
    billing_account.active_luna_cap_override = 2
    await ledger.create_grant(
        db_session, account_id=account.id, source_type="gift", source_key=f"fund:{uuid.uuid4()}",
        credits=5000, visible_category="gift", effective_at=NOW - timedelta(days=1),
        expires_at=None, now=NOW,
    )
    await db_session.commit()

    # One hosted Luna and one Mac: with a cap of 2 a second hosted Luna fits.
    r = await admin_client.post("/api/agents", json={"name": "Second Luna"})
    assert r.status_code == 201, r.text
    r = await admin_client.post("/api/agents", json={"name": "Third Luna"})
    assert (r.status_code, r.json()["detail"]["code"]) == (402, "active_luna_limit")


async def test_the_mac_cap_does_not_count_hosted_lunas(anon_client, db_session, local_agent_policy, mac_identity):
    await local_agent_policy(enabled=True, max_per_account=1)
    first = await mac_link(anon_client)
    assert first.status_code == 200, first.text
    account_id = uuid.UUID(first.json()["account"]["id"])
    user = (await db_session.execute(select(User).where(User.email == "mac.user@example.com"))).scalar_one()
    for n in range(3):
        db_session.add(Agent(account_id=account_id, creator_id=user.id, name=f"Hosted {n}",
                             slug=f"hosted-{n}", status="running", runtime_kind="fly-machine"))
    await db_session.commit()

    # The same Mac signs in again with three hosted Lunas beside it: allowed.
    again = await mac_link(anon_client)
    assert again.status_code == 200 and again.json()["agent"]["id"] == first.json()["agent"]["id"]
    # A second Mac is over the cap of one.
    other = await mac_link(anon_client, device_id=str(uuid.uuid4()), label="Second Mac")
    assert (other.status_code, other.json()["detail"]["code"]) == (409, "local_agent_limit")


# ── /a/{slug}: the hosted web address ─────────────────────────────────────────


async def test_the_hosted_address_refuses_a_mac(admin_client, anon_client, mac, monkeypatch):
    woke = AsyncMock()
    monkeypatch.setattr(proxy_mod, "_spawn_wake", woke)
    address = refusal("The hosted web address")

    r = await admin_client.get(f"/a/{mac.slug}/", headers={"accept": "text/html"})
    assert (r.status_code, r.json()) == (409, address)
    r = await admin_client.post(f"/a/{mac.slug}/api/chat", json={})
    assert (r.status_code, r.json()) == (409, address)
    # The sessionless, token-gated GET.
    r = await anon_client.get(f"/a/{mac.slug}/api/p/plugin-playbooks/delegations/abc123/card")
    assert (r.status_code, r.json()) == (409, address)

    r = await admin_client.get(f"/a/{mac.slug}/__luna_ready")
    assert (r.status_code, r.json()) == (200, {
        "ready": False, "state": "failed", "detail": "This Luna runs on a Mac. Open the Luna app.",
    })
    woke.assert_not_called()


async def test_the_hosted_address_still_reaches_a_hosted_agents_machine(
    admin_client, sample_agent, mac, monkeypatch,
):
    probed = []

    class _Client:
        async def get(self, url, headers=None, **kw):
            probed.append((url, headers))
            return SimpleNamespace(status_code=200)

    monkeypatch.setattr(proxy_mod, "_get_http_client", _Client)
    r = await admin_client.get(f"/a/{sample_agent.slug}/__luna_ready")
    assert (r.status_code, r.json()) == (200, {"ready": True})
    assert probed == [("https://luna-agents.fly.dev/api/health", {"fly-force-instance-id": "machine-123"})]


async def test_nothing_wakes_a_mac_whatever_its_row_holds(mac, monkeypatch):
    monkeypatch.setenv("FLY_API_TOKEN", "test-token")
    blocked = AsyncMock(side_effect=AssertionError("not even the hosting state is read"))
    monkeypatch.setattr(hosting, "hosting_blocked", blocked)
    row = Agent(id=mac.id, slug=mac.slug, status="stopped", runtime_kind="local",
                runtime_ref="machine-of-nobody", internal_url="https://example.invalid")
    assert await proxy_mod._try_wake_agent(row) is False


async def test_the_websocket_closes_for_a_mac_and_goes_on_for_a_hosted_agent(
    _patch_db, mac, sample_agent, monkeypatch,
):
    path = "api/p/luna-macrunner/ws"    # token-gated: resolved by slug, no session

    def _socket():
        return SimpleNamespace(close=AsyncMock(), accept=AsyncMock(), cookies={},
                               url=SimpleNamespace(query=""))

    ws = _socket()
    await proxy_mod.proxy_websocket(ws, mac.slug, path)
    ws.close.assert_awaited_once_with(code=proxy_mod.WS_CLOSE_LOCAL_AGENT)
    ws.accept.assert_not_called()

    dialled = []

    def _connect(target, **kw):
        dialled.append(target)
        raise RuntimeError("no upstream in a test")

    with monkeypatch.context() as m:
        import websockets
        m.setattr(websockets, "connect", _connect)
        ws = _socket()
        await proxy_mod.proxy_websocket(ws, sample_agent.slug, path)
    ws.accept.assert_awaited_once()
    assert dialled == [f"wss://luna-agents.fly.dev/{path}"]


@pytest.mark.parametrize("channel", ["telegram", "whatsapp", "scheduler"])
async def test_inbound_relays_do_not_know_a_mac(anon_client, mac, sample_agent, channel):
    leaf = "fire" if channel == "scheduler" else "inbound"
    r = await anon_client.post(f"/api/webhooks/{channel}/{mac.slug}/{leaf}", json={})
    assert (r.status_code, r.json()) == (404, {"detail": "Unknown agent"})
    # The hosted agent is found and the relay goes on to its machine (which
    # this test does not let it reach).
    with pytest.raises(AssertionError, match="outbound HTTP client"):
        await anon_client.post(f"/api/webhooks/{channel}/{sample_agent.slug}/{leaf}", json={})


# ── Agent-token routers that are closed to a Mac ─────────────────────────────

CHANNEL_ROUTES = [
    ("post", "/api/agent/whatsapp/connect", "WhatsApp"),
    ("get", "/api/agent/whatsapp/qr", "WhatsApp"),
    ("get", "/api/agent/whatsapp/status", "WhatsApp"),
    ("delete", "/api/agent/whatsapp/connect", "WhatsApp"),
    ("post", "/api/agent/telegram/connect", "Telegram"),
    ("get", "/api/agent/telegram/status", "Telegram"),
    ("delete", "/api/agent/telegram/connect", "Telegram"),
    ("post", "/api/agent/scheduler/connect", "The scheduler"),
    ("get", "/api/agent/scheduler/status", "The scheduler"),
    ("delete", "/api/agent/scheduler/connect", "The scheduler"),
    ("post", "/api/agent/webhooks/hooks", "Webhooks"),
    ("get", "/api/agent/webhooks/hooks", "Webhooks"),
    ("patch", "/api/agent/webhooks/hooks/some-hook", "Webhooks"),
    ("delete", "/api/agent/webhooks/hooks/some-hook", "Webhooks"),
]


@pytest.mark.parametrize("method,path,feature", CHANNEL_ROUTES)
async def test_channel_routes_refuse_a_macs_token(anon_client, mac, hosted_token, method, path, feature):
    # A body the route's own validation lets through: FastAPI checks the body
    # before the handler looks at the token, for a Mac as for a hosted agent.
    kwargs = {"json": {"bot_token": "123:test"}} if method in ("post", "patch") else {}
    r = await getattr(anon_client, method)(path, headers=bearer(mac.token), **kwargs)
    assert (r.status_code, r.json()) == (409, refusal(feature))

    # The hosted agent's token passes the same door: whatever it is told next
    # (not configured, bad body, unknown hook), it is not this refusal.
    try:
        r = await getattr(anon_client, method)(path, headers=bearer(hosted_token), **kwargs)
    except AssertionError as exc:       # it went on to call the channel service
        assert "must not be reached" in str(exc)
    else:
        assert r.status_code != 409, r.text
        assert "not_available_for_local_agent" not in r.text


@pytest.mark.parametrize("router", ["whatsapp", "telegram", "scheduler", "webhook"])
async def test_channel_routers_resolve_a_hosted_token_as_before(_patch_db, sample_agent, hosted_token, router):
    module = importlib.import_module(f"cloud.api.{router}_agent_routes")
    agent = await module._agent_from_token(f"Bearer {hosted_token}", None)
    assert agent.id == sample_agent.id
    agent = await module._agent_from_token(None, hosted_token)
    assert agent.id == sample_agent.id


# ── Agent-token routers that stay open to a Mac: errors, feedback, feed ──────

ERRORS = "/api/agent/errors"
TICKETS = "/api/agent/feedback/tickets"
FEED = "/api/agent/chats/events"
EVENT = {"events": [{"kind": "llm_error", "message": "boom", "severity": "error"}]}
TICKET = {"title": "It broke", "body": "Here is how.", "category": "bug"}


async def test_error_reports_from_a_mac_are_marked_and_can_be_switched_off(
    anon_client, db_session, mac, hosted_token, local_agent_policy,
):
    r = await anon_client.post(ERRORS, headers=bearer(mac.token), json=EVENT)
    assert (r.status_code, r.json()) == (202, {"accepted": 1})
    r = await anon_client.post(ERRORS, headers=bearer(hosted_token), json=EVENT)
    assert (r.status_code, r.json()) == (202, {"accepted": 1})
    rows = {e.agent_id: e for e in (await db_session.execute(select(ErrorEvent))).scalars().all()}
    assert rows[mac.id].context["server"] == {"slug": mac.slug, "runtime_kind": "local"}
    hosted_row = next(e for agent_id, e in rows.items() if agent_id != mac.id)
    assert hosted_row.context["server"] == {
        "slug": "test-account-test-agent", "image_version": "0.01.001", "runtime_ref": "machine-123",
    }

    await local_agent_policy(accept_error_reports=False)
    r = await anon_client.post(ERRORS, headers=bearer(mac.token), json=EVENT)
    assert (r.status_code, r.json()) == (202, {"accepted": 0})     # taken and dropped
    r = await anon_client.post(ERRORS, headers=bearer(hosted_token), json=EVENT)
    assert (r.status_code, r.json()) == (202, {"accepted": 1})     # the switch is about Macs
    assert await _count(db_session, ErrorEvent) == 3


@pytest.mark.parametrize("how,expected", [
    ("switch", (401, "local_agents_disabled")),
    ("unlinked", (401, "agent_unlinked")),
    ("account", (403, "account_unavailable")),
])
@pytest.mark.parametrize("method,path,body", [
    ("post", ERRORS, EVENT), ("post", TICKETS, TICKET), ("get", TICKETS, None), ("post", FEED, {"events": []}),
])
async def test_open_routers_make_the_gateways_checks_for_a_mac(
    anon_client, db_session, mac, hosted_token, local_agent_policy, account,
    how, expected, method, path, body,
):
    if how == "switch":
        await local_agent_policy(enabled=False)
    elif how == "unlinked":
        (await _fresh(db_session, mac.id)).status = la.STATUS_UNLINKED
    else:
        account.status = "suspended"
    await db_session.commit()
    kwargs = {"json": body} if body is not None else {}
    r = await getattr(anon_client, method)(path, headers=bearer(mac.token), **kwargs)
    assert (r.status_code, r.json()["detail"]["code"]) == expected
    assert await _count(db_session, ErrorEvent) == 0 and await _count(db_session, FeedbackTicket) == 0
    if how != "account":
        # None of this is asked of a hosted agent.
        r = await getattr(anon_client, method)(path, headers=bearer(hosted_token), **kwargs)
        assert r.status_code in (200, 201, 202), r.text


async def test_a_dead_mac_token_is_refused_on_the_open_routers(anon_client, db_session, mac):
    row = (await db_session.execute(
        select(GatewayTenantToken).where(GatewayTenantToken.agent_id == mac.id)
    )).scalar_one()
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db_session.commit()
    for method, path, body in (("post", ERRORS, EVENT), ("post", TICKETS, TICKET), ("post", FEED, {"events": []})):
        r = await getattr(anon_client, method)(path, headers=bearer(mac.token), json=body)
        assert (r.status_code, r.json()) == (401, {"detail": "Invalid device token"})


async def test_open_routers_count_in_the_device_bucket_for_a_mac_only(anon_client, mac, hosted_token):
    for _ in range(local_limits.DEVICE_ROUTES_BURST):
        r = await anon_client.post(ERRORS, headers=bearer(mac.token), json={"events": []})
        assert r.status_code == 202
    r = await anon_client.post(ERRORS, headers=bearer(mac.token), json={"events": []})
    assert (r.status_code, r.json()["detail"]["code"]) == (429, "rate_limited")
    assert int(r.headers["retry-after"]) >= 1
    r = await anon_client.get(TICKETS, headers=bearer(mac.token))      # the same bucket
    assert r.status_code == 429
    for _ in range(local_limits.DEVICE_ROUTES_BURST + 5):
        r = await anon_client.post(ERRORS, headers=bearer(hosted_token), json={"events": []})
        assert r.status_code == 202


async def test_feedback_from_a_mac_is_marked_and_refused_when_switched_off(
    anon_client, db_session, mac, hosted_token, local_agent_policy,
):
    r = await anon_client.post(TICKETS, headers=bearer(mac.token), json=TICKET)
    assert r.status_code == 201, r.text
    ticket = (await db_session.execute(select(FeedbackTicket))).scalar_one()
    assert ticket.agent_id == mac.id
    assert ticket.context["server"] == {"slug": mac.slug, "runtime_kind": "local"}

    await local_agent_policy(accept_feedback=False)
    for method, path, body in (
        ("post", TICKETS, TICKET), ("get", TICKETS, None),
        ("get", "/api/agent/feedback/updates", None), ("get", f"{TICKETS}/{ticket.id}", None),
        ("post", f"{TICKETS}/{ticket.id}/replies", {"body": "more"}),
    ):
        kwargs = {"json": body} if body is not None else {}
        r = await getattr(anon_client, method)(path, headers=bearer(mac.token), **kwargs)
        assert (r.status_code, r.json()) == (409, refusal("Feedback")), path
    assert await _count(db_session, FeedbackTicket) == 1

    r = await anon_client.post(TICKETS, headers=bearer(hosted_token), json=TICKET)
    assert r.status_code == 201
    hosted_ticket = (await db_session.execute(
        select(FeedbackTicket).where(FeedbackTicket.agent_id != mac.id)
    )).scalar_one()
    assert "runtime_kind" not in hosted_ticket.context["server"]


async def test_the_chat_feed_takes_a_macs_events_only_when_switched_on(
    anon_client, mac, hosted_token, local_agent_policy, monkeypatch,
):
    applied = AsyncMock(return_value=[])
    monkeypatch.setattr(feed_routes.index, "apply_events", applied)
    batch = {"events": [{"type": "message", "conversation_id": "c1"}]}

    r = await anon_client.post(FEED, headers=bearer(mac.token), json=batch)     # off by default
    assert (r.status_code, r.json()) == (202, {"accepted": 0})
    applied.assert_not_called()

    r = await anon_client.post(FEED, headers=bearer(hosted_token), json=batch)
    assert (r.status_code, r.json()) == (202, {"accepted": 1, "changed": 0})
    assert applied.await_count == 1

    await local_agent_policy(accept_chat_feed=True)
    r = await anon_client.post(FEED, headers=bearer(mac.token), json=batch)
    assert (r.status_code, r.json()) == (202, {"accepted": 1, "changed": 0})
    assert applied.await_count == 2


# ── Provisioning and the hosted env ───────────────────────────────────────────


async def test_no_provisioning_entry_builds_anything_for_a_mac(_patch_db, db_session, account, mac, sample_image):
    assert await workflow.provision_luna_for_account(account.id, agent_id=mac.id) is None
    assert await workflow.provision_luna_for_account_with_image(
        account.id, agent_id=mac.id, image_id=sample_image.id) is None
    agent = await _fresh(db_session, mac.id)
    assert (agent.status, agent.runtime_ref, agent.error_message) == (la.STATUS_LINKED, None, None)

    # The one place every path ends in refuses before the tenant database.
    with pytest.raises(workflow.LocalAgentNotProvisioned):
        await workflow._provision_core(account, agent, image_tag="t", image_version=None, image_config={})
    assert (await _fresh(db_session, mac.id)).status == la.STATUS_LINKED


async def test_provisioning_without_an_agent_id_never_picks_a_mac(
    _patch_db, db_session, account, mac, monkeypatch,
):
    core = AsyncMock(side_effect=lambda account, agent, **kw: agent)
    monkeypatch.setattr(workflow, "_provision_core", core)
    made = await workflow.provision_luna_for_account(account.id)
    assert made.id != mac.id and made.runtime_kind is None and made.slug == "test-account-my-luna"
    assert (await _fresh(db_session, mac.id)).status == la.STATUS_LINKED

    # With a hosted agent that is running, it is found as before: the Mac
    # beside it is not a second match.
    made.status = "running"
    (await _fresh(db_session, made.id)).status = "running"
    await db_session.commit()
    again = await workflow.provision_luna_for_account(account.id)
    assert again.id == made.id and core.await_count == 1


async def test_the_hosted_env_builder_refuses_a_mac_before_issuing_a_token(
    db_session, mac, sample_agent,
):
    assert provision_env.LOCAL_RUNTIME_KIND == la.LOCAL_RUNTIME_KIND
    before = await _count(db_session, GatewayTenantToken)
    with pytest.raises(provision_env.LocalAgentEnvRefused):
        await provision_env.build_gateway_env(db_session, mac.id)
    assert await _count(db_session, GatewayTenantToken) == before
    assert await tokens.verify_token(db_session, mac.token) == mac.id      # the Mac keeps its token

    env = await provision_env.build_gateway_env(db_session, sample_agent.id)
    assert await tokens.verify_token(db_session, env["LUNA_GATEWAY_TOKEN"]) == sample_agent.id


# ── Hosting job handlers, the reconciler ──────────────────────────────────────


async def _period(db, agent, state) -> AgentHostingPeriod:
    period = AgentHostingPeriod(
        agent_id=agent.id, account_id=agent.account_id, starts_at=NOW,
        ends_at=NOW + timedelta(days=30), price_credits=999, state=state,
    )
    db.add(period)
    await db.commit()
    return period


async def test_a_provision_job_for_a_mac_builds_nothing_and_stops_its_period(
    _patch_db, db_session, mac, monkeypatch,
):
    started = AsyncMock()
    monkeypatch.setattr(workflow, "provision_luna_for_account", started)
    period = await _period(db_session, mac.agent, "pending")
    job = SimpleNamespace(payload={
        "period_id": str(period.id), "account_id": str(mac.agent.account_id), "agent_id": str(mac.id),
    })
    assert await hosting._handle_hosting_provision(db_session, job) == {"skipped": "local agent"}
    assert period.state == "stopped"
    started.assert_not_called()
    assert (await _fresh(db_session, mac.id)).status == la.STATUS_LINKED


async def test_suspend_and_teardown_jobs_touch_no_runtime_for_a_mac(db_session, mac):
    # Even if the row held a machine id: the autouse fixture fails the test
    # when a runtime is built or the scheduler service is called.
    agent = await _fresh(db_session, mac.id)
    agent.runtime_ref, agent.internal_url = "machine-of-nobody", "https://example.invalid"
    await db_session.commit()
    job = SimpleNamespace(payload={"agent_id": str(mac.id)})

    assert await hosting._handle_hosting_suspend(db_session, job) == {"skipped": "local agent"}
    assert (await _fresh(db_session, mac.id)).status == la.STATUS_LINKED

    agent.deleted_at = datetime.now(timezone.utc)
    await db_session.commit()
    assert await hosting._handle_agent_teardown(db_session, job) == {"torn_down": str(mac.id)}
    assert await tokens.verify_token(db_session, mac.token) is None        # still revoked here
    agent = await _fresh(db_session, mac.id)
    assert (agent.runtime_ref, agent.internal_url) == (None, None)


async def test_the_reconciler_ignores_a_mac(_patch_db, db_session, mac, sample_agent):
    class _Fly:
        async def list_machines(self):
            return []

    assert await reconcile.reconcile_once(_Fly()) == 1
    assert (await _fresh(db_session, sample_agent.id)).status == "error"   # its machine is gone
    assert (await _fresh(db_session, mac.id)).status == la.STATUS_LINKED

    # Even a row that says "running" and names a machine Fly does not know.
    agent = await _fresh(db_session, mac.id)
    agent.status, agent.runtime_ref = "running", "machine-of-nobody"
    await db_session.commit()
    assert await reconcile.reconcile_once(_Fly()) == 0
    agent = await _fresh(db_session, mac.id)
    assert (agent.status, agent.error_message) == ("running", None)


# ── Admin actions on one agent ────────────────────────────────────────────────


async def test_admin_actions_on_one_agent_refuse_a_mac(admin_client, db_session, mac, sample_agent):
    r = await admin_client.post("/api/admin/plugin-catalog/install",
                                json={"agent_id": str(mac.id), "plugin_name": "plugin-anything"})
    assert (r.status_code, r.json()) == (409, refusal("Installing a plugin from the admin console"))
    assert "installed_plugins" not in ((await _fresh(db_session, mac.id)).config_overrides or {})

    before = await _count(db_session, GatewayTenantToken)
    r = await admin_client.post(f"/api/admin/gateway/agents/{mac.id}/token?revoke_existing=true")
    assert (r.status_code, r.json()) == (409, refusal("Issuing a token from the admin console"))
    assert await _count(db_session, GatewayTenantToken) == before
    assert await tokens.verify_token(db_session, mac.token) == mac.id
    r = await admin_client.post(f"/api/admin/gateway/agents/{sample_agent.id}/token")
    assert r.status_code == 200 and r.json()["token"].startswith("lsv1-")

    target = {"target": True, "reason": "test"}
    r = await admin_client.post(f"/api/admin/pricing/benchmark/targets/{mac.id}", json=target)
    assert (r.status_code, r.json()) == (409, refusal("The pricing benchmark"))
    r = await admin_client.post(f"/api/admin/pricing/benchmark/targets/{sample_agent.id}", json=target)
    assert r.status_code == 200, r.text

    flagged = {"benchmark": {"target": True}}
    assert benchmark.is_benchmark_target(Agent(runtime_kind="local", config_overrides=flagged)) is False
    assert benchmark.is_benchmark_target(Agent(runtime_kind="fly-machine", config_overrides=flagged)) is True
    assert benchmark.is_benchmark_target(Agent(runtime_kind=None, config_overrides=flagged)) is True


# ── Billing summaries ─────────────────────────────────────────────────────────


async def test_billing_summaries_tell_a_mac_from_a_hosted_luna(admin_client, db_session, mac, sample_agent):
    await seed_billing(db_session)
    await ledger.ensure_billing_account(db_session, mac.agent.account_id)
    await db_session.commit()

    hosting_rows = (await admin_client.get("/api/billing/summary")).json()["hosting"]
    assert [h["agent_id"] for h in hosting_rows] == [str(sample_agent.id)]     # no period, hosted: listed
    assert hosting_rows[0]["state"] is None

    await _period(db_session, mac.agent, "active")          # the owner's policy charges this Mac
    hosting_rows = (await admin_client.get("/api/billing/summary")).json()["hosting"]
    assert {h["agent_id"]: h["state"] for h in hosting_rows} == {
        str(sample_agent.id): None, str(mac.id): "active",
    }

    per_luna = (await admin_client.get("/api/billing/usage/summary?range=28d")).json()["per_luna"]
    assert {p["agent_name"]: p["runtime_kind"] for p in per_luna} == {
        "Test Agent": "fly-machine", "Studio Mac": "local",
    }
