"""Local agents: the config bundle a Luna on a user's Mac receives.

The bundle says where the gateway is, which providers are available through
it, the model catalog and the default heads. It must never carry a real
provider key. The hosted env builder does carry real keys, through three
paths; this file seeds a canary in each of them, proves with the hosted
builder that the canaries are live, and then proves the bundle has none.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

from cloud.config import Settings
from cloud.db.models import (
    Agent,
    AppSetting,
    GatewayKey,
    GatewayModel,
    GatewayService,
    PluginCatalogEntry,
)
from cloud.gateway import local_agents as la
from cloud.gateway.crypto import encrypt_key
from cloud.gateway.provision_env import LEGACY_REAL_KEY_VARS, build_gateway_env
from cloud.gateway.registry import default_names
from cloud.gateway.tokens import issue_token
from cloud.provisioning.image_defaults import IMAGE_DEFAULTS_KEY
from cloud.provisioning.model_catalog import invalidate_catalog_cache, system_catalog

pytestmark = pytest.mark.asyncio

BASE = "http://localhost:8100"  # Settings.base_url default, used by the test settings

# One canary per way a real secret reaches a hosted machine.
CANARY_CONTROL_PLANE_ENV = {
    "LUNA_TAVILY_API_KEY": "CANARY-REAL-KEY-TAVILY",
    "LUNA_ELEVENLABS_API_KEY": "CANARY-REAL-KEY-ELEVEN",
    "LUNA_GEMINI_API_KEY": "CANARY-REAL-KEY-GEMINI",
}
CANARY_EXTRA_ENV = "CANARY-OAUTH-APP-SECRET"
CANARY_ENV_MODE_KEY = "CANARY-ENV-MODE-POOL-KEY"
CANARY_POOL_KEYS = {
    "anthropic": "CANARY-POOL-KEY-ANTHROPIC",
    "openai": "CANARY-POOL-KEY-OPENAI",
}
ALL_CANARIES = [
    *CANARY_CONTROL_PLANE_ENV.values(), CANARY_EXTRA_ENV, CANARY_ENV_MODE_KEY,
    *CANARY_POOL_KEYS.values(),
]


# ── Seed helpers ──────────────────────────────────────────────────────────────


async def _svc(db, slug, **over) -> None:
    fields = {
        "slug": slug, "display_name": slug.title(), "upstream_url": "http://upstream.test",
        "auth_style": "header:x-api-key", "enabled": True, **default_names(slug), **over,
    }
    db.add(GatewayService(**fields))
    await db.flush()


async def _key(db, slug, value="fake-pool-key", *, scope="global", priority=1, **over) -> str:
    enc = encrypt_key(value)
    fields = {"service_slug": slug, "scope": scope, "priority": priority,
              "api_key_enc": enc, "label": "", "is_active": True, **over}
    db.add(GatewayKey(**fields))
    await db.flush()
    return enc


async def _model(db, provider, model, kinds, **over) -> None:
    fields = {"provider": provider, "model": model, "kinds": kinds, "enabled": True, **over}
    db.add(GatewayModel(**fields))
    await db.flush()


@pytest_asyncio.fixture
async def local_agent(db_session, admin_user, account) -> Agent:
    agent = Agent(
        id=uuid.UUID("00000000-0000-0000-0000-0000000000a1"),
        account_id=account.id, creator_id=admin_user.id,
        name="My Mac", slug="test-account-my-mac",
        status=la.STATUS_LINKED, runtime_kind=la.LOCAL_RUNTIME_KIND,
        config_overrides={
            "local": {"device_id": "11111111-2222-3333-4444-555555555555", "label": "My Mac"},
            "gateway": {"monthly_request_cap": 20000},
        },
    )
    db_session.add(agent)
    await db_session.commit()
    return agent


async def _bundle(db, agent, **policy) -> dict:
    """Build with the code defaults plus ``policy`` (the catalog cache is
    dropped first so a test can change the catalog between two builds)."""
    invalidate_catalog_cache()
    return await la.build_local_bundle(db, agent, la.LocalAgentPolicy(**policy))


def _slugs(bundle) -> list[str]:
    return [p["slug"] for p in bundle["providers"]]


# ── Shape ─────────────────────────────────────────────────────────────────────


async def test_bundle_shape(db_session, local_agent):
    await _svc(db_session, "anthropic", display_name="Anthropic")
    await _key(db_session, "anthropic")
    await _model(db_session, "anthropic", "claude-big", ["reasoning"], recommended_default=True,
                 label="Claude Big", context_window=200000, aliases=["big"])
    await _model(db_session, "anthropic", "claude-small", ["summarization"], recommended_default=True)
    await db_session.commit()

    bundle = await _bundle(db_session, local_agent)

    catalog = [
        {"provider": "anthropic", "model": "claude-big", "kinds": ["reasoning"], "label": "Claude Big",
         "context_window": 200000, "aliases": ["big"], "recommended_default": True},
        {"provider": "anthropic", "model": "claude-small", "kinds": ["summarization"],
         "recommended_default": True},
    ]
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", bundle.pop("version"))
    assert bundle == {
        "gateway_url": f"{BASE}/proxy",
        "host_name": "Luna credits",
        "providers": [{
            "slug": "anthropic",
            "display_name": "Anthropic",
            "base_url": f"{BASE}/proxy/anthropic",
            "base_url_env": ["LUNA_ANTHROPIC_BASE_URL", "ANTHROPIC_BASE_URL"],
            "key_env": ["LUNA_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"],
        }],
        "model_catalog_json": json.dumps(catalog),
        "default_heads": {
            "primary": {"provider": "anthropic", "model": "claude-big"},
            "fast": {"provider": "anthropic", "model": "claude-small"},
        },
    }


async def test_bundle_with_nothing_available(db_session, local_agent):
    bundle = await _bundle(db_session, local_agent)
    assert bundle["providers"] == []
    assert bundle["model_catalog_json"] == "[]"
    assert bundle["gateway_url"] == f"{BASE}/proxy"
    # With an empty catalog the heads are the resolver's built-in fallback,
    # exactly as for a hosted machine; the app treats "no providers" as
    # "credits are not available".
    assert set(bundle["default_heads"]) == {"primary", "fast"}


async def test_bundle_urls_come_from_the_configured_base_url(db_session, local_agent, monkeypatch):
    await _svc(db_session, "anthropic")
    await _key(db_session, "anthropic")
    await db_session.commit()
    settings = Settings(env="test", session_secret="test-secret", base_url="https://service.example/")
    monkeypatch.setattr(la.cloud_config, "get_settings", lambda: settings)

    bundle = await _bundle(db_session, local_agent)

    assert bundle["gateway_url"] == "https://service.example/proxy"
    assert bundle["providers"][0]["base_url"] == "https://service.example/proxy/anthropic"


async def test_host_name_comes_from_the_policy(db_session, local_agent):
    assert (await _bundle(db_session, local_agent, host_name="Dev credits"))["host_name"] == "Dev credits"


# ── Never a real key ──────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def leaky_world(db_session, sample_agent, local_agent, monkeypatch):
    """Everything that puts a real secret on a hosted machine, each with a canary."""
    # 1. Real keys in the control plane's own environment.
    for var, value in CANARY_CONTROL_PLANE_ENV.items():
        monkeypatch.setenv(var, value)
    assert set(CANARY_CONTROL_PLANE_ENV) == set(LEGACY_REAL_KEY_VARS)

    # 2. extra_env (OAuth app secrets), on a service local agents may use.
    extra_enc = encrypt_key(CANARY_EXTRA_ENV)
    await _svc(db_session, "anthropic", provision_by_default=True,
               extra_env={"LUNA_ANTHROPIC_OAUTH_CLIENT_SECRET": extra_enc})
    await _svc(db_session, "openai", provision_by_default=True)

    # 3. A plugin bound in "env" mode: the pool key itself is injected.
    await _svc(db_session, "typesafe", provision_by_default=False)
    db_session.add(PluginCatalogEntry(
        plugin_name="plugin-typesafe", display_name="TypeSafe", tier="default",
        service_slug="typesafe", key_mode="env", enabled=True,
    ))

    # Pool keys, also for the services a local agent may use.
    ciphertexts = [
        extra_enc,
        await _key(db_session, "anthropic", CANARY_POOL_KEYS["anthropic"]),
        await _key(db_session, "openai", CANARY_POOL_KEYS["openai"]),
        await _key(db_session, "typesafe", CANARY_ENV_MODE_KEY),
    ]

    await _model(db_session, "anthropic", "claude-big", ["reasoning"], recommended_default=True)
    await _model(db_session, "openai", "gpt-small", ["summarization"], recommended_default=True)

    # Both agents run the env-mode plugin.
    plugins = {"installed_plugins": ["plugin-typesafe"]}
    sample_agent.config_overrides = plugins
    local_agent.config_overrides = {**local_agent.config_overrides, **plugins}
    await db_session.commit()
    return {"ciphertexts": ciphertexts, "plugins": plugins}


async def test_canaries_are_live_in_the_hosted_env(db_session, sample_agent, leaky_world):
    """Control: the hosted builder does put every canary on a machine. If this
    stops holding, the test below proves nothing and must be re-armed."""
    env = await build_gateway_env(
        db_session, sample_agent.id, agent_overrides=leaky_world["plugins"],
    )
    for var, canary in CANARY_CONTROL_PLANE_ENV.items():
        assert env[var] == canary
    assert env["LUNA_ANTHROPIC_OAUTH_CLIENT_SECRET"] == CANARY_EXTRA_ENV
    assert env["LUNA_TYPESAFE_API_KEY"] == CANARY_ENV_MODE_KEY


async def test_bundle_never_contains_a_real_key(db_session, local_agent, leaky_world):
    token = await issue_token(
        db_session, local_agent.id, label="My Mac",
        expires_at=datetime.now(timezone.utc) + timedelta(days=90), link_jti="fake-jti-1",
    )
    await db_session.commit()

    # Even with the env-mode service on the allow list.
    bundle = await _bundle(
        db_session, local_agent,
        allowed_services=["anthropic", "openai", "typesafe"],
    )
    text = json.dumps(bundle)

    assert _slugs(bundle) == ["anthropic", "openai", "typesafe"]  # all three are served ...
    for canary in ALL_CANARIES:                                  # ... and none of their secrets
        assert canary not in text, canary
    for ciphertext in leaky_world["ciphertexts"]:
        assert ciphertext not in text
    assert "CANARY" not in text
    assert "OAUTH" not in text  # not even the name of an extra_env variable

    # The device token is handed over next to the bundle, never inside it.
    assert token not in text
    assert "lsv1-" not in text

    # Every string in the bundle is one of: a URL under the base, an env
    # variable name, a slug, a display name, a model id, the host name.
    assert bundle["providers"][2] == {
        "slug": "typesafe", "display_name": "Typesafe", "base_url": f"{BASE}/proxy/typesafe",
        "base_url_env": ["LUNA_TYPESAFE_BASE_URL", "TYPESAFE_BASE_URL"],
        "key_env": ["LUNA_TYPESAFE_API_KEY", "TYPESAFE_API_KEY"],
    }
    assert set(bundle) == {
        "version", "gateway_url", "host_name", "providers", "model_catalog_json", "default_heads",
    }
    for provider in bundle["providers"]:
        assert set(provider) == {"slug", "display_name", "base_url", "base_url_env", "key_env"}


async def test_bundle_with_default_policy_never_contains_a_real_key(db_session, local_agent, leaky_world):
    bundle = await _bundle(db_session, local_agent)
    text = json.dumps(bundle)
    assert _slugs(bundle) == ["anthropic", "openai"]
    for canary in ALL_CANARIES:
        assert canary not in text, canary
    for ciphertext in leaky_world["ciphertexts"]:
        assert ciphertext not in text


async def test_link_response_never_contains_a_real_key(
    anon_client, db_session, leaky_world, local_agent_policy, mac_identity,
):
    """The whole answer of POST /api/local-agents/link, as the Mac receives
    it: providers are served, and the only secret in it is the device token."""
    from cloud.tests.conftest import MAC_VERIFIER, mac_sign_in

    await local_agent_policy(enabled=True, allowed_services=["anthropic", "openai", "typesafe"])
    code = (await mac_sign_in(anon_client))["code"]
    r = await anon_client.post("/api/local-agents/link", json={
        "code": code, "verifier": MAC_VERIFIER,
        "device_id": "5f0c2d0e-7b1a-4c7e-9a53-2f6f1c1b9a10", "label": "My Mac",
    })
    assert r.status_code == 200, r.text
    out, text = r.json(), r.text

    assert _slugs(out["config"]) == ["anthropic", "openai", "typesafe"]
    assert json.loads(out["config"]["model_catalog_json"])  # the catalog is there too
    for canary in ALL_CANARIES:
        assert canary not in text, canary
    for ciphertext in leaky_world["ciphertexts"]:
        assert ciphertext not in text
    assert "CANARY" not in text
    assert "OAUTH" not in text

    # Exactly one secret: the token, once, outside the bundle.
    token = out["credential"]["token"]
    assert text.count("lsv1-") == 1 and text.count(token) == 1
    assert token not in json.dumps(out["config"])
    # No session token either: the Mac never holds one.
    assert "luna_session" not in text and "set-cookie" not in r.headers


async def test_device_responses_never_contain_a_real_key(
    anon_client, admin_client, db_session, leaky_world, local_agent_policy, mac_identity,
    session_client,
):
    """The same guarantee for everything else that describes a linked Mac:
    what its token can ask (status, config, rotate, unlink) and what the
    dashboard and the admin list show. Only rotate carries a secret: the new
    device token, once."""
    from cloud.db.models import User
    from cloud.tests.conftest import device_headers, mac_link

    await local_agent_policy(enabled=True, allowed_services=["anthropic", "openai", "typesafe"])
    linked = (await mac_link(anon_client)).json()
    token = linked["credential"]["token"]
    user = (await db_session.execute(
        select(User).where(User.email == "mac.user@example.com")
    )).scalar_one()
    owner = await session_client(user.id, linked["account"]["id"])

    def no_real_key(r):
        for canary in ALL_CANARIES:
            assert canary not in r.text, canary
        for ciphertext in leaky_world["ciphertexts"]:
            assert ciphertext not in r.text
        assert "CANARY" not in r.text and "OAUTH" not in r.text
        assert "luna_session" not in r.text and "set-cookie" not in r.headers
        assert "CANARY" not in str(r.headers)

    config = await anon_client.get("/api/agent/local/config", headers=device_headers(token))
    assert config.status_code == 200
    assert _slugs(config.json()["config"]) == ["anthropic", "openai", "typesafe"]   # really served
    assert config.json()["config"] == linked["config"]
    unchanged = await anon_client.get("/api/agent/local/config", headers={
        **device_headers(token), "If-None-Match": config.headers["etag"],
    })
    assert unchanged.status_code == 304
    status = await anon_client.get("/api/agent/local/status", headers=device_headers(token))
    mine = await owner.get("/api/local-agents")
    everyone = await admin_client.get("/api/admin/local-agents")
    for r in (config, unchanged, status, mine, everyone):
        assert r.status_code in (200, 304), r.text
        no_real_key(r)
        assert "lsv1-" not in r.text and "lsv1-" not in str(r.headers)

    rotate = await anon_client.post("/api/agent/local/rotate", headers=device_headers(token))
    assert rotate.status_code == 200, rotate.text
    no_real_key(rotate)
    new = rotate.json()["credential"]["token"]
    assert new != token
    assert rotate.text.count("lsv1-") == 1 and rotate.text.count(new) == 1

    unlink = await anon_client.post("/api/agent/local/unlink", headers=device_headers(new))
    assert unlink.status_code == 200
    no_real_key(unlink)
    assert "lsv1-" not in unlink.text
    # A refusal says why, not what.
    refused = await anon_client.get("/api/agent/local/config", headers=device_headers(new))
    assert refused.status_code == 401
    no_real_key(refused)
    assert "lsv1-" not in refused.text and "providers" not in refused.text


async def test_builder_does_not_touch_any_source_of_real_keys():
    """Structural guard: the module that builds the bundle has no code path to
    the process environment, to a decrypt function, to the encrypted columns,
    to plugin bindings or to the hosted env builder."""
    tree = ast.parse(Path(la.__file__).read_text())
    imported: set[str] = set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)

    for module in ("os", "cloud.gateway.provision_env", "cloud.gateway.crypto", "cloud.gateway.catalog"):
        assert module not in imported, module
    for name in (
        "environ", "getenv", "decrypt_key", "api_key_enc", "extra_env", "resolve_keys",
        "build_gateway_env", "provision_env", "crypto", "PluginCatalogEntry", "GatewayKey",
        "bindings_for_plugins", "LEGACY_REAL_KEY_VARS",
    ):
        assert name not in names, name


# ── Providers ─────────────────────────────────────────────────────────────────


async def test_providers_are_filtered_by_the_allow_list(db_session, local_agent):
    for slug in ("anthropic", "openai", "browser-use", "tavily"):
        await _svc(db_session, slug)
        await _key(db_session, slug)
    await db_session.commit()

    assert _slugs(await _bundle(db_session, local_agent)) == ["anthropic", "openai"]
    assert _slugs(await _bundle(db_session, local_agent, allowed_services=["openai"])) == ["openai"]
    assert _slugs(await _bundle(db_session, local_agent, allowed_services=["tavily", "anthropic"])) == [
        "anthropic", "tavily",
    ]
    assert _slugs(await _bundle(db_session, local_agent, allowed_services=[])) == []
    # A slug on the list that is not a service changes nothing.
    assert _slugs(await _bundle(db_session, local_agent, allowed_services=["nope", "openai"])) == ["openai"]


async def test_providers_need_an_active_pool_key(db_session, local_agent, sample_agent):
    for slug in ("anthropic", "openai", "xai", "moonshot", "qwen"):
        await _svc(db_session, slug)
    await _key(db_session, "anthropic")                                   # usable
    await _key(db_session, "openai", is_active=False)                     # switched off
    await _key(db_session, "xai", cooldown_until=datetime.now(timezone.utc) + timedelta(hours=1))
    await _key(db_session, "qwen", scope=f"agent:{sample_agent.id}")      # another agent's own key
    # moonshot: no key at all
    await db_session.commit()

    assert _slugs(await _bundle(db_session, local_agent)) == ["anthropic"]

    # A key scoped to this agent counts for it.
    await _key(db_session, "moonshot", scope=f"agent:{local_agent.id}")
    await db_session.commit()
    assert _slugs(await _bundle(db_session, local_agent)) == ["anthropic", "moonshot"]


async def test_disabled_service_is_left_out(db_session, local_agent):
    await _svc(db_session, "anthropic")
    await _svc(db_session, "openai", enabled=False)
    await _key(db_session, "anthropic")
    await _key(db_session, "openai")
    await db_session.commit()
    assert _slugs(await _bundle(db_session, local_agent)) == ["anthropic"]


async def test_providers_are_ordered_by_slug(db_session, local_agent):
    for slug in ("xai", "anthropic", "qwen", "openai", "moonshot"):
        await _svc(db_session, slug)
        await _key(db_session, slug)
    await db_session.commit()
    assert _slugs(await _bundle(db_session, local_agent)) == [
        "anthropic", "moonshot", "openai", "qwen", "xai",
    ]


async def test_env_names_come_from_the_service_row(db_session, local_agent):
    # Names with the LUNA_ prefix get the SDK-standard alias; others do not.
    await _svc(db_session, "anthropic")
    await _svc(db_session, "openai", luna_env_base_url_var="CUSTOM_OPENAI_BASE_URL",
               luna_env_key_var="CUSTOM_OPENAI_API_KEY")
    await _key(db_session, "anthropic")
    await _key(db_session, "openai")
    await db_session.commit()

    by_slug = {p["slug"]: p for p in (await _bundle(db_session, local_agent))["providers"]}
    assert by_slug["anthropic"]["base_url_env"] == ["LUNA_ANTHROPIC_BASE_URL", "ANTHROPIC_BASE_URL"]
    assert by_slug["anthropic"]["key_env"] == ["LUNA_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"]
    assert by_slug["openai"]["base_url_env"] == ["CUSTOM_OPENAI_BASE_URL"]
    assert by_slug["openai"]["key_env"] == ["CUSTOM_OPENAI_API_KEY"]


@pytest.mark.parametrize("over", [
    {"luna_env_key_var": "PATH"},
    {"luna_env_key_var": "DYLD_INSERT_LIBRARIES"},
    {"luna_env_base_url_var": "LUNA_GATEWAY_TOKEN"},
    {"luna_env_key_var": "LUNA_OPENAI_BASE_URL"},   # a URL name where a key name belongs
    {"luna_env_base_url_var": "luna_openai_base_url"},
    {"luna_env_key_var": "LUNA_OPENAI_API_KEY=x"},
    {"luna_env_key_var": ""},
])
async def test_service_with_unusable_env_names_is_left_out(db_session, local_agent, over):
    """The token is written into the variables a bundle names. A service whose
    names are not plain ``..._BASE_URL`` / ``..._API_KEY`` names is not offered."""
    await _svc(db_session, "anthropic")
    await _svc(db_session, "openai", **over)
    await _key(db_session, "anthropic")
    await _key(db_session, "openai")
    await db_session.commit()
    assert _slugs(await _bundle(db_session, local_agent)) == ["anthropic"]


# ── Catalog ───────────────────────────────────────────────────────────────────


async def test_catalog_holds_only_models_of_offered_providers(db_session, local_agent):
    await _svc(db_session, "anthropic")
    await _svc(db_session, "openai")
    await _svc(db_session, "xai")          # allowed, but no key: not offered
    await _key(db_session, "anthropic")
    await _key(db_session, "openai")
    await _model(db_session, "anthropic", "claude-big", ["reasoning"], recommended_default=True)
    await _model(db_session, "anthropic", "claude-off", ["reasoning"], enabled=False)
    await _model(db_session, "openai", "gpt-small", ["summarization"], input_cost=0.1, output_cost=0.4)
    await _model(db_session, "xai", "grok-big", ["reasoning"])
    await _model(db_session, "gemini", "gemini-big", ["reasoning"])   # no such service
    await db_session.commit()

    bundle = await _bundle(db_session, local_agent)
    catalog = json.loads(bundle["model_catalog_json"])
    assert [(e["provider"], e["model"]) for e in catalog] == [
        ("anthropic", "claude-big"), ("openai", "gpt-small"),
    ]
    # Same bytes a hosted machine would get for these entries.
    system = await system_catalog(db_session)
    expected = [e for e in system if e["provider"] in ("anthropic", "openai")]
    assert bundle["model_catalog_json"] == json.dumps(expected)

    only_openai = await _bundle(db_session, local_agent, allowed_services=["openai"])
    assert [e["model"] for e in json.loads(only_openai["model_catalog_json"])] == ["gpt-small"]


# ── Heads ─────────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def two_providers(db_session):
    await _svc(db_session, "anthropic")
    await _svc(db_session, "openai")
    await _key(db_session, "anthropic")
    await _key(db_session, "openai")
    await _model(db_session, "anthropic", "claude-big", ["reasoning"], recommended_default=True)
    await _model(db_session, "anthropic", "claude-small", ["summarization"], recommended_default=True)
    await _model(db_session, "openai", "gpt-big", ["reasoning"], aliases=["gpt-big-latest"])
    await _model(db_session, "openai", "gpt-small", ["summarization"])
    await db_session.commit()


async def test_heads_default_to_the_normal_resolution(db_session, local_agent, two_providers):
    bundle = await _bundle(db_session, local_agent)
    assert bundle["default_heads"] == {
        "primary": {"provider": "anthropic", "model": "claude-big"},
        "fast": {"provider": "anthropic", "model": "claude-small"},
    }


async def test_policy_heads_override_the_resolution(db_session, local_agent, two_providers):
    bundle = await _bundle(
        db_session, local_agent,
        default_primary_model="openai:gpt-big", default_fast_model="openai:gpt-small",
    )
    assert bundle["default_heads"] == {
        "primary": {"provider": "openai", "model": "gpt-big"},
        "fast": {"provider": "openai", "model": "gpt-small"},
    }
    # One head set, the other resolved as usual.
    bundle = await _bundle(db_session, local_agent, default_fast_model="openai:gpt-small")
    assert bundle["default_heads"] == {
        "primary": {"provider": "anthropic", "model": "claude-big"},
        "fast": {"provider": "openai", "model": "gpt-small"},
    }


async def test_policy_head_outside_the_offered_catalog_is_ignored(db_session, local_agent, two_providers):
    expected = {
        "primary": {"provider": "anthropic", "model": "claude-big"},
        "fast": {"provider": "anthropic", "model": "claude-small"},
    }
    # openai is not allowed here, so its models are not in the device's catalog.
    bundle = await _bundle(
        db_session, local_agent, allowed_services=["anthropic"],
        default_primary_model="openai:gpt-big", default_fast_model="openai:gpt-small",
    )
    assert bundle["default_heads"] == expected
    # Unknown model, and a model of the wrong purpose.
    bundle = await _bundle(
        db_session, local_agent,
        default_primary_model="anthropic:gone", default_fast_model="anthropic:claude-big",
    )
    assert bundle["default_heads"] == expected


async def test_heads_follow_admin_image_defaults_and_agent_overrides(db_session, local_agent, two_providers):
    db_session.add(AppSetting(key=IMAGE_DEFAULTS_KEY, value={
        "models": {"primary": {"provider": "openai", "model": "gpt-big"}, "fast": {}},
    }))
    await db_session.commit()
    bundle = await _bundle(db_session, local_agent)
    assert bundle["default_heads"]["primary"] == {"provider": "openai", "model": "gpt-big"}
    assert bundle["default_heads"]["fast"] == {"provider": "anthropic", "model": "claude-small"}

    # The agent's own choice wins over the image defaults ...
    local_agent.config_overrides = {
        **local_agent.config_overrides,
        "models": {"fast": {"provider": "openai", "model": "gpt-small"}},
    }
    await db_session.commit()
    bundle = await _bundle(db_session, local_agent)
    assert bundle["default_heads"]["fast"] == {"provider": "openai", "model": "gpt-small"}

    # ... and the policy's heads win over both.
    bundle = await _bundle(
        db_session, local_agent,
        default_primary_model="anthropic:claude-big", default_fast_model="anthropic:claude-small",
    )
    assert bundle["default_heads"] == {
        "primary": {"provider": "anthropic", "model": "claude-big"},
        "fast": {"provider": "anthropic", "model": "claude-small"},
    }


# ── Version ───────────────────────────────────────────────────────────────────


async def test_version_is_the_hash_of_everything_else(db_session, local_agent, two_providers):
    bundle = await _bundle(db_session, local_agent)
    rest = {k: v for k, v in bundle.items() if k != "version"}
    canonical = json.dumps(rest, sort_keys=True, separators=(",", ":"))
    assert bundle["version"] == "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


async def test_version_is_stable_while_nothing_changes(db_session, local_agent, two_providers):
    first = await _bundle(db_session, local_agent)
    second = await _bundle(db_session, local_agent)
    assert first == second

    # Things that are not part of the bundle do not move it: a new token, a
    # second pool key, the last-used stamp of a key.
    await issue_token(db_session, local_agent.id, label="My Mac")
    await _key(db_session, "anthropic", "another-fake-key", priority=2)
    key = (await db_session.execute(select(GatewayKey).limit(1))).scalar_one()
    key.last_used_at = datetime.now(timezone.utc)
    await db_session.commit()
    assert (await _bundle(db_session, local_agent))["version"] == first["version"]


async def test_version_changes_with_the_content(db_session, local_agent, two_providers):
    seen = {(await _bundle(db_session, local_agent))["version"]}

    def is_new(bundle) -> bool:
        fresh = bundle["version"] not in seen
        seen.add(bundle["version"])
        return fresh

    assert is_new(await _bundle(db_session, local_agent, host_name="Dev credits"))
    assert is_new(await _bundle(db_session, local_agent, allowed_services=["anthropic"]))
    assert is_new(await _bundle(db_session, local_agent, default_primary_model="openai:gpt-big"))

    await _model(db_session, "anthropic", "claude-new", ["reasoning"])
    await db_session.commit()
    assert is_new(await _bundle(db_session, local_agent))

    await _svc(db_session, "xai")
    await _key(db_session, "xai")
    await db_session.commit()
    assert is_new(await _bundle(db_session, local_agent))

    row = (await db_session.execute(
        select(GatewayService).where(GatewayService.slug == "openai")
    )).scalar_one()
    row.enabled = False
    await db_session.commit()
    assert is_new(await _bundle(db_session, local_agent))
