"""Phone tunnel (plan 085), the whole path on loopback ports: luna-service, the
real tunnel service, the Mac app's tunnel client (``lunactl remote bridge`` from
luna-mac plan 010) and a stand-in Luna.

Runs only when ``LUNACTL`` names a built lunactl:
    LUNACTL=…/luna-mac/app/.build/debug/lunactl pytest cloud/tests/test_phone_tunnel_e2e.py
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import tempfile
import uuid

import httpx
import pytest
import pytest_asyncio
import uvicorn
import websockets
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from cloud.api import local_agent_routes as lar
from cloud.db.models import Agent, Base, RemoteAccessLog
from cloud.gateway import phone_tunnel as pt
from cloud.tests.conftest import _make_session_cookie, mac_link

LUNACTL = os.environ.get("LUNACTL", "")
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(not LUNACTL, reason="LUNACTL is not set")]

SERVICE, CALLBACK, OWNER = "svc-e2e", "cb-e2e", "OWNER-TOKEN-E2E"
PAGE = {"Accept": "text/html", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}


@pytest_asyncio.fixture
async def db_engine(tmp_path):
    """A database in a file: the servers here answer at the same time, and the
    one shared connection of the in-memory database would mix their transactions."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/e2e.db", connect_args={"timeout": 30})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _luna() -> FastAPI:
    app = FastAPI()

    @app.get("/")
    async def index():
        return HTMLResponse('<html><head><script src="/assets/app.js"></script></head><body>Luna</body></html>')

    @app.get("/api/auth/status")
    async def status():
        return {"has_account": True, "onboarding_complete": True, "trusted_proxy": False}

    @app.api_route("/api/echo", methods=["GET", "POST"])
    async def echo(request: Request):
        return JSONResponse({"auth": request.headers.get("authorization"), "cookie": request.headers.get("cookie"),
                             "body": (await request.body()).decode()})

    @app.get("/api/stream")
    async def stream():
        async def gen():
            for i in range(3):
                yield f"data: {i}\n\n".encode()
                await asyncio.sleep(0.3)
        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        await sock.accept()
        await sock.send_text("auth=" + (sock.headers.get("authorization") or ""))
        try:
            while True:
                await sock.send_text("echo:" + await sock.receive_text())
        except Exception:
            pass

    return app


async def _serve(app, port):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    return server, task


def _ctl(env, *args) -> str:
    return subprocess.run([LUNACTL, "remote", *args], env=env, capture_output=True, text=True, check=True).stdout


async def test_a_phone_reaches_a_luna_on_a_mac(_patch_db, anon_client, local_agent_policy, mac_identity,
                                               db_session, monkeypatch):
    from cloud.main import create_app
    from tunnel.app import create_app as create_tunnel
    from tunnel.authorizer import HttpAuthorizer
    from tunnel.settings import Settings as TunnelSettings

    sp, tp, lp = _port(), _port(), _port()
    base = f"http://127.0.0.1:{sp}"
    monkeypatch.setenv("CLOUD_TUNNEL_URL", f"http://127.0.0.1:{tp}")
    monkeypatch.setenv("CLOUD_TUNNEL_SERVICE_SECRET", SERVICE)
    monkeypatch.setenv("CLOUD_TUNNEL_CALLBACK_SECRET", CALLBACK)
    monkeypatch.setattr(pt, "_http", None)
    from cloud import config as cloud_config
    monkeypatch.setattr(cloud_config.get_settings(), "base_url", base)

    await local_agent_policy(enabled=True, remote_enabled=True)
    out = (await mac_link(anon_client)).json()
    token, agent_id, account_id = out["credential"]["token"], out["agent"]["id"], out["account"]["id"]
    agent = (await db_session.execute(select(Agent).where(Agent.id == uuid.UUID(agent_id)))).scalar_one()
    user = await lar._linked_user(db_session, agent)
    session = {"luna_session": _make_session_cookie(str(user.id), str(account_id))}

    servers = [await _serve(create_app(), sp), await _serve(_luna(), lp)]
    settings = TunnelSettings(service_secret=SERVICE, callback_secret=CALLBACK, luna_service_url=base)
    servers.append(await _serve(create_tunnel(settings, HttpAuthorizer(base, CALLBACK)), tp))

    root = tempfile.mkdtemp(prefix="luna-e2e-")
    env = {**os.environ, "LUNA_APP_ROOT": root, "LUNA_ENGINES_DIR": tempfile.mkdtemp(prefix="engines-"),
           "LUNA_REMOTE_TEST_TOKEN": token, "LUNA_REMOTE_TEST_OWNER_TOKEN": OWNER}
    await asyncio.to_thread(_ctl, env, "on")
    # The Mac asks luna-service where to connect, as the app does.
    async with httpx.AsyncClient(timeout=15) as plain:
        offer = (await plain.get(f"{base}/api/agent/local/remote", headers={"Authorization": f"Bearer {token}"})).json()
    assert offer["available"] is True
    mac = await asyncio.create_subprocess_exec(
        LUNACTL, "remote", "bridge", f"ws://127.0.0.1:{tp}/connect", str(lp), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        assert (await asyncio.wait_for(mac.stdout.readline(), 15)).decode().strip() == "ready"
        async with httpx.AsyncClient(timeout=20, cookies=session, base_url=base) as phone:
            for _ in range(40):
                lunas = (await phone.get("/api/local-lunas")).json()["lunas"]
                if lunas and lunas[0]["online"]:
                    break
                await asyncio.sleep(0.25)
            assert [(l["name"], l["online"]) for l in lunas] == [("Luna", True)], lunas
            slug = lunas[0]["slug"]

            made = (await phone.post("/api/remote-clients", json={"kind": "ios", "label": "My iPhone"})).json()
            app = {"X-Luna-Client": made["credential"]}

            r = await phone.get(f"/l/{slug}/api/echo", headers=app)
            assert r.status_code != 200 and r.json()["detail"]["code"] == "not_approved", r.text
            asked = (await asyncio.wait_for(mac.stdout.readline(), 5)).decode().split()
            assert asked[0] == "asked" and asked[2:] == ["My", "iPhone"], asked
            await asyncio.to_thread(_ctl, env, "approve", asked[1][:8])

            r = await phone.post(f"/l/{slug}/api/echo", headers={**app, "Authorization": "Bearer from-the-phone"}, content=b"hello")
            assert r.status_code == 200, r.text
            assert r.json() == {"auth": f"Bearer {OWNER}", "cookie": None, "body": "hello"}

            r = await phone.get(f"/l/{slug}/api/auth/status", headers=app)
            assert r.json()["trusted_proxy"] is True
            r = await phone.post(f"/l/{slug}/api/auth/proxy-login", headers=app)
            assert r.status_code == 200 and r.json()["access_token"] != OWNER

            r = await phone.get(f"/l/{slug}/", headers=app)
            assert f'src="/l/{slug}/assets/app.js"' in r.text, r.text

            chunks = []
            async with phone.stream("GET", f"/l/{slug}/api/stream", headers=app) as s:
                async for chunk in s.aiter_text():
                    chunks.append(chunk)
            assert "".join(chunks).count("data:") == 3

            ws_url = f"ws://127.0.0.1:{sp}/l/{slug}/ws"
            cookie = "luna_session=" + session["luna_session"]
            async with websockets.connect(ws_url, additional_headers={"Cookie": cookie, **app}) as sock:
                assert await asyncio.wait_for(sock.recv(), 5) == f"auth=Bearer {OWNER}"
                await sock.send("hi")
                assert await asyncio.wait_for(sock.recv(), 5) == "echo:hi"
            with pytest.raises(Exception):
                async with websockets.connect(ws_url, additional_headers={"Cookie": cookie, **app}, origin="https://evil.example"):
                    pass

            # A browser of the same person is another client, and asks again.
            async with httpx.AsyncClient(timeout=20, cookies=session, base_url=base) as browser:
                r = await browser.get(f"/l/{slug}/", headers=PAGE)
                assert r.headers.get("x-luna-remote-state") == "not_approved", (r.status_code, r.text[:200])
                assert "luna_client" in browser.cookies
            await asyncio.wait_for(mac.stdout.readline(), 5)

            # Nobody else gets anywhere.
            async with httpx.AsyncClient(timeout=20, base_url=base) as stranger:
                assert (await stranger.get(f"/l/{slug}/api/echo", headers=app)).status_code in (401, 404)

            # Revoking at luna-service cuts the phone off at once.
            assert (await phone.post(f"/api/remote-clients/{made['id']}/revoke")).status_code == 200
            assert (await phone.get(f"/l/{slug}/api/echo", headers=app)).status_code == 401

            # The Mac reports its decisions within a few seconds.
            for _ in range(32):
                events = (await db_session.execute(select(RemoteAccessLog.event))).scalars().all()
                if "approved" in events:
                    break
                await asyncio.sleep(0.25)
            assert "approved" in events, events

            # Switching off at the Mac ends it for everyone.
            await asyncio.to_thread(_ctl, env, "off")
            made = (await phone.post("/api/remote-clients", json={"kind": "ios", "label": "Second"})).json()
            await asyncio.sleep(4)
            r = await phone.get(f"/l/{slug}/api/echo", headers={"X-Luna-Client": made["credential"]})
            assert r.status_code != 200 and r.json()["detail"]["code"] == "remote_off", r.text
    finally:
        mac.terminate()
        await mac.wait()
        for server, task in servers:
            server.should_exit = True
        await asyncio.gather(*(t for _, t in servers), return_exceptions=True)
