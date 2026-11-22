"""Luna for Mac sign-in: /auth/login?client=mac → identity provider → a
one-time hand-off code on the app's loopback listener. No cookie, no session
token; the web and iPhone flows are untouched."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from cloud.api import auth_routes
from cloud.db.models import Account, User
from cloud.tests.conftest import (
    MAC_PORT,
    MAC_STATE,
    MAC_VERIFIER,
    mac_challenge,
    mac_login_params,
    mac_sign_in,
)

pytestmark = pytest.mark.asyncio

CALLBACK = f"http://127.0.0.1:{MAC_PORT}/luna/callback"


async def _users(db) -> list[User]:
    return list((await db.execute(select(User))).scalars().all())


# ── Step 1: /auth/login?client=mac ────────────────────────────────────────────


@pytest.mark.parametrize("over,message", [
    ({"challenge": ""}, "Mac sign-in needs a PKCE S256 challenge."),
    ({"challenge": "short"}, "Mac sign-in needs a PKCE S256 challenge."),
    ({"challenge": "!" * 43}, "Mac sign-in needs a PKCE S256 challenge."),
    ({"challenge": "a" * 44}, "Mac sign-in needs a PKCE S256 challenge."),
    ({"port": ""}, "Mac sign-in needs a loopback port."),
    ({"port": "80"}, "Mac sign-in needs a loopback port."),
    ({"port": "1023"}, "Mac sign-in needs a loopback port."),
    ({"port": "65536"}, "Mac sign-in needs a loopback port."),
    ({"port": "49152x"}, "Mac sign-in needs a loopback port."),
    ({"port": "-4915"}, "Mac sign-in needs a loopback port."),
    ({"port": "evil.example.com"}, "Mac sign-in needs a loopback port."),
    ({"state": ""}, "Mac sign-in needs a state value."),
    ({"state": "s" * 21}, "Mac sign-in needs a state value."),
    ({"state": "s" * 65}, "Mac sign-in needs a state value."),
    ({"state": "s" * 21 + "&"}, "Mac sign-in needs a state value."),
])
async def test_mac_login_needs_challenge_port_and_state(
    anon_client, local_agent_policy, mac_identity, over, message,
):
    await local_agent_policy(enabled=True)
    r = await anon_client.get("/auth/login", params=mac_login_params(**over))
    assert r.status_code == 400
    assert r.json() == {"detail": message}


@pytest.mark.parametrize("missing", ["challenge", "port", "state"])
async def test_mac_login_refuses_a_missing_parameter(anon_client, local_agent_policy, missing):
    await local_agent_policy(enabled=True)
    params = mac_login_params()
    del params[missing]
    r = await anon_client.get("/auth/login", params=params)
    assert r.status_code == 400


async def test_mac_login_goes_to_the_identity_provider_with_a_signed_state(
    anon_client, local_agent_policy, mac_identity,
):
    await local_agent_policy(enabled=True)
    r = await anon_client.get("/auth/login", params=mac_login_params())
    assert r.status_code == 302
    signed = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
    st = auth_routes._signer("oauth-state").loads(signed, max_age=auth_routes.STATE_MAX_AGE)
    assert st["client"] == "mac"
    assert st["challenge"] == mac_challenge()
    assert st["port"] == MAC_PORT
    assert st["s"] == MAC_STATE
    assert st["n"]
    assert "set-cookie" not in r.headers


async def test_mac_login_when_the_feature_is_off_answers_unavailable(
    anon_client, mac_identity, db_session,
):
    # Nothing stored: the code default is "off".
    r = await anon_client.get("/auth/login", params=mac_login_params())
    assert r.status_code == 302
    assert r.headers["location"] == f"{CALLBACK}?error=unavailable&state={MAC_STATE}"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert "set-cookie" not in r.headers
    assert mac_identity.exchanges == 0
    assert await _users(db_session) == []


# ── Step 2: the callback ──────────────────────────────────────────────────────


async def test_mac_sign_in_hands_a_code_to_the_loopback_listener(
    anon_client, local_agent_policy, mac_identity, db_session,
):
    await local_agent_policy(enabled=True)
    r = await anon_client.get("/auth/login", params=mac_login_params())
    hop = urlsplit(r.headers["location"])
    r = await anon_client.get(hop.path, params=parse_qs(hop.query))

    assert r.status_code == 302
    loc = r.headers["location"]
    code = parse_qs(urlsplit(loc).query)["code"][0]
    assert loc == f"{CALLBACK}?code={code}&state={MAC_STATE}"
    assert "set-cookie" not in r.headers
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "no-referrer"

    user = (await _users(db_session))[0]
    account = (await db_session.execute(select(Account))).scalar_one()
    data = auth_routes.load_mac_handoff(code)
    assert data["u"] == str(user.id)
    assert data["a"] == str(account.id)
    assert data["c"] == mac_challenge()
    assert len(data["j"]) >= 22
    assert user.email == "mac.user@example.com"


async def test_every_mac_code_has_its_own_id(anon_client, local_agent_policy, mac_identity):
    await local_agent_policy(enabled=True)
    first = await mac_sign_in(anon_client)
    second = await mac_sign_in(anon_client)
    assert first["state"] == second["state"] == MAC_STATE
    a, b = auth_routes.load_mac_handoff(first["code"]), auth_routes.load_mac_handoff(second["code"])
    assert a["j"] != b["j"]
    assert a["u"] == b["u"]


async def test_the_port_comes_from_the_signed_state_only(
    anon_client, local_agent_policy, mac_identity,
):
    await local_agent_policy(enabled=True)
    r = await anon_client.get("/auth/login", params=mac_login_params(port="50123"))
    hop = urlsplit(r.headers["location"])
    params = parse_qs(hop.query)
    # A caller cannot steer the answer somewhere else.
    params.update({"port": ["6000"], "redirect_uri": ["http://evil.example.com/"]})
    r = await anon_client.get(hop.path, params=params)
    assert r.headers["location"].startswith("http://127.0.0.1:50123/luna/callback?code=")


async def test_mac_sign_in_cancelled_at_the_identity_provider(
    anon_client, local_agent_policy, mac_identity, db_session,
):
    await local_agent_policy(enabled=True)
    mac_identity.idp_error = "access_denied"
    out = await mac_sign_in(anon_client)
    assert out["location"] == f"{CALLBACK}?error=cancelled&state={MAC_STATE}"
    assert mac_identity.exchanges == 0
    assert await _users(db_session) == []


async def test_mac_callback_without_a_code_is_cancelled(
    anon_client, local_agent_policy, mac_identity,
):
    await local_agent_policy(enabled=True)
    r = await anon_client.get("/auth/login", params=mac_login_params())
    signed = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
    r = await anon_client.get("/auth/google/callback", params={"state": signed})
    assert r.status_code == 302
    assert r.headers["location"] == f"{CALLBACK}?error=cancelled&state={MAC_STATE}"
    assert "set-cookie" not in r.headers


async def test_mac_sign_in_failed_code_exchange(
    anon_client, local_agent_policy, mac_identity, db_session,
):
    await local_agent_policy(enabled=True)
    mac_identity.fail = True
    out = await mac_sign_in(anon_client)
    assert out["location"] == f"{CALLBACK}?error=failed&state={MAC_STATE}"
    assert await _users(db_session) == []


async def test_mac_sign_in_answers_failed_when_the_policy_cannot_be_read(
    anon_client, local_agent_policy, mac_identity, db_session, monkeypatch,
):
    await local_agent_policy(enabled=True)
    r = await anon_client.get("/auth/login", params=mac_login_params())
    hop = urlsplit(r.headers["location"])

    async def broken():
        raise RuntimeError("database is away")

    monkeypatch.setattr(auth_routes, "_mac_policy", broken)
    r = await anon_client.get(hop.path, params=parse_qs(hop.query))
    assert r.status_code == 302
    assert r.headers["location"] == f"{CALLBACK}?error=failed&state={MAC_STATE}"
    assert mac_identity.exchanges == 0
    assert await _users(db_session) == []


async def test_mac_sign_in_restricted_by_the_sign_up_allowlist(
    anon_client, local_agent_policy, mac_identity, db_session, monkeypatch,
):
    from fastapi import HTTPException

    def deny(email):
        raise HTTPException(403, "Sign-ups are currently restricted.")

    await local_agent_policy(enabled=True)
    monkeypatch.setattr(auth_routes, "_enforce_email_allowlist", deny)
    out = await mac_sign_in(anon_client)
    assert out["location"] == f"{CALLBACK}?error=restricted&state={MAC_STATE}"
    assert await _users(db_session) == []


async def test_mac_sign_in_unavailable_for_an_email_outside_allowed_emails(
    anon_client, local_agent_policy, mac_identity, db_session,
):
    await local_agent_policy(enabled=True, allowed_emails=["someone.else@example.com"])
    out = await mac_sign_in(anon_client)
    assert out["location"] == f"{CALLBACK}?error=unavailable&state={MAC_STATE}"
    # Nobody the policy does not admit gets an account.
    assert await _users(db_session) == []


async def test_mac_sign_in_for_an_email_in_allowed_emails(
    anon_client, local_agent_policy, mac_identity,
):
    await local_agent_policy(enabled=True, allowed_emails=["mac.user@example.com"])
    mac_identity.sign_in_as("mac-sub-1", "Mac.User@Example.com", "Mac User")
    out = await mac_sign_in(anon_client)
    assert "code" in out and "error" not in out


async def test_mac_sign_in_switched_off_between_login_and_callback(
    anon_client, local_agent_policy, mac_identity, db_session,
):
    await local_agent_policy(enabled=True)
    r = await anon_client.get("/auth/login", params=mac_login_params())
    hop = urlsplit(r.headers["location"])
    await local_agent_policy(enabled=False)
    r = await anon_client.get(hop.path, params=parse_qs(hop.query))
    assert r.headers["location"] == f"{CALLBACK}?error=unavailable&state={MAC_STATE}"
    assert mac_identity.exchanges == 0
    assert await _users(db_session) == []


@pytest.mark.parametrize("params", [
    {"code": "fake-idp-code", "state": "forged"},
    {"state": "forged", "error": "access_denied"},
])
async def test_forged_state_never_redirects(anon_client, local_agent_policy, mac_identity, params):
    await local_agent_policy(enabled=True)
    r = await anon_client.get("/auth/google/callback", params=params)
    assert r.status_code in (400, 422)
    assert "location" not in r.headers


async def test_expired_mac_state_is_refused(
    anon_client, local_agent_policy, mac_identity, monkeypatch,
):
    await local_agent_policy(enabled=True)
    r = await anon_client.get("/auth/login", params=mac_login_params())
    hop = urlsplit(r.headers["location"])
    monkeypatch.setattr(auth_routes, "STATE_MAX_AGE", -1)
    r = await anon_client.get(hop.path, params=parse_qs(hop.query))
    assert r.status_code == 400
    assert "location" not in r.headers


async def test_signed_state_with_a_bad_port_is_refused(anon_client, local_agent_policy, mac_identity):
    """Only reachable with the signing secret; still no redirect to a port
    this code would not have accepted at login."""
    await local_agent_policy(enabled=True)
    for port in (80, "49152", 70000, None, True):
        signed = auth_routes._signer("oauth-state").dumps({
            "n": "n", "client": "mac", "challenge": mac_challenge(), "port": port, "s": MAC_STATE,
        })
        r = await anon_client.get(
            "/auth/google/callback", params={"code": "fake-idp-code", "state": signed},
        )
        if port == "49152":
            # A numeric string is the same port; nothing else is accepted.
            assert r.status_code == 302
            continue
        assert r.status_code == 400, port
        assert "location" not in r.headers


# ── The two hand-off codes are not interchangeable ────────────────────────────


async def test_a_mac_code_is_refused_by_the_mobile_token_endpoint(
    anon_client, local_agent_policy, mac_identity,
):
    await local_agent_policy(enabled=True)
    out = await mac_sign_in(anon_client)
    t = await anon_client.post(
        "/auth/mobile/token", json={"code": out["code"], "verifier": MAC_VERIFIER},
    )
    assert t.status_code == 400
    assert "token" not in t.text


async def test_an_ios_code_is_not_a_mac_code(anon_client, local_agent_policy, mac_identity):
    await local_agent_policy(enabled=True)
    r = await anon_client.get(
        "/auth/login", params={"client": "ios", "challenge": mac_challenge()},
    )
    hop = urlsplit(r.headers["location"])
    r = await anon_client.get(hop.path, params=parse_qs(hop.query))
    assert r.headers["location"].startswith("lunacontrol://auth?code=")
    ios_code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
    assert auth_routes.load_mac_handoff(ios_code) is None


async def test_expired_mac_code_does_not_load(
    anon_client, local_agent_policy, mac_identity, monkeypatch,
):
    await local_agent_policy(enabled=True)
    out = await mac_sign_in(anon_client)
    assert auth_routes.load_mac_handoff(out["code"]) is not None
    monkeypatch.setattr(auth_routes, "HANDOFF_MAX_AGE", -1)
    assert auth_routes.load_mac_handoff(out["code"]) is None


# ── Web and iPhone are as they were ───────────────────────────────────────────


async def test_web_and_ios_ignore_the_local_agent_switch(anon_client, mac_identity):
    """The feature is off here (nothing stored); web and iPhone sign in."""
    r = await anon_client.get("/auth/login")
    hop = urlsplit(r.headers["location"])
    st = auth_routes._signer("oauth-state").loads(parse_qs(hop.query)["state"][0])
    assert set(st) == {"n", "client", "challenge"}
    assert (st["client"], st["challenge"]) == ("web", "")
    r = await anon_client.get(hop.path, params=parse_qs(hop.query))
    assert r.headers["location"] == "/dashboard"
    assert "luna_session=" in r.headers["set-cookie"]

    r = await anon_client.get("/auth/login", params={"client": "ios", "challenge": mac_challenge()})
    hop = urlsplit(r.headers["location"])
    st = auth_routes._signer("oauth-state").loads(parse_qs(hop.query)["state"][0])
    assert set(st) == {"n", "client", "challenge"}
    assert (st["client"], st["challenge"]) == ("ios", mac_challenge())
    r = await anon_client.get(hop.path, params=parse_qs(hop.query))
    assert r.headers["location"].startswith("lunacontrol://auth?code=")
    assert "set-cookie" not in r.headers


async def test_an_unknown_client_is_still_the_web_flow(anon_client, mac_identity):
    r = await anon_client.get("/auth/login", params={"client": "macos", "port": "1"})
    assert r.status_code == 302
    hop = urlsplit(r.headers["location"])
    st = auth_routes._signer("oauth-state").loads(parse_qs(hop.query)["state"][0])
    assert st["client"] == "web"


@pytest.mark.parametrize("query", [
    {},
    {"state": "forged"},
    {"code": "fake-idp-code"},
    {"error": "access_denied"},
    {"error": "access_denied", "state": "forged"},
    {"code": "fake-idp-code", "state": "forged"},
])
async def test_web_callback_answers_bad_requests_as_before(anon_client, mac_identity, query):
    """``code`` used to be a required query parameter. It is optional now, for
    the Mac flow only; for every other caller the answer must be what FastAPI
    gave when it was required. The reference is a route declared the old way."""
    ref_app = FastAPI()

    @ref_app.get("/auth/google/callback")
    async def old_signature(code: str, state: str):
        try:
            auth_routes._signer("oauth-state").loads(state, max_age=auth_routes.STATE_MAX_AGE)
        except Exception:
            from fastapi import HTTPException
            raise HTTPException(400, "Sign-in expired or invalid — please try again.")

    async with AsyncClient(transport=ASGITransport(app=ref_app), base_url="http://test") as ref:
        want = await ref.get("/auth/google/callback", params=query)
    got = await anon_client.get("/auth/google/callback", params=query)
    assert got.status_code == want.status_code
    assert got.content == want.content
    assert got.headers["content-type"] == want.headers["content-type"]


async def test_web_callback_with_a_valid_state_and_no_code_is_422(anon_client, mac_identity):
    r = await anon_client.get("/auth/login")
    signed = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
    r = await anon_client.get("/auth/google/callback", params={"state": signed, "error": "x"})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["query", "code"]
    assert "location" not in r.headers
