"""Phone tunnel (plan 085): the luna-service side. The tunnel service itself
is replaced by a scripted stand-in; its own behaviour is tested in tunnel/."""

from __future__ import annotations

import base64
import json
import uuid
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from cloud.api import local_agent_routes as lar
from cloud.db.models import Agent, LocalLuna, RemoteAccessLog, RemoteClient, User
from cloud.gateway import phone_tunnel as pt
from cloud.tests.conftest import device_headers, mac_link

pytestmark = pytest.mark.asyncio

SERVICE, CALLBACK = "svc-secret-for-tests", "cb-secret-for-tests"
TUNNEL = {"Authorization": f"Bearer {CALLBACK}"}
PAGE = {"Accept": "text/html", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}


class FakeTunnel:
    """Stands in for the tunnel service behind ``phone_tunnel.http_client``."""

    def __init__(self):
        self.online: dict[str, list[dict]] = {}
        self.requests: list[httpx.Request] = []
        self.status_calls = 0
        self.disconnected: list[str] = []
        self.down = False
        self.reply = lambda request: httpx.Response(200, json={"hello": "from the mac"})
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("no tunnel")
        assert request.headers["authorization"] == f"Bearer {SERVICE}"
        path = request.url.path
        if path == "/devices":
            self.status_calls += 1
            asked = json.loads(request.content)["agent_ids"]
            return httpx.Response(200, json={"devices": {
                a: {"online": a in self.online, "lunas": self.online.get(a, [])} for a in asked
            }})
        if path.endswith("/disconnect"):
            self.disconnected.append(path.split("/")[2])
            return httpx.Response(200, json={"ok": True})
        self.requests.append(request)
        return self.reply(request)


@pytest.fixture
def tunnel(monkeypatch):
    monkeypatch.setenv("CLOUD_TUNNEL_URL", "http://tunnel.test")
    monkeypatch.setenv("CLOUD_TUNNEL_SERVICE_SECRET", SERVICE)
    monkeypatch.setenv("CLOUD_TUNNEL_CALLBACK_SECRET", CALLBACK)
    fake = FakeTunnel()
    monkeypatch.setattr(pt, "http_client", lambda: fake.client)
    return fake


@pytest_asyncio.fixture
async def mac(anon_client, local_agent_policy, mac_identity, db_session, session_client, tunnel):
    """Remote access on, a linked Mac that reported one Luna, and its owner
    signed in on a phone or a browser."""
    await local_agent_policy(enabled=True, remote_enabled=True)
    r = await mac_link(anon_client)
    assert r.status_code == 200, r.text
    out = r.json()
    agent_id, account_id = out["agent"]["id"], out["account"]["id"]
    r = await anon_client.post("/api/internal/tunnel/hello", headers=TUNNEL, json={
        "agent_id": agent_id, "lunas": [{"key": "luna-1", "name": "Work Luna", "remote": True}],
    })
    assert r.status_code == 200, r.text
    agent = (await db_session.execute(select(Agent).where(Agent.id == uuid.UUID(agent_id)))).scalar_one()
    user = await lar._linked_user(db_session, agent)
    luna = (await db_session.execute(select(LocalLuna))).scalar_one()
    tunnel.online[agent_id] = [{"key": "luna-1", "name": "Work Luna", "remote": True}]
    return SimpleNamespace(
        token=out["credential"]["token"], agent_id=agent_id, account_id=account_id,
        user=user, slug=luna.slug, http=await session_client(user.id, account_id), anon=anon_client,
    )


async def _credential(mac) -> str:
    r = await mac.http.post("/api/remote-clients", json={"kind": "ios", "label": "My iPhone"})
    assert r.status_code == 200, r.text
    return r.json()["credential"]


# ── Off by default ───────────────────────────────────────────────────────────

async def test_everything_is_off_until_switched_on(anon_client, local_agent_policy, mac_identity,
                                                   db_session, session_client, tunnel):
    await local_agent_policy(enabled=True)  # remote_enabled stays False
    out = (await mac_link(anon_client)).json()
    token = out["credential"]["token"]
    r = await anon_client.post("/api/internal/tunnel/authorize", headers=TUNNEL, json={"token": token})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "remote_disabled"
    r = await anon_client.get("/api/agent/local/remote", headers=device_headers(token))
    assert r.status_code == 200
    assert r.json()["available"] is False and r.json()["tunnel_url"] is None
    user = (await db_session.execute(select(User))).scalars().first()
    http = await session_client(user.id, out["account"]["id"])
    assert (await http.get("/api/local-lunas")).json() == {"enabled": False, "lunas": []}
    assert (await http.post("/api/remote-clients", json={})).status_code == 404
    assert (await http.get("/l/anything/", headers=PAGE)).status_code == 404
    assert tunnel.requests == []


async def test_unconfigured_tunnel_means_off(mac, monkeypatch):
    monkeypatch.delenv("CLOUD_TUNNEL_URL")
    assert (await mac.http.get("/api/local-lunas")).json()["enabled"] is False
    assert (await mac.http.get(f"/l/{mac.slug}/", headers=PAGE)).status_code == 404
    r = await mac.anon.get("/api/agent/local/remote", headers=device_headers(mac.token))
    assert r.json()["available"] is False


# ── What the tunnel service asks ─────────────────────────────────────────────

async def test_internal_routes_need_the_callback_secret(mac):
    for path, body in (("authorize", {"token": mac.token}),
                       ("hello", {"agent_id": mac.agent_id, "lunas": []}),
                       ("event", {"agent_id": mac.agent_id, "luna": "luna-1",
                                  "client_id": str(uuid.uuid4()), "event": "approved"})):
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Bearer {SERVICE}"}):
            r = await mac.anon.post(f"/api/internal/tunnel/{path}", headers=headers, json=body)
            assert r.status_code == 401, (path, headers)


async def test_authorize_answers_for_a_linked_mac(mac):
    r = await mac.anon.post("/api/internal/tunnel/authorize", headers=TUNNEL, json={"token": mac.token})
    assert r.status_code == 200, r.text
    assert r.json() == {"agent_id": mac.agent_id, "account_id": mac.account_id, "limits": {"max_streams": 32}}


async def test_authorize_refuses_a_bad_or_unlinked_token(mac):
    r = await mac.anon.post("/api/internal/tunnel/authorize", headers=TUNNEL, json={"token": "nope"})
    assert r.status_code == 401
    r = await mac.anon.post("/api/agent/local/unlink", headers=device_headers(mac.token))
    assert r.status_code == 200, r.text
    r = await mac.anon.post("/api/internal/tunnel/authorize", headers=TUNNEL, json={"token": mac.token})
    assert r.status_code in (401, 403)


async def test_authorize_respects_the_remote_allow_list(mac, local_agent_policy):
    await local_agent_policy(remote_allowed_emails=["someone.else@example.com"])
    r = await mac.anon.post("/api/internal/tunnel/authorize", headers=TUNNEL, json={"token": mac.token})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "remote_not_allowed"
    await local_agent_policy(remote_allowed_emails=[mac.user.email.upper()])
    r = await mac.anon.post("/api/internal/tunnel/authorize", headers=TUNNEL, json={"token": mac.token})
    assert r.status_code == 200


async def test_hello_adds_updates_tombstones_and_revives(mac, db_session):
    async def hello(lunas):
        r = await mac.anon.post("/api/internal/tunnel/hello", headers=TUNNEL,
                                json={"agent_id": mac.agent_id, "lunas": lunas})
        assert r.status_code == 200, r.text
        db_session.expire_all()
        return {row.luna_key: row for row in (await db_session.execute(select(LocalLuna))).scalars().all()}

    rows = await hello([{"key": "luna-1", "name": "Renamed", "remote": False},
                        {"key": "luna-2", "name": "Work Luna", "remote": True}])
    assert rows["luna-1"].name == "Renamed" and rows["luna-1"].remote_enabled is False
    assert rows["luna-1"].slug == mac.slug  # a rename keeps the address
    assert rows["luna-2"].slug == f"{mac.slug}-2"  # same name, another address
    rows = await hello([{"key": "luna-2", "name": "Work Luna", "remote": True}])
    assert rows["luna-1"].deleted_at is not None and rows["luna-2"].deleted_at is None
    assert (await mac.http.get(f"/l/{mac.slug}/", headers=PAGE)).status_code == 404
    rows = await hello([{"key": "luna-1", "name": "Renamed", "remote": True}])
    assert rows["luna-1"].deleted_at is None and rows["luna-1"].slug == mac.slug


async def test_hello_refuses_an_unknown_mac_and_a_bad_key(mac):
    r = await mac.anon.post("/api/internal/tunnel/hello", headers=TUNNEL,
                            json={"agent_id": str(uuid.uuid4()), "lunas": []})
    assert r.status_code == 404
    r = await mac.anon.post("/api/internal/tunnel/hello", headers=TUNNEL,
                            json={"agent_id": mac.agent_id, "lunas": [{"key": "../x", "name": "x"}]})
    assert r.status_code == 422


async def test_events_from_the_mac_reach_the_log(mac, db_session):
    credential = await _credential(mac)
    client_id = credential.split(".")[0]
    body = {"agent_id": mac.agent_id, "luna": "luna-1", "client_id": client_id, "event": "approved"}
    assert (await mac.anon.post("/api/internal/tunnel/event", headers=TUNNEL, json=body)).json() == {"ok": True}
    for bad in ({**body, "event": "invented"}, {**body, "client_id": str(uuid.uuid4())},
                {**body, "agent_id": str(uuid.uuid4())}):
        assert (await mac.anon.post("/api/internal/tunnel/event", headers=TUNNEL, json=bad)).json() == {"ok": False}
    events = [row.event for row in (await db_session.execute(
        select(RemoteAccessLog).order_by(RemoteAccessLog.at))).scalars().all()]
    assert sorted(events) == ["approved", "requested"]


# ── The Mac asks where to connect ────────────────────────────────────────────

async def test_a_mac_learns_where_to_connect(mac):
    r = await mac.anon.get("/api/agent/local/remote", headers=device_headers(mac.token))
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["available"] is True and out["tunnel_url"] == "ws://tunnel.test/connect"
    assert out["session_minutes"] == 720
    assert [(l["key"], l["slug"]) for l in out["lunas"]] == [("luna-1", mac.slug)]
    assert out["lunas"][0]["url"].endswith(f"/l/{mac.slug}/")
    assert (await mac.anon.get("/api/agent/local/remote")).status_code == 401


# ── Listing ──────────────────────────────────────────────────────────────────

async def test_listing_shows_lunas_with_their_macs_state(mac, tunnel):
    out = (await mac.http.get("/api/local-lunas")).json()
    assert out["enabled"] is True and len(out["lunas"]) == 1
    luna = out["lunas"][0]
    assert luna["slug"] == mac.slug and luna["name"] == "Work Luna"
    assert luna["online"] is True and luna["remote_enabled"] is True
    assert luna["url"] == f"/l/{mac.slug}/" and luna["device"]["id"] == mac.agent_id

    pt.reset_caches()
    tunnel.online.clear()
    assert (await mac.http.get("/api/local-lunas")).json()["lunas"][0]["online"] is False
    pt.reset_caches()
    tunnel.down = True
    assert (await mac.http.get("/api/local-lunas")).json()["lunas"][0]["online"] is False


async def test_status_is_asked_once_within_the_cache_window(mac, tunnel):
    for _ in range(3):
        await mac.http.get("/api/local-lunas")
    assert tunnel.status_calls == 1


async def test_listing_is_per_account(mac, session_client, admin_user, account):
    other = await session_client(admin_user.id, account.id)
    assert (await other.get("/api/local-lunas")).json()["lunas"] == []
    assert (await mac.anon.get("/api/local-lunas")).status_code == 401


# ── Phones and browsers ──────────────────────────────────────────────────────

async def test_a_client_is_created_listed_and_revoked(mac, db_session):
    credential = await _credential(mac)
    client_id, secret = credential.split(".", 1)
    row = (await db_session.execute(select(RemoteClient))).scalar_one()
    assert str(row.id) == client_id and secret not in row.secret_hash and len(row.secret_hash) == 64
    listed = (await mac.http.get("/api/remote-clients")).json()["clients"]
    assert [(c["id"], c["kind"], c["label"]) for c in listed] == [(client_id, "ios", "My iPhone")]
    assert "credential" not in listed[0] and "secret_hash" not in listed[0]

    r = await mac.http.post(f"/api/remote-clients/{client_id}/revoke")
    assert r.status_code == 200 and r.json()["revoked"] is True
    assert (await mac.http.get("/api/remote-clients")).json()["clients"] == []
    r = await mac.http.get(f"/l/{mac.slug}/api/x", headers={"X-Luna-Client": credential})
    assert r.status_code == 401 and r.json()["detail"]["code"] == "client_required"


async def test_another_account_cannot_revoke_or_use_a_client(mac, session_client, admin_user, account):
    credential = await _credential(mac)
    other = await session_client(admin_user.id, account.id)
    assert (await other.post(f"/api/remote-clients/{credential.split('.')[0]}/revoke")).status_code == 404
    assert (await other.post("/api/remote-clients/not-a-uuid/revoke")).status_code == 404
    # Not a member of the Mac's account: the Luna does not exist for them.
    r = await other.get(f"/l/{mac.slug}/api/x", headers={"X-Luna-Client": credential})
    assert r.status_code == 404


async def test_bad_kind_is_refused(mac):
    assert (await mac.http.post("/api/remote-clients", json={"kind": "toaster"})).status_code == 422


# ── /l/<slug>/… ──────────────────────────────────────────────────────────────

async def test_a_request_is_forwarded_with_the_viewer(mac, tunnel):
    credential = await _credential(mac)
    r = await mac.http.post(f"/l/{mac.slug}/api/chat?x=1", content=b'{"q":1}', headers={
        "X-Luna-Client": credential, "Content-Type": "application/json", "X-Luna-User": "forged",
    })
    assert r.status_code == 200 and r.json() == {"hello": "from the mac"}
    sent = tunnel.requests[-1]
    assert sent.url.path == f"/t/{mac.agent_id}/luna-1/api/chat" and sent.url.query == b"x=1"
    assert sent.content == b'{"q":1}'
    for dropped in ("cookie", "x-luna-client", "x-luna-session", "x-luna-user"):
        assert dropped not in sent.headers
    assert sent.headers["x-luna-public-base"] == f"http://test/l/{mac.slug}"
    raw = sent.headers["x-luna-viewer"]
    viewer = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    assert viewer == {
        "user_id": str(mac.user.id), "email": mac.user.email, "client_id": credential.split(".")[0],
        "client_label": "My iPhone", "client_kind": "ios", "session_minutes": 720,
    }


async def test_no_session_no_luna(mac):
    assert (await mac.anon.get(f"/l/{mac.slug}/", headers=PAGE)).status_code == 401


async def test_unknown_slug_and_allow_list(mac, local_agent_policy):
    assert (await mac.http.get("/l/no-such-luna/", headers=PAGE)).status_code == 404
    await local_agent_policy(remote_allowed_emails=["someone.else@example.com"])
    assert (await mac.http.get(f"/l/{mac.slug}/", headers=PAGE)).status_code == 404


async def test_without_a_credential_an_api_call_is_refused(mac, tunnel):
    r = await mac.http.get(f"/l/{mac.slug}/api/x")
    assert r.status_code == 401 and r.json()["detail"]["code"] == "client_required"
    r = await mac.http.get(f"/l/{mac.slug}/", headers={**PAGE, "X-Luna-Client": "junk"})
    assert r.status_code == 401
    assert tunnel.requests == []


async def test_a_browser_gets_its_own_credential_on_first_page(mac, tunnel, db_session):
    tunnel.reply = lambda request: httpx.Response(
        200, headers={"content-type": "text/html"}, content=b'<html><script src="/static/app.js"></script></html>')
    r = await mac.http.get(f"/l/{mac.slug}/", headers={**PAGE, "User-Agent": "Mozilla/5.0 (iPhone) Safari/605"})
    assert r.status_code == 200
    assert f"/l/{mac.slug}/static/app.js" in r.text
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("luna_client=") and "HttpOnly" in cookie and "Path=/l/" in cookie
    row = (await db_session.execute(select(RemoteClient))).scalar_one()
    assert row.kind == "web" and row.label == "Safari on iPhone"
    # The same browser again: no second client.
    r = await mac.http.get(f"/l/{mac.slug}/api/x")
    assert r.status_code == 200
    assert len((await db_session.execute(select(RemoteClient))).scalars().all()) == 1


@pytest.mark.parametrize("code,status,retry", [
    ("device_offline", 503, True), ("not_approved", 403, True), ("remote_off", 403, False),
    ("luna_down", 503, True), ("unknown_luna", 404, False), ("too_many_streams", 429, True),
    ("stream_reset", 503, True),
])
async def test_tunnel_errors_become_pages_and_json(mac, tunnel, code, status, retry):
    credential = await _credential(mac)
    tunnel.reply = lambda request: httpx.Response(
        502, headers={"x-luna-tunnel-error": code}, json={"detail": {"code": code}})
    r = await mac.http.get(f"/l/{mac.slug}/api/x", headers={"X-Luna-Client": credential})
    assert r.status_code == status and r.json()["detail"]["code"] == code
    r = await mac.http.get(f"/l/{mac.slug}/", headers={**PAGE, "X-Luna-Client": credential})
    assert r.status_code == 200 and r.headers["x-luna-remote-state"] == code
    assert ("location.reload" in r.text) is retry


async def test_an_unreachable_tunnel_is_a_page_not_a_crash(mac, tunnel):
    credential = await _credential(mac)
    tunnel.down = True
    r = await mac.http.get(f"/l/{mac.slug}/", headers={**PAGE, "X-Luna-Client": credential})
    assert r.status_code == 200 and r.headers["x-luna-remote-state"] == "tunnel_unreachable"
    r = await mac.http.get(f"/l/{mac.slug}/api/x", headers={"X-Luna-Client": credential})
    assert r.status_code == 503


async def test_a_luna_cannot_overwrite_our_cookies(mac, tunnel):
    credential = await _credential(mac)
    tunnel.reply = lambda request: httpx.Response(200, headers=[
        ("set-cookie", "luna_session=stolen; Path=/"), ("set-cookie", "luna_client=x; Path=/l/"),
        ("set-cookie", "theme=dark; Path=/"), ("content-type", "application/json"),
    ], content=b"{}")
    r = await mac.http.get(f"/l/{mac.slug}/api/x", headers={"X-Luna-Client": credential})
    assert r.headers.get_list("set-cookie") == ["theme=dark; Path=/"]


async def test_a_foreign_site_cannot_post_through(mac, tunnel):
    credential = await _credential(mac)
    r = await mac.http.post(f"/l/{mac.slug}/api/x", headers={
        "X-Luna-Client": credential, "Origin": "https://evil.example"})
    assert r.status_code == 403
    assert tunnel.requests == []


async def test_a_stream_passes_through(mac, tunnel):
    credential = await _credential(mac)
    tunnel.reply = lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=b"data: one\n\ndata: two\n\n")
    r = await mac.http.get(f"/l/{mac.slug}/api/stream", headers={
        "X-Luna-Client": credential, "Accept": "text/event-stream"})
    assert r.status_code == 200 and r.text == "data: one\n\ndata: two\n\n"
    assert r.headers["x-accel-buffering"] == "no"
