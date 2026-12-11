"""A real tunnel on a loopback port, a scripted Mac, and luna-service's secret."""

from __future__ import annotations

import asyncio
import base64
import json
import socket

import httpx
import pytest
import pytest_asyncio
import uvicorn
import websockets

from tunnel import frames
from tunnel.app import create_app
from tunnel.authorizer import Authorizer, Grant, Refusal
from tunnel.settings import Settings

SERVICE = "service-secret-for-tests"
AGENT = "11111111-1111-1111-1111-111111111111"


class FakeAuthorizer(Authorizer):
    def __init__(self):
        self.tokens: dict[str, Grant | Refusal] = {"good": Grant(AGENT, "acct-1")}
        self.hellos: list[tuple[str, list[dict]]] = []
        self.events: list[tuple[str, dict]] = []
        self.calls = 0

    async def authorize(self, token):
        self.calls += 1
        return self.tokens.get(token, Refusal("token_unknown"))

    async def hello(self, agent_id, lunas):
        self.hellos.append((agent_id, lunas))

    async def event(self, agent_id, payload):
        self.events.append((agent_id, payload))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Tunnel:
    def __init__(self, port, settings, authorizer, app):
        self.port, self.settings, self.authorizer, self.app = port, settings, authorizer, app
        self.http = f"http://127.0.0.1:{port}"
        self.ws = f"ws://127.0.0.1:{port}"
        self.auth = {"authorization": f"Bearer {SERVICE}"}

    def client(self, **kw) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.http, headers=self.auth, timeout=10, **kw)


@pytest.fixture
def tunnel_settings():
    return Settings(service_secret=SERVICE, callback_secret="cb", head_timeout=2.0,
                    stream_idle_timeout=2.0, queue_put_timeout=1.0, hello_timeout=1.0,
                    ping_interval=30.0, reauthorize_interval=30.0, max_body_bytes=1024 * 1024,
                    max_streams=4)


@pytest_asyncio.fixture
async def tunnel(tunnel_settings):
    authorizer = FakeAuthorizer()
    app = create_app(tunnel_settings, authorizer)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                           ws="websockets", lifespan="off"))
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.01)
    yield Tunnel(port, tunnel_settings, authorizer, app)
    server.should_exit = True
    await asyncio.wait_for(task, 5)


class Mac:
    """The Mac's end of the tunnel, driven by a test."""

    def __init__(self, ws):
        self.ws = ws
        self.ready: dict = {}

    @classmethod
    async def connect(cls, tunnel: Tunnel, token="good", lunas=None, hello=True):
        ws = await websockets.connect(f"{tunnel.ws}/connect",
                                      additional_headers={"authorization": f"Bearer {token}"},
                                      max_size=None)
        mac = cls(ws)
        if hello:
            await mac.send({"type": "hello", "protocol": 1, "app_version": "0.0.1",
                            "lunas": lunas if lunas is not None else
                            [{"key": "home", "name": "Luna", "remote": True}]})
            mac.ready = await mac.recv_json()
            assert mac.ready["type"] == "ready"
        return mac

    async def send(self, message: dict):
        await self.ws.send(json.dumps(message))

    async def frame(self, kind, stream, payload=b""):
        await self.ws.send(frames.encode(kind, stream, payload))

    async def recv(self, timeout=3.0):
        raw = await asyncio.wait_for(self.ws.recv(), timeout)
        if isinstance(raw, bytes):
            return frames.decode(raw)
        return json.loads(raw)

    async def recv_json(self, timeout=3.0) -> dict:
        msg = await self.recv(timeout)
        assert isinstance(msg, dict), msg
        return msg

    async def recv_request(self, timeout=3.0):
        """An ``open`` and its whole body."""
        opened = await self.recv_json(timeout)
        assert opened["type"] == "open", opened
        body = b""
        while True:
            kind, stream, payload = await self.recv(timeout)
            assert stream == opened["stream"]
            if kind == frames.END:
                return opened, body
            assert kind == frames.BODY
            body += payload

    async def respond(self, stream, status=200, headers=None, body=b""):
        await self.send({"type": "head", "stream": stream, "status": status,
                         "headers": headers or [["content-type", "text/plain"]]})
        for part in frames.chunks(body):
            await self.frame(frames.BODY, stream, part)
        await self.frame(frames.END, stream)

    async def close(self):
        await self.ws.close()


def viewer(**kw) -> str:
    return base64.urlsafe_b64encode(json.dumps(kw).encode()).decode().rstrip("=")
