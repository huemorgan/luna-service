"""Test fixtures — in-process FastAPI app with async SQLite."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from itsdangerous import URLSafeTimedSerializer
from sqlalchemy import String, Text as SAText
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.types import JSON

import cloud.billing.models  # noqa: F401 — billing tables join Base.metadata (039)
from cloud.config import Settings
from cloud.db.models import Base, User, Account, Membership, Agent, LunaImage

# Register SQLite-compatible compilation for Postgres types
from sqlalchemy.ext.compiler import compiles


@compiles(UUID, "sqlite")
def _compile_uuid_sqlite(type_, compiler, **kw):
    return "VARCHAR(36)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


# ── Test settings ────────────────────────────────────────────────────────────

TEST_SETTINGS = Settings(
    env="test",
    database_url="sqlite+aiosqlite:///:memory:",
    session_secret="test-secret",
    identity_provider="stub",
    admin_webhook_secret="test-webhook-secret",
    github_pat="",
)


@pytest.fixture(autouse=True)
def _patch_settings(monkeypatch):
    # Modules that did `from cloud.config import get_settings` bound the original
    # (lru-cached) function at import, so patching `cloud.config.get_settings`
    # alone never reaches them (auth/session, admin webhook secret, …). Drive the
    # real get_settings via env + a cleared cache so every importer agrees on the
    # test secrets, and keep the attribute patch for any dynamic lookups.
    from cloud.config import get_settings as _real_get_settings
    monkeypatch.setenv("CLOUD_ENV", "test")
    monkeypatch.setenv("CLOUD_DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setenv("CLOUD_SESSION_SECRET", "test-secret")
    monkeypatch.setenv("CLOUD_IDENTITY_PROVIDER", "stub")
    monkeypatch.setenv("CLOUD_ADMIN_WEBHOOK_SECRET", "test-webhook-secret")
    monkeypatch.setenv("CLOUD_GITHUB_PAT", "")
    _real_get_settings.cache_clear()
    with patch("cloud.config.get_settings", return_value=TEST_SETTINGS):
        yield
    _real_get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_override_cache():
    """039/010: the enforcement-override map is TTL-cached in-process; reset it
    around every test so one test's overrides never leak into another."""
    from cloud.billing.modes import invalidate_override_cache
    invalidate_override_cache()
    yield
    invalidate_override_cache()


@pytest.fixture(autouse=True)
def _reset_service_cache():
    """Gateway service rows are TTL-cached in-process; reset around every test
    so one test's service config (upstream_url etc.) never leaks into another."""
    from cloud.gateway.registry import invalidate_service_cache
    invalidate_service_cache()
    yield
    invalidate_service_cache()


@pytest.fixture(autouse=True)
def _reset_catalog_cache():
    """Plan 018: the model catalog has a process-local TTL cache; reset it around
    every test so a seeded catalog from one test never leaks into another."""
    from cloud.provisioning.model_catalog import invalidate_catalog_cache
    invalidate_catalog_cache()
    yield
    invalidate_catalog_cache()


@pytest.fixture(autouse=True)
def _reset_local_agent_caches():
    """Local agents: the policy and the per-agent kind are TTL-cached
    in-process; reset both around every test so one test's policy or agent
    never leaks into another."""
    from cloud.gateway.local_agents import invalidate_agent_kind_cache, invalidate_policy_cache
    invalidate_policy_cache()
    invalidate_agent_kind_cache()
    yield
    invalidate_policy_cache()
    invalidate_agent_kind_cache()


@pytest.fixture(autouse=True)
def _reset_phone_tunnel(monkeypatch):
    """Phone tunnel (plan 085): not configured unless a test says so, and its
    status cache never leaks from one test into another."""
    from cloud.gateway import phone_tunnel
    for name in ("CLOUD_TUNNEL_URL", "CLOUD_TUNNEL_PUBLIC_URL", "CLOUD_TUNNEL_SERVICE_SECRET",
                 "CLOUD_TUNNEL_CALLBACK_SECRET"):
        monkeypatch.delenv(name, raising=False)
    phone_tunnel.reset_caches()
    yield
    phone_tunnel.reset_caches()


@pytest.fixture(autouse=True)
def _reset_local_limits():
    """Local agents: the per-device request limiter and the throttle of the
    last-used write live in process memory; empty both around every test so
    one test's requests never count against another's device."""
    from cloud.gateway import local_limits
    from cloud.gateway import tokens as gateway_tokens
    local_limits.reset()
    gateway_tokens.reset_touch_throttle()
    yield
    local_limits.reset()
    gateway_tokens.reset_touch_throttle()


# ── Database ─────────────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def db_engine():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db_session(db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        yield session


@pytest_asyncio.fixture
async def _patch_db(db_engine):
    """Patch the session module to use the test engine."""
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _test_session():
        async with factory() as session:
            yield session

    with (
        patch("cloud.db.session._get_engine", return_value=db_engine),
        patch("cloud.db.session.get_session_factory", return_value=factory),
        patch("cloud.db.session.get_session", _test_session),
        patch("cloud.auth.deps.get_db_session", _test_session),
        patch("cloud.api.admin_routes.get_db_session", _test_session),
        patch("cloud.api.billing_admin_routes.get_db_session", _test_session),
        patch("cloud.api.billing_routes.get_db_session", _test_session),
        patch("cloud.api.stripe_webhook_routes.get_db_session", _test_session),
        patch("cloud.api.auth_routes.get_db_session", _test_session),
        patch("cloud.api.agent_routes.get_db_session", _test_session),
        patch("cloud.api.proxy.get_db_session", _test_session),
        patch("cloud.api.relay_routes.get_db_session", _test_session),
        patch("cloud.api.webhook_routes.get_db_session", _test_session),
        patch("cloud.api.webhook_admin_routes.get_db_session", _test_session),
        patch("cloud.api.whatsapp_routes.get_db_session", _test_session),
        patch("cloud.relay.forwarder.get_db_session", _test_session),
        patch("cloud.api.gateway_env_delta.get_db_session", _test_session),
    ):
        yield


# ── Seed data ────────────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def admin_user(db_session: AsyncSession):
    user = User(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        google_sub="admin-sub",
        email="vaselin@gmail.com",
        name="Admin",
        is_admin=True,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest_asyncio.fixture
async def regular_user(db_session: AsyncSession):
    user = User(
        id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        google_sub="regular-sub",
        email="regular@example.com",
        name="Regular",
        is_admin=False,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest_asyncio.fixture
async def account(db_session: AsyncSession, admin_user: User):
    acc = Account(
        id=uuid.UUID("00000000-0000-0000-0000-000000000010"),
        slug="test-account",
        name="Test Account",
        created_by=admin_user.id,
    )
    db_session.add(acc)
    await db_session.flush()
    db_session.add(Membership(account_id=acc.id, user_id=admin_user.id, role="owner"))
    await db_session.commit()
    await db_session.refresh(acc)
    return acc


@pytest_asyncio.fixture
async def sample_agent(db_session: AsyncSession, admin_user: User, account: Account):
    agent = Agent(
        id=uuid.UUID("00000000-0000-0000-0000-000000000020"),
        account_id=account.id,
        creator_id=admin_user.id,
        name="Test Agent",
        slug="test-account-test-agent",
        status="running",
        runtime_kind="fly-machine",
        runtime_ref="machine-123",
        internal_url="https://luna-agents.fly.dev",
        image_version="0.01.001",
    )
    db_session.add(agent)
    await db_session.commit()
    await db_session.refresh(agent)
    return agent


@pytest_asyncio.fixture
async def sample_image(db_session: AsyncSession, admin_user: User):
    img = LunaImage(
        id=uuid.UUID("00000000-0000-0000-0000-000000000030"),
        version="0.01.001",
        registry_tag="registry.fly.io/luna-tenants-prod:0.01.001",
        is_main=True,
        build_status="built",
        built_at=datetime.now(timezone.utc),
        created_by=admin_user.id,
    )
    db_session.add(img)
    await db_session.commit()
    await db_session.refresh(img)
    return img


# ── HTTP client ──────────────────────────────────────────────────────────────

def _make_session_cookie(user_id: str, account_id: str = "00000000-0000-0000-0000-000000000010") -> str:
    serializer = URLSafeTimedSerializer(TEST_SETTINGS.session_secret)
    payload = json.dumps({"user_id": user_id, "account_id": account_id})
    return serializer.dumps(payload)


@pytest_asyncio.fixture
async def admin_client(_patch_db, admin_user: User):
    from cloud.main import create_app
    app = create_app()
    cookie = _make_session_cookie(str(admin_user.id))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", cookies={"luna_session": cookie}) as client:
        yield client


@pytest_asyncio.fixture
async def regular_client(_patch_db, regular_user: User):
    from cloud.main import create_app
    app = create_app()
    cookie = _make_session_cookie(str(regular_user.id))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", cookies={"luna_session": cookie}) as client:
        yield client


@pytest_asyncio.fixture
async def anon_client(_patch_db):
    from cloud.main import create_app
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


# ── Local agents: Mac sign-in helpers ────────────────────────────────────────
# Shared by test_local_agent_sign_in.py and test_local_agent_link.py.

MAC_VERIFIER = "m" * 64
MAC_STATE = "s" * 22
MAC_PORT = 49152


def mac_challenge(verifier: str = MAC_VERIFIER) -> str:
    """PKCE S256 challenge of a verifier, as the Mac app computes it."""
    import base64
    import hashlib

    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def mac_login_params(**over) -> dict:
    """Query of ``/auth/login`` as the Mac app sends it."""
    return {
        "client": "mac", "challenge": mac_challenge(), "port": str(MAC_PORT),
        "state": MAC_STATE, **over,
    }


async def mac_sign_in(http, **over) -> dict:
    """Run a whole Mac sign-in against the app under test and return the
    query the browser would deliver to the app's loopback listener
    (``{"code", "state"}`` or ``{"error", "state"}``), plus ``"location"``."""
    from urllib.parse import parse_qs, urlsplit

    r = await http.get("/auth/login", params=mac_login_params(**over))
    assert r.status_code == 302, r.text
    hop = urlsplit(r.headers["location"])
    if hop.netloc != "127.0.0.1:%s" % over.get("port", MAC_PORT):
        # The identity provider sent the browser back to our callback.
        r = await http.get(hop.path, params=parse_qs(hop.query))
        assert r.status_code == 302, r.text
    out = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
    out["location"] = r.headers["location"]
    return out


class MacIdentity:
    """A stand-in identity provider with made-up people. ``person`` is who
    signs in next; ``fail`` makes the code exchange fail; ``idp_error`` makes
    the provider send the browser back without a code."""

    def __init__(self):
        from cloud.auth.identity import UserInfo

        self._user_info = UserInfo
        self.person = UserInfo(sub="mac-sub-1", email="mac.user@example.com", name="Mac User")
        self.fail = False
        self.idp_error: str | None = None
        self.exchanges = 0

    def sign_in_as(self, sub: str, email: str, name: str | None = None) -> None:
        self.person = self._user_info(sub=sub, email=email, name=name)

    async def get_authorization_url(self, redirect_uri: str, state: str) -> str:
        if self.idp_error:
            return f"{redirect_uri}?error={self.idp_error}&state={state}"
        return f"{redirect_uri}?code=fake-idp-code&state={state}"

    async def exchange_code(self, code: str, redirect_uri: str):
        self.exchanges += 1
        if self.fail:
            raise RuntimeError("the identity provider said no")
        return self.person


@pytest.fixture
def mac_identity(monkeypatch):
    """Replace the identity provider with ``MacIdentity`` for this test."""
    from cloud.api import auth_routes

    idp = MacIdentity()
    monkeypatch.setattr(auth_routes, "_get_identity_provider", lambda settings: idp)
    return idp


@pytest_asyncio.fixture
async def local_agent_policy(db_session: AsyncSession):
    """``await local_agent_policy(enabled=True, ...)`` stores a policy for
    local agents (a partial object over the code defaults) and drops the
    cache, as the admin endpoint does."""
    from sqlalchemy import select

    from cloud.db.models import AppSetting
    from cloud.gateway import local_agents

    async def _set(**values) -> None:
        row = (await db_session.execute(
            select(AppSetting).where(AppSetting.key == local_agents.SETTINGS_KEY)
        )).scalar_one_or_none()
        if row is None:
            db_session.add(AppSetting(key=local_agents.SETTINGS_KEY, value=values))
        else:
            row.value = {**(row.value or {}), **values}
        await db_session.commit()
        local_agents.invalidate_policy_cache()

    return _set


# ── Local agents: a linked Mac, a signed-in member, recorded usage ───────────
# Shared by test_local_agent_devices.py, test_local_agent_dashboard.py and
# test_billing_usage.py.

MAC_DEVICE_ID = "5f0c2d0e-7b1a-4c7e-9a53-2f6f1c1b9a10"


def mac_link_body(code: str, **over) -> dict:
    """Body of ``POST /api/local-agents/link`` as the Mac app sends it."""
    return {
        "code": code, "verifier": MAC_VERIFIER, "device_id": MAC_DEVICE_ID,
        "label": "Studio MacBook", "platform": "macos", "os_version": "15.4",
        "app_version": "0.1.0", "arch": "arm64", **over,
    }


async def mac_link(http, **over):
    """Sign in on the Mac, then link it. Returns the link response."""
    code = (await mac_sign_in(http))["code"]
    return await http.post("/api/local-agents/link", json=mac_link_body(code, **over))


def device_headers(token: str) -> dict:
    """How a Mac presents its gateway token."""
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
async def session_client(_patch_db):
    """``await session_client(user_id, account_id)``: an HTTP client signed in
    as that member of that account (the dashboard's point of view)."""
    from cloud.main import create_app

    clients: list[AsyncClient] = []

    async def _make(user_id, account_id) -> AsyncClient:
        cookie = _make_session_cookie(str(user_id), str(account_id))
        client = AsyncClient(
            transport=ASGITransport(app=create_app()), base_url="http://test",
            cookies={"luna_session": cookie},
        )
        clients.append(client)
        return client

    yield _make
    for client in clients:
        await client.aclose()


def billed_call(account_id, agent_id, op: str, credits: int, at: datetime, *, attempts: int = 1) -> list:
    """Rows of one logical call as the gateway records it: an event per
    attempt (``"{operation}:{attempt}"``) and one rated charge keyed by the
    operation. ``call_id`` is deliberately a different id, as in production.
    The billing account must exist."""
    from cloud.billing.models import BillableEvent, RatedCharge

    rows: list = [
        BillableEvent(
            source_idempotency_key=f"{op}:{n}", call_id=f"tenant-{op}", account_id=account_id,
            agent_id=agent_id, service="llm", sku="llm.test", context="agent",
            attempt_number=n, event_at=at,
        )
        for n in range(1, attempts + 1)
    ]
    rows.append(RatedCharge(logical_call_id=op, account_id=account_id, credits=credits, created_at=at))
    return rows
