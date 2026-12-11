"""Plan 086 — OpenRouter as a gateway provider for open models."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from cloud.billing.provider_rates_v1 import PROVIDER_RATES_V1
from cloud.billing.rating import _rate_for, model_tier
from cloud.billing.seed import commercial_v1_config
from cloud.db.models import Agent, GatewayKey, GatewayModel, GatewayService, UsageEvent
from cloud.gateway import adapters, local_agents as la, route_catalog
from cloud.gateway.crypto import encrypt_key
from cloud.gateway.model_registry import SEED_MODELS, seed_models
from cloud.gateway.registry import SEED_SERVICES, default_names, seed_services
from cloud.gateway.tokens import issue_token
from cloud.provisioning.model_catalog import (
    catalog_entry,
    hosted_catalog,
    invalidate_catalog_cache,
    system_catalog,
)

pytestmark = pytest.mark.asyncio

OPEN_MODELS = (
    "thinkingmachines/inkling-2-mini",
    "thinkingmachines/inkling-2-small",
    "qwen/qwen4-35b-a3b",
)


# ── Seeds ─────────────────────────────────────────────────────────────────────


async def test_openrouter_service_seed():
    svc = next(s for s in SEED_SERVICES if s["slug"] == "openrouter")
    assert svc["upstream_url"] == "https://openrouter.ai/api/v1"
    assert svc["auth_style"] == "header:Authorization:Bearer"
    assert svc["enabled"] is True
    assert svc["provision_by_default"] is False
    # Luna core reads exactly these (luna/config/schema.py openrouter_*).
    names = default_names("openrouter")
    assert names["luna_env_key_var"] == "LUNA_OPENROUTER_API_KEY"
    assert names["luna_env_base_url_var"] == "LUNA_OPENROUTER_BASE_URL"


async def test_openrouter_models_seeded_open_only(db_session):
    await seed_models(db_session)
    await db_session.commit()
    catalog = await system_catalog(db_session)
    open_rows = [e for e in catalog if e["provider"] == "openrouter"]
    assert sorted(e["model"] for e in open_rows) == sorted(OPEN_MODELS)
    for e in open_rows:
        assert "anthropic/" not in e["model"] and "claude" not in e["model"]
        assert e["kinds"] == ["reasoning", "summarization"]
        assert not e.get("recommended_default")


async def test_every_seeded_openrouter_model_is_priced_and_covered():
    cfg = commercial_v1_config()
    rated = {(p, sku, dim) for p, sku, dim, *_ in PROVIDER_RATES_V1}
    for spec in SEED_MODELS:
        if spec["provider"] != "openrouter":
            continue
        assert model_tier(cfg, spec["model"]) == "mid"
        for dim in ("input_tokens", "output_tokens", "cached_input_tokens"):
            assert ("openrouter", spec["model"], dim) in rated


# ── Routing + usage ───────────────────────────────────────────────────────────


async def test_route_classification():
    chat = route_catalog.classify("openrouter", "POST", "chat/completions")
    assert chat.kind == "billed" and chat.adapter == "openrouter.chat" and chat.sku == "llm_call"
    assert route_catalog.classify("openrouter", "GET", "models").kind == "free"
    assert route_catalog.classify("openrouter", "GET", "models/x").kind == "free"
    # Anything else stays deny-by-default.
    assert route_catalog.classify("openrouter", "POST", "completions") is None
    assert route_catalog.classify("openrouter", "POST", "embeddings") is None
    assert "openrouter" in route_catalog.covered_services()


async def test_streamed_usage_is_collected():
    c = adapters.make_collector("openrouter.chat", "text/event-stream")
    chunks = [
        b'data: {"id":"gen-1","model":"thinkingmachines/inkling-2-mini-20261120","choices":[{"delta":{"content":"hi"}}]}\n\n',
        b'data: {"id":"gen-1","model":"thinkingmachines/inkling-2-mini-20261120","choices":[],'
        b'"usage":{"prompt_tokens":1000,"completion_tokens":20,"prompt_tokens_details":{"cached_tokens":600}}}\n\n',
        b"data: [DONE]\n\n",
    ]
    for ch in chunks:
        c.feed(ch)
    facts = c.finish(200, {})
    assert facts.usage_seen
    assert facts.dimensions["output_tokens"] == 20
    assert facts.dimensions["cached_input_tokens"] == 600
    assert facts.dimensions["input_tokens"] == 400


async def test_stream_options_added_for_openrouter():
    body = {"model": "thinkingmachines/inkling-2-mini", "stream": True, "messages": []}
    out = adapters.prepare_managed_body("openrouter.chat", body, json.dumps(body).encode())
    assert json.loads(out)["stream_options"]["include_usage"] is True


# ── Rating: dated answers resolve to the undated rate / entry ────────────────


async def test_dated_openrouter_id_rates_as_undated():
    rates = {(p, s, d): (n, den) for p, s, d, _u, n, den, _src in PROVIDER_RATES_V1}
    assert _rate_for(rates, "openrouter", "thinkingmachines/inkling-2-mini-20261120", "input_tokens") == (57, 500)
    assert _rate_for(rates, "openrouter", "qwen/qwen4-35b-a3b-20261203", "output_tokens") == (9, 25)
    # A model we never priced stays unrated (never borrowed from another).
    assert _rate_for(rates, "openrouter", "anthropic/claude-sonnet-5.5", "input_tokens") is None
    assert _rate_for(rates, "openrouter", "thinkingmachines/inkling-20261120", "input_tokens") is None


async def test_catalog_entry_dated_openrouter_id():
    catalog = [{"provider": "openrouter", "model": "thinkingmachines/inkling-2-mini", "kinds": ["reasoning"]}]
    assert catalog_entry(catalog, "openrouter", "thinkingmachines/inkling-2-mini-20261120") is not None
    assert catalog_entry(catalog, "openrouter", "thinkingmachines/inkling-2-small") is None
    assert catalog_entry(catalog, "openrouter", "anthropic/claude-sonnet-5.5") is None


# ── Hosted machines never see OpenRouter models ──────────────────────────────


async def test_hosted_catalog_leaves_openrouter_out(db_session):
    await seed_models(db_session)
    await db_session.commit()
    full = await system_catalog(db_session)
    hosted = await hosted_catalog(db_session)
    assert any(e["provider"] == "openrouter" for e in full)
    assert not any(e["provider"] == "openrouter" for e in hosted)
    assert len(hosted) == len(full) - len(OPEN_MODELS)


# ── Mac bundle ────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def local_agent(db_session, admin_user, account) -> Agent:
    agent = Agent(
        id=uuid.UUID("00000000-0000-0000-0000-0000000000a2"),
        account_id=account.id, creator_id=admin_user.id,
        name="My Mac", slug="test-account-my-mac-086",
        status=la.STATUS_LINKED, runtime_kind=la.LOCAL_RUNTIME_KIND,
        config_overrides={"local": {"device_id": "11111111-2222-3333-4444-555555555556", "label": "My Mac"}},
    )
    db_session.add(agent)
    await db_session.commit()
    return agent


async def test_openrouter_allowed_for_macs_by_default():
    assert "openrouter" in la.DEFAULT_ALLOWED_SERVICES
    assert "openrouter" in la.LocalAgentPolicy().allowed_services


async def test_mac_bundle_offers_openrouter_once_it_has_a_key(db_session, local_agent):
    await seed_services(db_session)
    await seed_models(db_session)
    db_session.add(GatewayKey(service_slug="anthropic", scope="global", priority=1,
                              api_key_enc=encrypt_key("a"), label="", is_active=True))
    await db_session.commit()

    invalidate_catalog_cache()
    bundle = await la.build_local_bundle(db_session, local_agent, la.LocalAgentPolicy())
    assert "openrouter" not in [p["slug"] for p in bundle["providers"]]
    assert "openrouter" not in bundle["model_catalog_json"]

    db_session.add(GatewayKey(service_slug="openrouter", scope="global", priority=1,
                              api_key_enc=encrypt_key("sk-or-test"), label="", is_active=True))
    await db_session.commit()
    invalidate_catalog_cache()
    bundle = await la.build_local_bundle(db_session, local_agent, la.LocalAgentPolicy())
    prov = next(p for p in bundle["providers"] if p["slug"] == "openrouter")
    assert prov["base_url"].endswith("/proxy/openrouter")
    assert "LUNA_OPENROUTER_API_KEY" in prov["key_env"]
    assert "LUNA_OPENROUTER_BASE_URL" in prov["base_url_env"]
    models = {e["model"] for e in json.loads(bundle["model_catalog_json"]) if e["provider"] == "openrouter"}
    assert models == set(OPEN_MODELS)
    assert "sk-or-test" not in json.dumps(bundle)


# ── Proxy gate ────────────────────────────────────────────────────────────────


@pytest.fixture
def upstream(monkeypatch):
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({"url": str(request.url), "auth": request.headers.get("authorization"),
                      "body": request.content.decode()})
        return httpx.Response(200, json={"id": "gen-1", "model": "x", "choices": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr("cloud.api.gateway_proxy._get_client", lambda: client)
    return calls


async def _openrouter_setup(db, agent):
    db.add(GatewayService(
        slug="openrouter", display_name="OpenRouter", upstream_url="https://openrouter.ai/api/v1",
        auth_style="header:Authorization:Bearer", enabled=True, **default_names("openrouter"),
    ))
    db.add(GatewayKey(service_slug="openrouter", scope="global", priority=1,
                      api_key_enc=encrypt_key("sk-or-pool"), label="", is_active=True))
    for m in OPEN_MODELS:
        db.add(GatewayModel(provider="openrouter", model=m, kinds=["reasoning"], enabled=True))
    token = await issue_token(db, agent.id)
    await db.commit()
    invalidate_catalog_cache()
    return token


async def _post(client, token, body):
    return await client.post(
        "/proxy/openrouter/chat/completions",
        headers={"Authorization": f"Bearer {token}"}, json=body,
    )


async def test_open_model_goes_to_openrouter_with_pool_key(anon_client, db_session, sample_agent, upstream):
    token = await _openrouter_setup(db_session, sample_agent)
    r = await _post(anon_client, token, {"model": "thinkingmachines/inkling-2-mini", "messages": []})
    assert r.status_code == 200
    assert upstream[0]["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert upstream[0]["auth"] == "Bearer sk-or-pool"


@pytest.mark.parametrize("model", [
    "anthropic/claude-sonnet-5.5", "anthropic/claude-opus-4.6", "openai/gpt-5.5",
    "thinkingmachines/inkling", "openrouter/auto",
])
async def test_off_catalog_models_refused_before_upstream(anon_client, db_session, sample_agent, upstream, model):
    token = await _openrouter_setup(db_session, sample_agent)
    r = await _post(anon_client, token, {"model": model, "messages": []})
    assert r.status_code == 404
    assert upstream == []


@pytest.mark.parametrize("body", [
    {"messages": []},                                                           # OpenRouter would pick
    {"model": "", "messages": []},
    {"model": "thinkingmachines/inkling-2-mini",
     "models": ["thinkingmachines/inkling-2-mini", "anthropic/claude-sonnet-5.5"], "messages": []},
])
async def test_unpinned_requests_refused(anon_client, db_session, sample_agent, upstream, body):
    token = await _openrouter_setup(db_session, sample_agent)
    r = await _post(anon_client, token, body)
    assert r.status_code == 400
    assert upstream == []
    ev = (await db_session.execute(select(UsageEvent))).scalars().all()
    assert ev and ev[-1].billable is False


async def test_byok_openrouter_passes_through_ungated(anon_client, db_session, sample_agent, upstream):
    await _openrouter_setup(db_session, sample_agent)
    r = await _post(anon_client, "sk-or-own-key", {"model": "anthropic/claude-sonnet-5.5", "messages": []})
    assert r.status_code == 200
    assert upstream[0]["auth"] == "Bearer sk-or-own-key"


# ── Enforce mode end to end: hold, stream, settle at OpenRouter rates ────────


async def test_enforce_streamed_inkling_call_settles(anon_client, db_session, sample_agent, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from cloud.billing import ledger
    from cloud.billing import worker as billing_worker
    from cloud.billing.models import BillingHold, RatedCharge
    from cloud.billing.seed import seed_billing

    monkeypatch.setattr("cloud.gateway.enforcement.billing_mode", lambda: "enforce")
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        sse = (
            'data: {"id":"gen-9","model":"thinkingmachines/inkling-2-mini-20261120",'
            '"choices":[{"delta":{"content":"pong"}}]}\n\n'
            'data: {"id":"gen-9","model":"thinkingmachines/inkling-2-mini-20261120","choices":[],'
            '"usage":{"prompt_tokens":100000,"completion_tokens":2000,'
            '"prompt_tokens_details":{"cached_tokens":50000}}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr("cloud.api.gateway_proxy._get_client", lambda: client)

    token = await _openrouter_setup(db_session, sample_agent)
    await seed_billing(db_session)
    await ledger.ensure_billing_account(db_session, sample_agent.account_id)
    now = datetime.now(timezone.utc)
    await ledger.create_grant(
        db_session, account_id=sample_agent.account_id, source_type="gift",
        source_key=f"test:{uuid.uuid4()}", credits=100, visible_category="gift",
        effective_at=now - timedelta(days=1), expires_at=None, now=now,
    )
    await db_session.commit()

    r = await _post(anon_client, token, {
        "model": "thinkingmachines/inkling-2-mini", "stream": True,
        "messages": [{"role": "user", "content": "ping"}],
    })
    assert r.status_code == 200
    assert "pong" in r.text
    assert sent[0]["stream_options"]["include_usage"] is True

    assert await billing_worker.run_once(db_session, worker_id="test") == 1
    await db_session.commit()
    hold = (await db_session.execute(select(BillingHold))).scalars().one()
    assert hold.status == "settled"
    charge = (await db_session.execute(select(RatedCharge))).scalars().one()
    assert charge.charge_status == "settled"
    # 50,000 x 0.114 + 50,000 x 0.018 + 2,000 x 0.4275 = 5,700 + 900 + 855 µ$
    assert charge.vendor_cost_micro_usd == 7_455
    assert charge.rule_snapshot.get("unrated_dimensions") in (None, [])
    assert charge.margin_micro_usd == 10_000      # agent context, mid tier
    assert charge.credits == 2
    assert await ledger.posted_balance(db_session, sample_agent.account_id) == 98
