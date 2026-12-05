"""A Luna on a user's Mac at the gateway proxy: metered whatever the global
billing mode says, limited per device, and refused with a reason the app can
read. The Mac is linked through the real routes; the upstream is a fake, as
in test_gateway_billing.py, whose fixtures these follow."""

from __future__ import annotations

import asyncio
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse

from cloud.api import gateway_proxy
from cloud.billing import ledger, rating
from cloud.billing import worker as billing_worker
from cloud.billing.models import AgentHostingPeriod, BillableEvent, BillingHold, RatedCharge
from cloud.billing.seed import seed_billing
from cloud.db.models import (
    Account,
    Agent,
    ErrorEvent,
    GatewayKey,
    GatewayModel,
    GatewayService,
    GatewayTenantToken,
    PluginCatalogEntry,
    UsageEvent,
)
from cloud.gateway import local_agents, local_limits, tokens
from cloud.gateway.crypto import encrypt_key
from cloud.gateway.registry import default_names
from cloud.tests.conftest import device_headers, mac_link

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 7, 14, 12, 0, 0, tzinfo=timezone.utc)
# The provider key of the pool, made up for this run. No test may see the
# Mac's own token upstream, and no Mac may see this.
POOL_KEY = "pool-" + secrets.token_urlsafe(18)
ECHO_KEY = "pool-" + secrets.token_urlsafe(18)

_PAYLOAD = {
    "id": "msg_x", "model": "claude-opus-4-6",
    "content": [{"type": "text", "text": "a completion"}],
    "usage": {"input_tokens": 1000, "output_tokens": 500},
}
_MSG_BODY = json.dumps({
    "model": "claude-opus-4-6", "max_tokens": 100,
    "messages": [{"role": "user", "content": "a prompt"}],
})


@pytest.fixture(autouse=True)
def _fresh_rating_caches():
    rating.invalidate_rating_caches()
    yield
    rating.invalidate_rating_caches()


@pytest.fixture(autouse=True)
def _inline_bookkeeping(monkeypatch):
    """The proxy's two fire-and-forget writes open a session next to the
    request's own. On the test engine (one shared in-memory SQLite
    connection) interleaved transactions clobber each other, so the key
    bookkeeping is dropped and the token's last_used_at is written inline."""
    async def _noop(key_id):
        return None
    monkeypatch.setattr(gateway_proxy, "_mark_key_used_bg", _noop)
    monkeypatch.setattr(gateway_proxy, "_record_token_use", gateway_proxy._touch_token_now)


@pytest.fixture(autouse=True)
def _reset_error_sink():
    from cloud.observability import error_sink
    error_sink._buckets.clear()
    yield
    error_sink._buckets.clear()


class Clock:
    def __init__(self, at: float = 5000.0) -> None:
        self.at = at

    def __call__(self) -> float:
        return self.at

    def advance(self, seconds: float) -> None:
        self.at += seconds


# ── The upstream, faked ───────────────────────────────────────────────────────

class Upstream:
    """Stand-in for every provider. ``calls`` is what it was sent;
    ``in_flight`` is the limiter's count of the watched device at the moment
    each request arrived. ``fail`` and ``status`` make it misbehave;
    ``hold`` parks every request until its gate (``gates``) is opened."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.in_flight: list[int] = []
        self.watch: uuid.UUID | None = None
        self.fail: Exception | None = None
        self.status = 200
        self.hold = False
        self.gates: list[asyncio.Event] = []
        self.stream: httpx.AsyncByteStream | None = None

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append({
            "url": str(request.url),
            "headers": dict(request.headers),
            "body": request.content.decode() if request.content else "",
        })
        if self.watch is not None:
            self.in_flight.append(local_limits.in_flight(self.watch))
        if self.hold:
            gate = asyncio.Event()
            self.gates.append(gate)
            await gate.wait()
        if self.fail is not None:
            raise self.fail
        if self.stream is not None:
            return httpx.Response(
                200, stream=self.stream, headers={"content-type": "text/event-stream"},
            )
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"message": "upstream said no"}})
        return httpx.Response(200, json=_PAYLOAD, headers={"request-id": "req_up1"})


@pytest.fixture
def upstream(monkeypatch):
    up = Upstream()
    client = httpx.AsyncClient(transport=httpx.MockTransport(up.handler))
    monkeypatch.setattr(gateway_proxy, "_get_client", lambda: client)
    return up


# ── A linked Mac with a funded account ────────────────────────────────────────

async def _grant(db, account_id, credits: int) -> None:
    await ledger.create_grant(
        db, account_id=account_id, source_type="gift",
        source_key=f"test:{uuid.uuid4()}", credits=credits,
        visible_category="gift", effective_at=NOW - timedelta(days=1),
        expires_at=None, now=NOW,
    )
    await db.commit()


@pytest_asyncio.fixture
async def link(anon_client, db_session, local_agent_policy, mac_identity, upstream):
    """``mac = await link(credits=100, **policy)``: the gateway seeded (the
    anthropic service the allow list names and an ``echo-test`` service it
    does not, a pool key each, one catalog model, published prices), the
    feature switched on with ``policy``, a Mac linked through the real
    routes, and its account's wallet holding exactly ``credits``."""
    async def _link(*, credits: int = 100, **policy):
        db_session.add(GatewayService(
            slug="anthropic", display_name="Anthropic",
            upstream_url="http://upstream.test", auth_style="header:x-api-key",
            **default_names("anthropic"),
        ))
        db_session.add(GatewayService(
            slug="echo-test", display_name="Echo", upstream_url="http://echo.test",
            auth_style="header:x-api-key", **default_names("echo-test"),
        ))
        db_session.add(GatewayKey(
            service_slug="anthropic", scope="global", priority=1,
            api_key_enc=encrypt_key(POOL_KEY), label="main", is_active=True,
        ))
        db_session.add(GatewayKey(
            service_slug="echo-test", scope="global", priority=1,
            api_key_enc=encrypt_key(ECHO_KEY), label="main", is_active=True,
        ))
        db_session.add(GatewayModel(provider="anthropic", model="claude-opus-4-6",
                                    kinds=["reasoning"], aliases=["opus"], enabled=True))
        await db_session.commit()

        await local_agent_policy(enabled=True, **policy)
        r = await mac_link(anon_client)
        assert r.status_code == 200, r.text
        out = r.json()
        mac = SimpleNamespace(
            token=out["credential"]["token"],
            agent_id=uuid.UUID(out["agent"]["id"]),
            account_id=uuid.UUID(out["account"]["id"]),
        )
        await seed_billing(db_session)
        await ledger.ensure_billing_account(db_session, mac.account_id)
        await db_session.commit()
        if credits:
            await _grant(db_session, mac.account_id, credits)
        assert await ledger.posted_balance(db_session, mac.account_id) == credits
        upstream.watch = mac.agent_id
        return mac

    return _link


@pytest_asyncio.fixture
async def hosted_token(db_session, sample_agent):
    """A token of a hosted agent of another account, with no wallet at all."""
    raw = await tokens.issue_token(db_session, sample_agent.id)
    await db_session.commit()
    return raw


async def _call(client, token, *, path="/proxy/anthropic/v1/messages", body=_MSG_BODY, headers=None):
    return await client.post(
        path, content=body,
        headers={"x-api-key": token, "content-type": "application/json", **(headers or {})},
    )


async def _rows(db, model):
    return (await db.execute(select(model).execution_options(populate_existing=True))).scalars().all()


async def _settle(db) -> None:
    """Run the outbox worker until nothing is left."""
    while await billing_worker.run_once(db, worker_id="test"):
        await db.commit()
    await db.commit()


def _local_401(code: str) -> dict:
    return {
        "detail": "Invalid tenant token",
        "error": {
            "type": "authentication", "code": code,
            "message": gateway_proxy._LOCAL_401[code],
        },
    }


async def _until(condition, *, seconds: float = 5.0) -> None:
    for _ in range(int(seconds / 0.005)):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition was never met")


# ── Metering ──────────────────────────────────────────────────────────────────

async def test_a_call_is_metered_debited_and_attributed_to_the_mac(
    anon_client, db_session, link, upstream,
):
    mac = await link(credits=100)          # the global billing mode is off
    r = await _call(anon_client, mac.token)
    assert r.status_code == 200
    assert r.json() == _PAYLOAD
    assert "retry-after" not in r.headers

    # The provider saw the pool key and never the Mac's token.
    assert len(upstream.calls) == 1
    sent = upstream.calls[0]
    assert sent["headers"]["x-api-key"] == POOL_KEY
    assert mac.token not in json.dumps(sent)
    assert "lsv1-" not in json.dumps(sent)
    assert POOL_KEY not in r.text and POOL_KEY not in json.dumps(dict(r.headers))
    # The request held its slot while it was upstream and gave it back.
    assert upstream.in_flight == [1]
    assert local_limits.in_flight(mac.agent_id) == 0

    holds = await _rows(db_session, BillingHold)
    assert len(holds) == 1 and holds[0].status == "open"
    await _settle(db_session)

    events = await _rows(db_session, BillableEvent)
    charges = await _rows(db_session, RatedCharge)
    assert len(events) == 1 and len(charges) == 1
    assert events[0].agent_id == mac.agent_id
    assert events[0].account_id == mac.account_id
    assert events[0].quantity_json == {"input_tokens": 1000, "output_tokens": 500}
    # vendor 1000*5 + 500*25 = 17,500 + the agent margin 20,000 → 4 credits
    assert charges[0].charge_status == "settled"
    assert charges[0].vendor_cost_micro_usd == 17_500
    assert charges[0].margin_micro_usd == 20_000
    assert charges[0].credits == 4
    assert await ledger.posted_balance(db_session, mac.account_id) == 96

    usage = await _rows(db_session, UsageEvent)
    assert [(u.agent_id, u.service_slug, u.status_code, u.billable) for u in usage] == [
        (mac.agent_id, "anthropic", 200, True),
    ]


async def test_global_mode_off_still_meters_and_blocks_a_mac_and_leaves_a_hosted_agent_alone(
    anon_client, db_session, link, upstream, hosted_token, sample_agent,
):
    mac = await link(credits=0)            # the global billing mode is off

    # The hosted agent has no wallet and is on the fast path: served, and
    # nothing is written about it.
    r = await _call(anon_client, hosted_token)
    assert r.status_code == 200
    assert len(upstream.calls) == 1
    assert await _rows(db_session, BillableEvent) == []
    assert await _rows(db_session, BillingHold) == []

    # The Mac, in the same mode, is blocked at zero before any provider contact.
    r = await _call(anon_client, mac.token)
    assert r.status_code == 402
    assert r.json()["error"]["code"] == "credits_exhausted"
    assert len(upstream.calls) == 1

    # Funded, it is served and metered; the hosted agent still is not.
    await _grant(db_session, mac.account_id, 50)
    assert (await _call(anon_client, mac.token)).status_code == 200
    assert (await _call(anon_client, hosted_token)).status_code == 200
    await _settle(db_session)
    assert len(upstream.calls) == 3
    events = await _rows(db_session, BillableEvent)
    assert [e.agent_id for e in events] == [mac.agent_id]
    assert await ledger.posted_balance(db_session, mac.account_id) == 46
    # Neither limit nor last_used_at touched the hosted token.
    hosted = (await db_session.execute(
        select(GatewayTenantToken.last_used_at).where(GatewayTenantToken.agent_id == sample_agent.id)
    )).scalars().all()
    assert hosted == [None]
    assert local_limits.in_flight(sample_agent.id) == 0


async def test_credits_exhausted_at_balance_zero_with_the_frozen_body(
    anon_client, db_session, link, upstream,
):
    mac = await link(credits=4)            # exactly one call
    assert (await _call(anon_client, mac.token)).status_code == 200
    await _settle(db_session)
    assert await ledger.posted_balance(db_session, mac.account_id) == 0

    r = await _call(anon_client, mac.token)
    assert r.status_code == 402
    body = r.json()
    assert set(body) == {"error"}
    # The frozen four keys, plus the additive manage_url (where to add credits).
    assert set(body["error"]) == {"type", "code", "message", "retryable", "manage_url"}
    assert body["error"]["type"] == "billing"
    assert body["error"]["code"] == "credits_exhausted"
    assert body["error"]["manage_url"].endswith(f"/dashboard/usage?agent={mac.agent_id}&limits=1")
    assert body["error"]["message"].endswith(body["error"]["manage_url"])
    assert body["error"]["retryable"] is False
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    assert len(upstream.calls) == 1        # the second call never left
    assert local_limits.in_flight(mac.agent_id) == 0
    # No overdraft for a Mac: the balance did not move.
    assert await ledger.posted_balance(db_session, mac.account_id) == 0


async def test_luna_daily_limit_comes_from_the_policys_default_limit(
    anon_client, db_session, link, upstream,
):
    mac = await link(
        credits=1_000, default_daily_limit_credits=1, trial_default_daily_limit_credits=1,
    )
    r = await _call(anon_client, mac.token)
    assert r.status_code == 402
    err = r.json()["error"]
    assert err["code"] == "luna_daily_limit" and err["type"] == "billing"
    assert "1-credit limit today" in err["message"]
    assert upstream.calls == []
    assert local_limits.in_flight(mac.agent_id) == 0


async def test_direct_context_is_charged_at_the_agent_margin(
    anon_client, db_session, link, upstream,
):
    mac = await link(credits=100)
    r = await _call(anon_client, mac.token, headers={"x-luna-context": "direct"})
    assert r.status_code == 200
    await _settle(db_session)
    charge = (await _rows(db_session, RatedCharge))[0]
    assert charge.margin_micro_usd == 20_000
    assert charge.vendor_cost_micro_usd == 17_500
    assert charge.rule_snapshot["context"] == "agent"
    assert "x-luna-context" not in upstream.calls[0]["headers"]


async def test_honor_direct_context_restores_the_discount(
    anon_client, db_session, link, upstream,
):
    mac = await link(credits=100, honor_direct_context=True)
    r = await _call(anon_client, mac.token, headers={"x-luna-context": "direct"})
    assert r.status_code == 200
    await _settle(db_session)
    charge = (await _rows(db_session, RatedCharge))[0]
    assert charge.margin_micro_usd == 10_000
    assert charge.vendor_cost_micro_usd == 17_500
    assert charge.rule_snapshot["context"] == "direct"


async def test_enforcement_account_follows_the_account(
    anon_client, db_session, link, upstream, monkeypatch,
):
    mac = await link(credits=0, enforcement="account")
    # Global mode off, no override: the Mac is on the fast path like anyone.
    r = await _call(anon_client, mac.token)
    assert r.status_code == 200
    assert await _rows(db_session, BillableEvent) == []
    assert await _rows(db_session, BillingHold) == []
    # The limiter and the allow list do not depend on the billing mode.
    assert upstream.in_flight == [1]
    r = await _call(anon_client, mac.token, path="/proxy/echo-test/x")
    assert r.status_code == 403

    # The account's mode becomes enforce: the Mac follows, with its own floor.
    monkeypatch.setattr("cloud.gateway.enforcement.billing_mode", lambda: "enforce")
    r = await _call(anon_client, mac.token)
    assert r.status_code == 402
    assert r.json()["error"]["code"] == "credits_exhausted"
    assert len(upstream.calls) == 1


async def test_an_unknown_route_is_sku_unpriced(anon_client, db_session, link, upstream):
    mac = await link(credits=100)
    r = await _call(anon_client, mac.token, path="/proxy/anthropic/v1/complete", body="{}")
    assert r.status_code == 402
    assert r.json()["error"]["code"] == "sku_unpriced"
    assert upstream.calls == []
    assert local_limits.in_flight(mac.agent_id) == 0


async def test_a_mac_whose_hosting_payment_is_due_is_blocked_whatever_the_global_mode(
    anon_client, db_session, link, upstream,
):
    """Only a policy with ``hosting_fee: "standard"`` creates such a period;
    with it, forced enforcement blocks the Mac as it blocks a hosted agent
    of an account in enforce mode."""
    mac = await link(credits=100)
    db_session.add(AgentHostingPeriod(
        agent_id=mac.agent_id, account_id=mac.account_id,
        starts_at=NOW - timedelta(days=30), ends_at=NOW, price_credits=999,
        state="payment_due",
    ))
    await db_session.commit()
    r = await _call(anon_client, mac.token)
    assert r.status_code == 402
    assert r.json()["error"]["code"] == "hosting_payment_due"
    assert upstream.calls == []
    assert local_limits.in_flight(mac.agent_id) == 0


async def test_a_free_metadata_route_stays_free_for_a_mac_with_no_credits(
    anon_client, db_session, link, upstream,
):
    mac = await link(credits=0)
    r = await anon_client.get("/proxy/anthropic/v1/models", headers={"x-api-key": mac.token})
    assert r.status_code == 200
    assert len(upstream.calls) == 1 and upstream.calls[0]["headers"]["x-api-key"] == POOL_KEY
    assert await _rows(db_session, BillingHold) == []
    assert await _rows(db_session, RatedCharge) == []
    # Free of charge, not free of the limits.
    assert upstream.in_flight == [1]
    assert local_limits.in_flight(mac.agent_id) == 0


# ── The allow list ────────────────────────────────────────────────────────────

async def test_a_service_outside_the_allow_list_is_refused_before_upstream(
    anon_client, db_session, link, upstream, hosted_token,
):
    mac = await link(credits=100)
    r = await _call(anon_client, mac.token, path="/proxy/echo-test/anything")
    assert r.status_code == 403
    assert r.json() == {"error": {
        "type": "forbidden",
        "code": "local_service_not_allowed",
        "message": "Service 'echo-test' is not available for a Luna running on a Mac.",
    }}
    assert upstream.calls == []
    assert local_limits.in_flight(mac.agent_id) == 0
    usage = await _rows(db_session, UsageEvent)
    assert [(u.agent_id, u.service_slug, u.status_code, u.billable) for u in usage] == [
        (mac.agent_id, "echo-test", 403, False),
    ]
    assert await _rows(db_session, BillingHold) == []

    # The same service is there for a hosted agent, as it always was.
    r = await _call(anon_client, hosted_token, path="/proxy/echo-test/anything")
    assert r.status_code == 200
    assert upstream.calls[0]["headers"]["x-api-key"] == ECHO_KEY

    # A service nobody registered is unknown to a Mac as to anyone.
    r = await _call(anon_client, mac.token, path="/proxy/no-such-service/x")
    assert r.status_code == 404
    assert r.json() == {"detail": "Unknown service"}


async def test_the_allow_list_is_the_policys_and_changes_with_it(
    anon_client, db_session, link, upstream, local_agent_policy,
):
    mac = await link(credits=100)
    await local_agent_policy(allowed_services=["echo-test"])
    r = await _call(anon_client, mac.token)
    assert r.status_code == 403
    assert r.json()["error"]["message"] == (
        "Service 'anthropic' is not available for a Luna running on a Mac."
    )
    # Allowed now, and still metered: a route with no price is not served.
    r = await _call(anon_client, mac.token, path="/proxy/echo-test/anything")
    assert r.status_code == 402
    assert r.json()["error"]["code"] == "sku_unpriced"
    assert upstream.calls == []


# ── The limits ────────────────────────────────────────────────────────────────

async def test_rate_limit_429_with_retry_after(
    anon_client, db_session, link, upstream, monkeypatch,
):
    clock = Clock()
    monkeypatch.setattr(local_limits, "_monotonic", clock)
    mac = await link(credits=100, rate_limit_per_minute=6, rate_limit_burst=2)
    assert (await _call(anon_client, mac.token)).status_code == 200
    assert (await _call(anon_client, mac.token)).status_code == 200

    r = await _call(anon_client, mac.token)
    assert r.status_code == 429
    assert r.json() == {"error": {
        "type": "rate_limited",
        "code": "local_rate_limit",
        "message": "This Mac is sending requests too fast. Try again shortly.",
    }}
    assert r.headers["retry-after"] == "10"      # 6 a minute: one every ten seconds
    assert len(upstream.calls) == 2
    assert local_limits.in_flight(mac.agent_id) == 0
    # A limited request is not recorded and not billed.
    assert len(await _rows(db_session, UsageEvent)) == 2
    assert len(await _rows(db_session, BillingHold)) == 2

    clock.advance(4)
    r = await _call(anon_client, mac.token)
    assert r.status_code == 429 and r.headers["retry-after"] == "6"
    clock.advance(6)
    assert (await _call(anon_client, mac.token)).status_code == 200
    assert (await _call(anon_client, mac.token)).status_code == 429
    # A refused service spends the bucket too: everything a Mac asks is bounded.
    clock.advance(10)
    assert (await _call(anon_client, mac.token, path="/proxy/echo-test/x")).status_code == 403
    assert (await _call(anon_client, mac.token, path="/proxy/echo-test/x")).status_code == 429


async def test_concurrency_limit_429_and_the_slot_comes_back_when_the_stream_ends(
    anon_client, db_session, link, upstream,
):
    mac = await link(credits=100, max_concurrent_requests=2)
    upstream.hold = True
    first = asyncio.create_task(_call(anon_client, mac.token))
    await _until(lambda: len(upstream.gates) == 1)
    second = asyncio.create_task(_call(anon_client, mac.token))
    await _until(lambda: len(upstream.gates) == 2)
    assert local_limits.in_flight(mac.agent_id) == 2

    r = await _call(anon_client, mac.token)
    assert r.status_code == 429
    assert r.json() == {"error": {
        "type": "rate_limited",
        "code": "local_concurrency_limit",
        "message": "This Mac has too many requests in progress. Try again when one has finished.",
    }}
    assert r.headers["retry-after"] == "1"
    assert len(upstream.calls) == 2
    assert local_limits.in_flight(mac.agent_id) == 2    # the refusal holds nothing

    upstream.gates[0].set()
    assert (await first).status_code == 200
    assert local_limits.in_flight(mac.agent_id) == 1
    upstream.hold = False
    assert (await _call(anon_client, mac.token)).status_code == 200   # a place is free again
    upstream.gates[1].set()
    assert (await second).status_code == 200
    assert local_limits.in_flight(mac.agent_id) == 0


async def test_the_slot_comes_back_after_an_upstream_error(
    anon_client, db_session, link, upstream,
):
    mac = await link(credits=100, max_concurrent_requests=1)

    upstream.fail = httpx.ConnectError("no route to the provider")
    r = await _call(anon_client, mac.token)
    assert r.status_code == 502
    assert upstream.in_flight == [1]
    assert local_limits.in_flight(mac.agent_id) == 0

    upstream.fail, upstream.status = None, 500
    r = await _call(anon_client, mac.token)
    assert r.status_code == 500
    assert local_limits.in_flight(mac.agent_id) == 0

    upstream.status = 200
    r = await _call(anon_client, mac.token)      # one place only, and it is free
    assert r.status_code == 200
    assert upstream.in_flight == [1, 1, 1]
    assert local_limits.in_flight(mac.agent_id) == 0


class _Stalled(httpx.AsyncByteStream):
    """A provider stream that sends one frame and then nothing, for ever."""

    def __init__(self) -> None:
        self.closed = False

    async def __aiter__(self):
        yield b'event: ping\ndata: {"type": "ping"}\n\n'
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


def _scope(token: str, spec_version: str) -> dict:
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/proxy/anthropic/v1/messages", "raw_path": b"/proxy/anthropic/v1/messages",
        "query_string": b"", "root_path": "",
        "headers": [
            (b"host", b"test"), (b"x-api-key", token.encode()),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(_MSG_BODY)).encode()),
        ],
        "client": ("127.0.0.1", 50000), "server": ("test", 80),
    }


async def test_the_slot_comes_back_when_the_client_disconnects_mid_stream(
    anon_client, db_session, link, upstream, _patch_db, monkeypatch,
):
    """The server this runs on (ASGI 2.3) learns of a closed connection from
    ``receive``: the response is cancelled where it stands, and so is its
    clean-up at the first thing it waits for. The slot is given back before
    that."""
    from cloud.main import create_app

    mac = await link(credits=100, max_concurrent_requests=1)
    upstream.stream = _Stalled()
    # The first thing the clean-up waits for is the usage row. Cancelled in
    # the middle of that write, the test engine would lose its one in-memory
    # connection, so the write is replaced by something as interruptible.
    interrupted: list[int] = []

    async def _usage(**kwargs):
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            interrupted.append(kwargs["status_code"])
            raise
    first_frame, gone = asyncio.Event(), asyncio.Event()
    sent: list[dict] = []
    asked = 0

    async def receive():
        nonlocal asked
        asked += 1
        if asked == 1:
            return {"type": "http.request", "body": _MSG_BODY.encode(), "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            first_frame.set()

    task = asyncio.create_task(create_app()(_scope(mac.token, "2.3"), receive, send))
    await asyncio.wait_for(first_frame.wait(), 5)
    assert sent[0]["type"] == "http.response.start" and sent[0]["status"] == 200
    assert local_limits.in_flight(mac.agent_id) == 1
    # While it is open the device's one place is taken.
    r = await _call(anon_client, mac.token)
    assert r.status_code == 429 and r.json()["error"]["code"] == "local_concurrency_limit"

    with monkeypatch.context() as patched:
        patched.setattr(gateway_proxy, "record_usage", _usage)
        gone.set()
        await asyncio.wait_for(task, 5)
    assert local_limits.in_flight(mac.agent_id) == 0
    assert upstream.stream.closed
    assert interrupted == [200]                # the clean-up got no further than this

    upstream.stream = None
    assert (await _call(anon_client, mac.token)).status_code == 200


async def test_the_slot_comes_back_when_writing_to_the_client_fails(
    anon_client, db_session, link, upstream, _patch_db, monkeypatch,
):
    """A server speaking ASGI 2.4 reports a closed connection by failing the
    write. The body generator is then left where it stood, and its own
    clean-up runs only when it is collected: the response gives the slot back."""
    from cloud.main import create_app

    mac = await link(credits=100, max_concurrent_requests=1)
    upstream.stream = _Stalled()
    made: list[StreamingResponse] = []
    real = gateway_proxy._stream_response

    def _keep(*args, **kwargs):
        made.append(real(*args, **kwargs))
        return made[-1]
    monkeypatch.setattr(gateway_proxy, "_stream_response", _keep)

    async def receive():
        return {"type": "http.request", "body": _MSG_BODY.encode(), "more_body": False}

    async def send(message):
        if message["type"] == "http.response.body":
            raise OSError("the client went away")

    with pytest.raises(ClientDisconnect):
        await asyncio.wait_for(create_app()(_scope(mac.token, "2.4"), receive, send), 5)
    assert local_limits.in_flight(mac.agent_id) == 0
    assert not upstream.stream.closed          # the generator has not been cleaned up yet
    # Clean it up here rather than whenever the collector gets to it.
    await made[0].body_iterator.aclose()
    assert upstream.stream.closed
    assert local_limits.in_flight(mac.agent_id) == 0

    upstream.stream = None
    assert (await _call(anon_client, mac.token)).status_code == 200


async def test_a_response_that_never_starts_still_gives_its_slot_back():
    """The body generator's ``finally`` cannot run when the generator was
    never started; the response object releases in that case."""
    def _response(on_close):
        upstream_response = httpx.Response(
            200, content=b"{}", headers={"content-type": "application/json"},
            request=httpx.Request("POST", "http://upstream.test/v1/messages"),
        )
        return gateway_proxy._stream_response(
            upstream_response, service_slug="anthropic", agent_id=None,
            billable=False, key_id=None, on_close=on_close,
        )

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        raise OSError("the client went away")

    closed: list[int] = []
    response = _response(lambda: closed.append(1))
    with pytest.raises(ClientDisconnect):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    assert closed == [1]

    # Without a slot the response is the plain class it always was.
    assert type(_response(None)) is StreamingResponse
    assert type(response) is not StreamingResponse


async def test_every_refusal_after_admission_gives_the_slot_back(
    anon_client, db_session, link, upstream,
):
    mac = await link(credits=100, max_concurrent_requests=1, monthly_request_cap=2)

    async def refused(status_code, **kw):
        r = await _call(anon_client, mac.token, **kw)
        assert r.status_code == status_code, r.text
        assert local_limits.in_flight(mac.agent_id) == 0
        return r

    await refused(403, path="/proxy/echo-test/x")                       # the allow list
    await refused(402, path="/proxy/anthropic/v1/complete", body="{}")  # no price
    r = await refused(404, body=json.dumps({"model": "not-in-the-catalog", "messages": []}))
    assert r.json()["error"]["type"] == "not_found"                     # the model catalog
    await db_session.execute(update(GatewayKey).values(is_active=False))
    await db_session.commit()
    await refused(502)                                                  # no key in the pool
    await db_session.execute(update(GatewayKey).values(is_active=True))
    await db_session.commit()

    # The request cap the link copied onto the agent counts served calls.
    assert (await _call(anon_client, mac.token)).status_code == 200
    assert (await _call(anon_client, mac.token)).status_code == 200
    r = await refused(403)
    assert r.json() == {"error": {"type": "forbidden", "message": "monthly request cap reached (2)"}}
    assert len(upstream.calls) == 2


# ── Refused tokens ────────────────────────────────────────────────────────────

async def _no_error_events(db) -> bool:
    return (await db.execute(select(ErrorEvent))).scalars().all() == []


async def test_kill_switch_401(
    anon_client, db_session, link, upstream, local_agent_policy, hosted_token,
):
    mac = await link(credits=100)
    assert (await _call(anon_client, mac.token)).status_code == 200

    await local_agent_policy(enabled=False)
    for _ in range(3):
        r = await _call(anon_client, mac.token)
        assert r.status_code == 401
        assert r.json() == _local_401("local_agents_disabled")
        assert r.json()["error"]["message"] == "Luna on a Mac is not available right now."
    assert len(upstream.calls) == 1
    assert local_limits.in_flight(mac.agent_id) == 0
    assert len(await _rows(db_session, UsageEvent)) == 1     # refusals are not recorded
    assert await _no_error_events(db_session)
    # The switch is about Macs only.
    assert (await _call(anon_client, hosted_token)).status_code == 200

    await local_agent_policy(enabled=True)
    assert (await _call(anon_client, mac.token)).status_code == 200


async def test_unlinked_401(anon_client, db_session, link, upstream):
    mac = await link(credits=100)
    assert (await _call(anon_client, mac.token)).status_code == 200

    # The row says unlinked while the token is still alive (the kind cache of
    # this process still holds the agent as linked: the proxy must not ask it).
    await db_session.execute(
        update(Agent).where(Agent.id == mac.agent_id).values(status=local_agents.STATUS_UNLINKED)
    )
    await db_session.commit()
    r = await _call(anon_client, mac.token)
    assert r.status_code == 401
    assert r.json() == _local_401("agent_unlinked")

    # Linked again in the row: served at once, no cache to wait for.
    await db_session.execute(
        update(Agent).where(Agent.id == mac.agent_id).values(status=local_agents.STATUS_LINKED)
    )
    await db_session.commit()
    assert (await _call(anon_client, mac.token)).status_code == 200

    # A removed row is unlinked too.
    await db_session.execute(
        update(Agent).where(Agent.id == mac.agent_id).values(deleted_at=NOW)
    )
    await db_session.commit()
    r = await _call(anon_client, mac.token)
    assert r.status_code == 401 and r.json() == _local_401("agent_unlinked")
    assert len(upstream.calls) == 2
    assert await _no_error_events(db_session)


async def test_a_mac_that_unlinked_itself_is_told_its_token_is_revoked(
    anon_client, db_session, link, upstream,
):
    mac = await link(credits=100)
    r = await anon_client.post("/api/agent/local/unlink", headers=device_headers(mac.token))
    assert r.status_code == 200, r.text
    r = await _call(anon_client, mac.token)
    assert r.status_code == 401
    assert r.json() == _local_401("token_revoked")
    assert upstream.calls == []
    assert await _no_error_events(db_session)


async def test_expired_401(anon_client, db_session, link, upstream, monkeypatch):
    mac = await link(credits=100)
    assert (await _call(anon_client, mac.token)).status_code == 200

    later = datetime.now(timezone.utc) + timedelta(days=91)     # token_ttl_days is 90
    monkeypatch.setattr(tokens, "_now", lambda: later)
    r = await _call(anon_client, mac.token)
    assert r.status_code == 401
    assert r.json() == _local_401("token_expired")
    assert r.json()["error"]["message"] == "This credential has expired. Sign in again."
    assert len(upstream.calls) == 1
    assert local_limits.in_flight(mac.agent_id) == 0
    assert await _no_error_events(db_session)


async def test_account_not_active_403(anon_client, db_session, link, upstream):
    mac = await link(credits=100)
    forbidden = {"error": {
        "type": "forbidden", "code": "account_unavailable",
        "message": "This account is not available.",
    }}

    await db_session.execute(
        update(Account).where(Account.id == mac.account_id).values(status="suspended")
    )
    await db_session.commit()
    r = await _call(anon_client, mac.token)
    assert r.status_code == 403 and r.json() == forbidden

    await db_session.execute(delete(Account).where(Account.id == mac.account_id))
    await db_session.commit()
    r = await _call(anon_client, mac.token)
    assert r.status_code == 403 and r.json() == forbidden

    assert upstream.calls == []
    assert local_limits.in_flight(mac.agent_id) == 0
    assert await _rows(db_session, UsageEvent) == []
    assert await _no_error_events(db_session)


async def test_no_critical_event_for_a_macs_token_and_still_one_for_an_unknown_token(
    anon_client, db_session, link, upstream, monkeypatch,
):
    mac = await link(credits=100)
    # Signing in again on the same Mac kills the token it held.
    r = await mac_link(anon_client)
    assert r.status_code == 200, r.text
    fresh = r.json()["credential"]["token"]

    for _ in range(3):
        r = await _call(anon_client, mac.token)
        assert r.status_code == 401
        assert r.json() == _local_401("token_revoked")
        assert r.json()["error"]["message"] == "This Mac was disconnected. Sign in again."
    assert await _no_error_events(db_session)

    # A token nobody issued: the plain body, and the critical event.
    r = await _call(anon_client, "lsv1-" + secrets.token_urlsafe(32))
    assert r.status_code == 401
    assert r.json() == {"detail": "Invalid tenant token"}
    events = (await db_session.execute(select(ErrorEvent))).scalars().all()
    assert [(e.kind, e.severity, e.agent_id) for e in events] == [("gateway_auth", "critical", None)]
    assert events[0].context["route"] == "/proxy/anthropic"

    # If the gateway cannot tell whose the dead token is, it says so loudly
    # rather than staying quiet.
    async def _broken(db, raw):
        raise RuntimeError("the lookup failed")
    with monkeypatch.context() as patched:
        patched.setattr(tokens, "inspect_token", _broken)
        r = await _call(anon_client, mac.token)
    assert r.status_code == 401 and r.json() == {"detail": "Invalid tenant token"}
    assert len((await db_session.execute(select(ErrorEvent))).scalars().all()) == 2

    assert upstream.calls == []
    assert (await _call(anon_client, fresh)).status_code == 200


# ── last_used_at ──────────────────────────────────────────────────────────────

async def test_last_used_at_is_written_by_the_proxy_and_throttled(
    anon_client, db_session, link, upstream, monkeypatch,
):
    clock = Clock()
    monkeypatch.setattr(tokens, "_monotonic", clock)
    mac = await link(credits=100)

    async def last_used():
        return (await db_session.execute(
            select(GatewayTenantToken.last_used_at)
            .where(GatewayTenantToken.token_hash == tokens._hash(mac.token))
        )).scalar_one()

    assert await last_used() is None           # linking is not use

    first = datetime(2026, 11, 22, 10, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(tokens, "_now", lambda: first)
    assert (await _call(anon_client, mac.token)).status_code == 200
    assert (await last_used()).replace(tzinfo=timezone.utc) == first

    # Within the interval nothing is written, however many calls.
    monkeypatch.setattr(tokens, "_now", lambda: first + timedelta(minutes=2))
    clock.advance(tokens.TOUCH_INTERVAL_SECONDS - 1)
    for _ in range(3):
        assert (await _call(anon_client, mac.token)).status_code == 200
    assert (await last_used()).replace(tzinfo=timezone.utc) == first

    # After it, the next call writes; a call that is refused later on counts.
    clock.advance(2)
    second = first + timedelta(minutes=6)
    monkeypatch.setattr(tokens, "_now", lambda: second)
    assert (await _call(anon_client, mac.token, path="/proxy/echo-test/x")).status_code == 403
    assert (await last_used()).replace(tzinfo=timezone.utc) == second


async def test_a_failed_last_used_at_write_never_breaks_the_call(
    anon_client, db_session, link, upstream, monkeypatch,
):
    mac = await link(credits=100)

    async def _broken(db, token_hash):
        raise RuntimeError("the database said no")
    monkeypatch.setattr(tokens, "touch_token", _broken)
    assert (await _call(anon_client, mac.token)).status_code == 200
    assert len(upstream.calls) == 1


async def test_the_real_token_use_write_runs_in_the_background(
    anon_client, db_session, link, upstream, monkeypatch,
):
    """Without the inline replacement of this file: the write is a task of
    its own that the response does not wait for, and it still lands."""
    mac = await link(credits=100)
    started: list[asyncio.Task] = []
    real = asyncio.create_task

    async def _record(token_hash):
        task = real(gateway_proxy._touch_token_now(token_hash))
        started.append(task)
    monkeypatch.setattr(gateway_proxy, "_record_token_use", _record)

    assert (await _call(anon_client, mac.token)).status_code == 200
    assert len(started) == 1
    await started[0]
    row = (await db_session.execute(
        select(GatewayTenantToken.last_used_at)
        .where(GatewayTenantToken.token_hash == tokens._hash(mac.token))
    )).scalar_one()
    assert row is not None


# ── Discovery and connect ─────────────────────────────────────────────────────

async def _discover(client, token):
    return await client.get("/api/agent/gateway/services", headers=device_headers(token))


async def _connect(client, token, slug):
    return await client.post(
        "/api/agent/gateway/connect", json={"slug": slug}, headers=device_headers(token),
    )


async def _advertise_everything(db) -> None:
    """Both services provisioned by default, and a plugin binding for one."""
    await db.execute(update(GatewayService).values(provision_by_default=True))
    db.add(PluginCatalogEntry(
        plugin_name="plugin-echo", display_name="Echo", tier="default",
        service_slug="echo-test", key_mode="proxy", enabled=True, category="Echo",
    ))
    await db.commit()


async def test_discovery_offers_a_mac_only_what_the_proxy_will_serve(
    anon_client, db_session, link, upstream, hosted_token, local_agent_policy,
):
    mac = await link(credits=100)
    await _advertise_everything(db_session)

    # A hosted agent sees what it always saw.
    r = await _discover(anon_client, hosted_token)
    assert r.status_code == 200
    assert {s["slug"] for s in r.json()} == {"anthropic", "echo-test"}

    r = await _discover(anon_client, mac.token)
    assert r.status_code == 200
    assert [s["slug"] for s in r.json()] == ["anthropic"]
    only = r.json()[0]
    assert only["status"] == "active" and only["provisioned"] and only["has_key"]
    assert only["proxy_url"].endswith("/proxy/anthropic")
    for secret in (POOL_KEY, ECHO_KEY, mac.token):
        assert secret not in r.text

    # A service the Mac connected while it was allowed is not offered once
    # the list no longer has it.
    await db_session.execute(
        update(Agent).where(Agent.id == mac.agent_id).values(config_overrides={
            "local": {}, "connected_services": ["echo-test", "anthropic"],
        })
    )
    await db_session.commit()
    r = await _discover(anon_client, mac.token)
    assert [s["slug"] for s in r.json()] == ["anthropic"]

    # The list is the policy's.
    await local_agent_policy(allowed_services=["echo-test"])
    r = await _discover(anon_client, mac.token)
    assert [s["slug"] for s in r.json()] == ["echo-test"]
    await local_agent_policy(allowed_services=[])
    r = await _discover(anon_client, mac.token)
    assert r.status_code == 200 and r.json() == []


async def test_connect_refuses_a_mac_a_service_outside_the_allow_list(
    anon_client, db_session, link, upstream, hosted_token,
):
    mac = await link(credits=100)

    async def connected() -> list:
        overrides = (await db_session.execute(
            select(Agent.config_overrides).where(Agent.id == mac.agent_id)
        )).scalar_one()
        return (overrides or {}).get("connected_services") or []

    r = await _connect(anon_client, mac.token, "echo-test")
    assert r.status_code == 403
    assert r.json() == {"detail": {
        "code": "local_service_not_allowed",
        "message": "Service 'echo-test' is not available for a Luna running on a Mac.",
    }}
    # The same answer for a service that does not exist: nothing to learn.
    r = await _connect(anon_client, mac.token, "no-such-service")
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "local_service_not_allowed"
    assert await connected() == []

    r = await _connect(anon_client, mac.token, "anthropic")
    assert r.status_code == 200
    assert r.json()["connected"] is True and r.json()["slug"] == "anthropic"
    assert await connected() == ["anthropic"]
    r = await _discover(anon_client, mac.token)
    assert [(s["slug"], s["status"]) for s in r.json()] == [("anthropic", "active")]

    # A hosted agent connects what it always could.
    r = await _connect(anon_client, hosted_token, "echo-test")
    assert r.status_code == 200 and r.json()["connected"] is True
    r = await _connect(anon_client, hosted_token, "no-such-service")
    assert r.status_code == 404


async def test_discovery_and_connect_refuse_a_mac_what_the_proxy_refuses(
    anon_client, db_session, link, upstream, hosted_token, local_agent_policy,
):
    mac = await link(credits=100)

    async def both(status_code, code):
        for r in (await _discover(anon_client, mac.token),
                  await _connect(anon_client, mac.token, "anthropic")):
            assert r.status_code == status_code, r.text
            assert r.json()["detail"]["code"] == code

    await local_agent_policy(enabled=False)
    await both(401, "local_agents_disabled")
    assert (await _discover(anon_client, hosted_token)).status_code == 200
    await local_agent_policy(enabled=True)

    await db_session.execute(
        update(Account).where(Account.id == mac.account_id).values(status="suspended")
    )
    await db_session.commit()
    await both(403, "account_unavailable")
    await db_session.execute(
        update(Account).where(Account.id == mac.account_id).values(status="active")
    )
    await db_session.execute(
        update(Agent).where(Agent.id == mac.agent_id).values(status=local_agents.STATUS_UNLINKED)
    )
    await db_session.commit()
    await both(401, "agent_unlinked")
    connected = (await db_session.execute(
        select(Agent.config_overrides).where(Agent.id == mac.agent_id)
    )).scalar_one()
    assert "connected_services" not in connected


async def test_discovery_and_connect_count_in_the_device_routes_bucket(
    anon_client, db_session, link, upstream, hosted_token, monkeypatch,
):
    clock = Clock()
    monkeypatch.setattr(local_limits, "_monotonic", clock)
    mac = await link(credits=100)
    for _ in range(local_limits.DEVICE_ROUTES_BURST // 2):
        assert (await _discover(anon_client, mac.token)).status_code == 200
        assert (await _connect(anon_client, mac.token, "anthropic")).status_code == 200

    r = await _discover(anon_client, mac.token)
    assert r.status_code == 429
    assert r.headers["retry-after"] == "1"
    assert r.json() == {"detail": {
        "code": "rate_limited",
        "message": "This Mac is asking too often. Try again shortly.",
        "retry_after": 1,
    }}
    assert (await _connect(anon_client, mac.token, "anthropic")).status_code == 429
    # It is the bucket of the device's own routes …
    r = await anon_client.get("/api/agent/local/status", headers=device_headers(mac.token))
    assert r.status_code == 429
    # … and not the proxy's.
    assert (await _call(anon_client, mac.token)).status_code == 200

    clock.advance(1)
    assert (await _discover(anon_client, mac.token)).status_code == 200
    assert (await _discover(anon_client, mac.token)).status_code == 429

    # A hosted agent has no bucket.
    for _ in range(local_limits.DEVICE_ROUTES_BURST + 5):
        assert (await _discover(anon_client, hosted_token)).status_code == 200


# ── The hosted env builder never runs for a Mac ───────────────────────────────

async def test_the_gateway_env_delta_is_skipped_for_a_mac(
    anon_client, db_session, link, upstream, monkeypatch,
):
    from cloud.api import gateway_env_delta

    mac = await link(credits=100)
    reached: list[str] = []

    async def _never(*args, **kwargs):
        reached.append("hosted builder")
        raise AssertionError("the hosted path ran for a local agent")
    monkeypatch.setattr(gateway_env_delta, "build_gateway_env", _never)
    monkeypatch.setattr(gateway_env_delta, "_agent_image_config", _never)

    async def token_rows():
        return (await db_session.execute(
            select(GatewayTenantToken.token_hash, GatewayTenantToken.revoked_at)
            .where(GatewayTenantToken.agent_id == mac.agent_id)
        )).all()

    before = await token_rows()
    result = await gateway_env_delta.apply_gateway_env_delta(
        mac.agent_id, marketplace_url="http://mp.test",
        plugin_name="plugin-x", admin_email="admin@example.com",
    )
    assert result == {
        "plugin_installed": False, "env_pushed": False,
        "note": "skipped_local", "status": "skipped_local",
    }
    assert reached == []
    assert await token_rows() == before          # no token issued, none revoked
    assert (await _call(anon_client, mac.token)).status_code == 200
