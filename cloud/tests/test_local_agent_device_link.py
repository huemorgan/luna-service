"""Linking a Mac by a one-time code and a browser approval (luna-mac plan 028)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from cloud.api import device_link_routes as dl
from cloud.api import local_agent_routes
from cloud.db.models import Account, Agent, GatewayTenantToken, LocalAgentDeviceLink, Membership, User
from cloud.tests.conftest import MAC_VERIFIER, _make_session_cookie, mac_challenge

pytestmark = pytest.mark.asyncio

DEVICE = "5f0c2d0e-7b1a-4c7e-9a53-2f6f1c1b9a10"
T0 = datetime(2026, 12, 2, 20, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def move(self, seconds: float):
        self.now = self.now + timedelta(seconds=seconds)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(local_agent_routes, "_now", c)
    monkeypatch.setattr("cloud.gateway.tokens._now", c)
    dl.reset_limits()
    yield c
    dl.reset_limits()


@pytest.fixture(autouse=True)
def _never_provision(monkeypatch):
    async def boom(*args, **kwargs):
        raise AssertionError("a link tried to provision a machine")

    monkeypatch.setattr("cloud.provisioning.workflow.provision_luna_for_account", boom)
    monkeypatch.setattr("cloud.provisioning.workflow._provision_core", boom)


@pytest_asyncio.fixture
async def on(local_agent_policy):
    await local_agent_policy(enabled=True)
    return local_agent_policy


@pytest_asyncio.fixture
async def member(db_session):
    user = User(id=uuid.UUID("00000000-0000-0000-0000-0000000000a1"), google_sub="dl-sub",
                email="dl.user@example.com", name="DL User")
    account = Account(id=uuid.UUID("00000000-0000-0000-0000-0000000000a2"), slug="dl-user", name="DL Account",
                      created_by=user.id)
    db_session.add(user)
    await db_session.flush()
    db_session.add(account)
    await db_session.flush()
    db_session.add(Membership(account_id=account.id, user_id=user.id, role="owner"))
    await db_session.commit()
    return user, account


@pytest_asyncio.fixture
async def browser(_patch_db, member):
    from cloud.main import create_app

    user, account = member
    cookie = _make_session_cookie(str(user.id), str(account.id))
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test",
                           cookies={"luna_session": cookie}) as client:
        yield client


@pytest_asyncio.fixture
async def app_http(_patch_db):
    from cloud.main import create_app

    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as client:
        yield client


def _start_body(**over) -> dict:
    return {"device_id": DEVICE, "label": "Studio", "platform": "macos", "os_version": "26.4",
            "app_version": "0.1.10", "arch": "arm64", "challenge": mac_challenge(), **over}


async def _start(http, **over) -> dict:
    r = await http.post("/api/local-agents/device-link", json=_start_body(**over))
    assert r.status_code == 200, r.text
    return r.json()


async def _poll(http, link_id: str, verifier: str = MAC_VERIFIER):
    return await http.post("/api/local-agents/device-link/poll", json={"link_id": link_id, "verifier": verifier})


async def _decide(browser, code: str, decision: str = "approve", **headers):
    return await browser.post("/link/mac", data={"code": code, "decision": decision}, headers=headers)


# ── Start ─────────────────────────────────────────────────────────────────────


async def test_start_gives_a_code_a_link_id_and_the_page(app_http, on, db_session):
    out = await _start(app_http)
    assert set(out) == {"link_id", "user_code", "verification_uri", "verification_uri_complete", "expires_in", "interval"}
    assert out["expires_in"] == 600 and out["interval"] == 5
    code = out["user_code"]
    assert len(code) == 9 and code[4] == "-" and all(c in dl.CODE_ALPHABET for c in code.replace("-", ""))
    assert out["verification_uri_complete"].endswith(f"/link/mac?code={code}")
    assert out["link_id"] not in out["verification_uri_complete"]
    (row,) = (await db_session.execute(select(LocalAgentDeviceLink))).scalars().all()
    # The code is kept as a hash only.
    assert row.user_code_hash == dl.code_hash(code.replace("-", "")) and code.replace("-", "") not in str(row.__dict__)
    assert row.status == "pending" and row.device["label"] == "Studio"


async def test_start_refused_when_the_feature_is_off(app_http, local_agent_policy):
    await local_agent_policy(enabled=False)
    r = await app_http.post("/api/local-agents/device-link", json=_start_body())
    assert r.status_code == 403 and r.json()["detail"]["code"] == "local_agents_disabled"


async def test_start_is_rate_limited_per_address(app_http, on):
    for _ in range(dl.STARTS_PER_MINUTE):
        await _start(app_http)
    r = await app_http.post("/api/local-agents/device-link", json=_start_body())
    assert r.status_code == 429 and r.json()["detail"]["code"] == "rate_limited" and int(r.headers["retry-after"]) >= 1


async def test_start_needs_a_challenge(app_http, on):
    r = await app_http.post("/api/local-agents/device-link", json=_start_body(challenge="short"))
    assert r.status_code == 422


# ── The page ──────────────────────────────────────────────────────────────────


async def test_page_signed_out_goes_through_sign_in_and_comes_back(app_http, on):
    out = await _start(app_http)
    r = await app_http.get("/link/mac", params={"code": out["user_code"]})
    assert r.status_code == 200
    assert "Sign in to luna.com.ai to approve this Mac" in r.text and "Terms" in r.text
    assert r.headers["x-frame-options"] == "DENY" and r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["cache-control"] == "no-store"
    # The page's Continue: web sign-in with a next that the signed state keeps.
    r = await app_http.get("/auth/login", params={"next": f"/link/mac?code={out['user_code']}"})
    assert r.status_code == 302
    hop = urlsplit(r.headers["location"])
    r = await app_http.get(hop.path, params={k: v[0] for k, v in parse_qs(hop.query).items()})
    assert r.status_code == 302 and r.headers["location"] == f"/link/mac?code={out['user_code']}"
    assert "luna_session" in r.headers.get("set-cookie", "")


@pytest.mark.parametrize("nxt", ["https://evil.example/", "//evil.example", "/dashboard", "/link/mac?code=AAAA-AAAA",
                                 "/link/mac?code=BCDF-GHJK&x=1", "/link/macx"])
async def test_sign_in_drops_any_other_next(app_http, on, nxt):
    r = await app_http.get("/auth/login", params={"next": nxt})
    hop = urlsplit(r.headers["location"])
    r = await app_http.get(hop.path, params={k: v[0] for k, v in parse_qs(hop.query).items()})
    assert r.headers["location"] == "/dashboard"


async def test_page_signed_in_shows_the_device_and_the_buttons(browser, on):
    out = await _start(browser)
    r = await browser.get("/link/mac", params={"code": out["user_code"].lower()})
    assert r.status_code == 200
    assert out["user_code"] in r.text and "Approve" in r.text and "Deny" in r.text and "Studio" in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


async def test_page_with_an_unknown_code_says_nothing_about_others(browser, on):
    r = await browser.get("/link/mac", params={"code": "BCDF-GHJK"})
    assert r.status_code == 404 and "not valid any more" in r.text


# ── Approve, poll ─────────────────────────────────────────────────────────────


async def test_whole_link_pending_then_approved_then_used_once(browser, on, db_session, clock):
    out = await _start(browser)
    r = await _poll(browser, out["link_id"])
    assert r.status_code == 202 and r.json() == {"status": "pending", "interval": 5}

    r = await _decide(browser, out["user_code"])
    assert r.status_code == 200 and "Approved" in r.text

    clock.move(5)
    r = await _poll(browser, out["link_id"])
    assert r.status_code == 200, r.text
    answer = r.json()
    assert set(answer) == {"created", "agent", "account", "credential", "config", "credits", "billing", "urls"}
    assert answer["credential"]["token"] and answer["account"]["email"] == "dl.user@example.com"
    assert r.headers["cache-control"] == "no-store"

    agent = (await db_session.execute(select(Agent))).scalar_one()
    assert agent.runtime_kind == "local" and agent.account_id == uuid.UUID("00000000-0000-0000-0000-0000000000a2")
    token = (await db_session.execute(select(GatewayTenantToken))).scalar_one()
    assert token.link_jti == "dl:" + out["link_id"]

    clock.move(5)
    r = await _poll(browser, out["link_id"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "code_already_used"
    # The page now says it is linked; approving again changes nothing.
    r = await _decide(browser, out["user_code"])
    assert "linked" in r.text
    assert len((await db_session.execute(select(GatewayTenantToken))).scalars().all()) == 1


async def test_the_token_works_on_the_device_routes(browser, on, clock):
    out = await _start(browser)
    await _decide(browser, out["user_code"])
    token = (await _poll(browser, out["link_id"])).json()["credential"]["token"]
    r = await browser.get("/api/agent/local/status", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text


async def test_poll_needs_the_verifier(browser, on):
    out = await _start(browser)
    r = await _poll(browser, out["link_id"], verifier="x" * 64)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "verifier_mismatch"
    r = await _poll(browser, "y" * 32)
    assert r.status_code == 404 and r.json()["detail"]["code"] == "link_unknown"


async def test_poll_too_often_is_slow_down(browser, on, clock):
    out = await _start(browser)
    assert (await _poll(browser, out["link_id"])).status_code == 202
    clock.move(1)
    r = await _poll(browser, out["link_id"])
    assert r.status_code == 429 and r.json()["detail"]["code"] == "slow_down" and r.headers["retry-after"] == "5"


async def test_expired_code(browser, on, clock):
    out = await _start(browser)
    clock.move(601)
    r = await _poll(browser, out["link_id"])
    assert r.status_code == 410 and r.json()["detail"]["code"] == "link_expired"
    r = await _decide(browser, out["user_code"])
    assert "not valid any more" in r.text


async def test_denied(browser, on, db_session):
    out = await _start(browser)
    r = await _decide(browser, out["user_code"], "deny")
    assert "Denied" in r.text
    r = await _poll(browser, out["link_id"])
    assert r.status_code == 403 and r.json()["detail"]["code"] == "link_denied"
    assert (await db_session.execute(select(GatewayTenantToken))).first() is None


async def test_cancelled_by_the_app(browser, on):
    out = await _start(browser)
    r = await browser.post("/api/local-agents/device-link/cancel", json={"link_id": out["link_id"], "verifier": MAC_VERIFIER})
    assert r.status_code == 200 and r.json() == {"status": "cancelled"}
    r = await browser.get("/link/mac", params={"code": out["user_code"]})
    assert "cancelled" in r.text
    r = await _poll(browser, out["link_id"])
    assert r.status_code == 410 and r.json()["detail"]["code"] == "link_cancelled"


async def test_approve_from_another_site_is_refused(browser, on):
    out = await _start(browser)
    r = await _decide(browser, out["user_code"], origin="https://evil.example")
    assert r.status_code == 403


async def test_approve_signed_out_is_refused(app_http, on):
    out = await _start(app_http)
    r = await _decide(app_http, out["user_code"])
    assert r.status_code == 401


async def test_wrong_codes_are_limited_per_user(browser, on):
    for _ in range(dl.WRONG_CODES_PER_MINUTE):
        r = await _decide(browser, "BCDF-GHJK")
        assert r.status_code == 404
    out = await _start(browser)
    r = await _decide(browser, out["user_code"])
    assert r.status_code == 429


async def test_approve_honours_the_allow_list(browser, on):
    await on(allowed_emails=["someone.else@example.com"])
    out = await _start(browser)
    r = await _decide(browser, out["user_code"])
    assert r.status_code == 403
    assert (await _poll(browser, out["link_id"])).status_code == 202


async def test_normal_code_and_safe_next():
    assert dl.normal_code("bcdf-ghjk") == "BCDFGHJK"
    assert dl.normal_code("BCDF GHJK") == "BCDFGHJK"
    assert dl.normal_code("ABCD-EFGH") is None
    assert dl.normal_code("BCDF-GHJ") is None
    assert dl.safe_next("/link/mac?code=bcdf-ghjk") == "/link/mac?code=BCDF-GHJK"
    assert dl.safe_next("/link/mac") == "/link/mac"
    assert dl.safe_next("/link/mac?code=BCDF-GHJK#x") is None
