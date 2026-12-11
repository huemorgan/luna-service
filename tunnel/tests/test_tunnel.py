from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import websockets

from tunnel import frames
from tunnel.authorizer import Grant, Refusal
from tunnel.tests.conftest import AGENT, Mac, viewer

pytestmark = pytest.mark.asyncio


async def _close_code(tunnel, token="good", hello=None) -> int:
    ws = await websockets.connect(f"{tunnel.ws}/connect",
                                  additional_headers={"authorization": f"Bearer {token}"})
    try:
        if hello is not None:
            await ws.send(hello)
        said = None
        while True:
            said = await asyncio.wait_for(ws.recv(), 3)
    except websockets.ConnectionClosed as exc:
        # The tunnel says why in a message before it closes, with the same code.
        assert json.loads(said) == {"type": "bye", "code": exc.rcvd.code, "reason": exc.rcvd.reason}
        return exc.rcvd.code
    finally:
        await ws.close()
    raise AssertionError("not closed")


async def _until_closed(mac) -> int:
    """Reads a connected Mac's messages until the tunnel closes it; the last
    one is the tunnel's ``bye`` with the close code."""
    said = None
    try:
        while True:
            said = await asyncio.wait_for(mac.recv(), 3)
    except websockets.ConnectionClosed as exc:
        assert isinstance(said, dict) and said["type"] == "bye" and said["code"] == exc.rcvd.code, said
        return exc.rcvd.code


async def _wsc(url, **kw):
    return await websockets.connect(url, **kw)


# ── the Mac's connection ─────────────────────────────────────────────────────

async def test_connect_reports_lunas_and_status(tunnel):
    mac = await Mac.connect(tunnel, lunas=[{"key": "home", "name": "Luna", "remote": True},
                                           {"key": "two", "name": "Luna 2"},
                                           {"key": "home", "name": "dup"}, {"nokey": 1}])
    assert mac.ready["max_streams"] == 4
    await asyncio.sleep(0.05)
    assert tunnel.authorizer.hellos[-1] == (AGENT, [
        {"key": "home", "name": "Luna", "remote": True, "port_ok": True},
        {"key": "two", "name": "Luna 2", "remote": False, "port_ok": True}])
    async with tunnel.client() as c:
        r = await c.post("/devices", json={"agent_ids": [AGENT, "other"]})
    data = r.json()["devices"]
    assert data[AGENT]["online"] is True and len(data[AGENT]["lunas"]) == 2
    assert data["other"] == {"online": False, "lunas": []}
    await mac.close()
    await asyncio.sleep(0.1)
    async with tunnel.client() as c:
        assert (await c.post("/devices", json={"agent_ids": [AGENT]})).json()["devices"][AGENT]["online"] is False


async def test_connect_refusals(tunnel):
    tunnel.authorizer.tokens.update({
        "dead": Refusal("token_revoked"), "off": Refusal("remote_disabled"),
        "later": Refusal("authorize_unavailable", retry=True)})
    assert await _close_code(tunnel, "nope") == 4401
    assert await _close_code(tunnel, "dead") == 4401
    assert await _close_code(tunnel, "off") == 4403
    assert await _close_code(tunnel, "later") == 4503
    assert await _close_code(tunnel, "good") == 4408  # no hello
    assert await _close_code(tunnel, "good", hello='{"type":"hello","protocol":99}') == 4400
    assert await _close_code(tunnel, "good", hello="not json") == 4400
    assert tunnel.app.state.devices == {}


async def test_second_connection_replaces_first(tunnel):
    first = await Mac.connect(tunnel)
    second = await Mac.connect(tunnel)
    assert await _until_closed(first) == 4409
    async with tunnel.client() as c:
        task = asyncio.create_task(c.get(f"/t/{AGENT}/home/x"))
        opened, _ = await second.recv_request()
        await second.respond(opened["stream"], body=b"second")
        assert (await task).text == "second"
    await second.close()


async def test_reauthorization_cuts_a_revoked_mac(tunnel, tunnel_settings):
    tunnel_settings.ping_interval = 0.05
    tunnel_settings.reauthorize_interval = 0.1
    mac = await Mac.connect(tunnel)
    tunnel.authorizer.tokens["good"] = Refusal("token_revoked")
    with pytest.raises(websockets.ConnectionClosed) as exc:
        while True:
            msg = await mac.recv()
            if isinstance(msg, dict) and msg["type"] == "ping":
                await mac.send({"type": "pong"})
    assert exc.value.rcvd.code == 4401


async def test_reauthorization_keeps_the_mac_when_luna_service_is_down(tunnel, tunnel_settings):
    tunnel_settings.ping_interval = 0.05
    tunnel_settings.reauthorize_interval = 0.1
    mac = await Mac.connect(tunnel)
    tunnel.authorizer.tokens["good"] = Refusal("authorize_unavailable", retry=True)
    for _ in range(6):
        msg = await mac.recv()
        assert msg == {"type": "ping"}
        await mac.send({"type": "pong"})
    assert AGENT in tunnel.app.state.devices
    await mac.close()


async def test_silent_mac_is_dropped(tunnel, tunnel_settings):
    tunnel_settings.ping_interval = 0.05
    mac = await Mac.connect(tunnel)
    with pytest.raises(websockets.ConnectionClosed) as exc:
        while True:
            await mac.recv()  # never answers a ping
    assert exc.value.rcvd.code == 4408


async def test_disconnect_endpoint(tunnel):
    mac = await Mac.connect(tunnel)
    async with tunnel.client() as c:
        assert (await c.post(f"/devices/{AGENT}/disconnect")).json() == {"disconnected": True}
        assert (await c.post(f"/devices/{AGENT}/disconnect")).json() == {"disconnected": False}
    assert await _until_closed(mac) == 4401


async def test_events_reach_luna_service(tunnel):
    mac = await Mac.connect(tunnel)
    await mac.send({"type": "event", "luna": "home", "client_id": "c1", "event": "approved"})
    await mac.send({"type": "event", "luna": "home", "event": "approved"})  # incomplete: dropped
    await mac.send({"type": "something_new"})  # unknown: ignored
    await asyncio.sleep(0.1)
    assert tunnel.authorizer.events == [(AGENT, {"luna": "home", "client_id": "c1", "event": "approved"})]
    assert AGENT in tunnel.app.state.devices
    await mac.close()


# ── requests ─────────────────────────────────────────────────────────────────

async def test_service_secret_is_required(tunnel):
    await Mac.connect(tunnel)
    async with httpx.AsyncClient(base_url=tunnel.http) as c:
        assert (await c.get(f"/t/{AGENT}/home/x")).status_code == 401
        assert (await c.get(f"/t/{AGENT}/home/x", headers={"authorization": "Bearer wrong"})).status_code == 401
        assert (await c.post("/devices", json={"agent_ids": []})).status_code == 401
        assert (await c.get("/healthz")).status_code == 200


async def test_offline_device(tunnel):
    async with tunnel.client() as c:
        r = await c.get(f"/t/{AGENT}/home/api/x")
    assert r.status_code == 503 and r.json()["detail"]["code"] == "device_offline"


async def test_request_and_response(tunnel):
    mac = await Mac.connect(tunnel)
    async with tunnel.client() as c:
        task = asyncio.create_task(c.post(
            f"/t/{AGENT}/home/api/chat?x=1&y=two", content=b"payload",
            headers={"x-luna-viewer": viewer(user_id="u1", email="a@b.c", client_id="c1"),
                     "cookie": "luna_session=secret", "x-luna-session": "secret",
                     "x-luna-proxy-secret": "secret", "x-luna-user": "evil@x.y",
                     "x-custom": "kept", "content-type": "application/json"}))
        opened, body = await mac.recv_request()
        assert opened["luna"] == "home" and opened["method"] == "POST"
        assert opened["path"] == "/api/chat" and opened["query"] == "x=1&y=two"
        assert opened["viewer"] == {"user_id": "u1", "email": "a@b.c", "client_id": "c1"}
        assert body == b"payload"
        names = {k.lower(): v for k, v in opened["headers"]}
        assert names["x-custom"] == "kept" and names["content-type"] == "application/json"
        for gone in ("authorization", "cookie", "x-luna-session", "x-luna-proxy-secret",
                     "x-luna-user", "x-luna-viewer", "host"):
            assert gone not in names
        assert "secret" not in str(opened) and "service-secret" not in str(opened)
        await mac.respond(opened["stream"], status=201,
                          headers=[["content-type", "application/json"], ["x-luna", "1"],
                                   ["set-cookie", "a=1"], ["set-cookie", "b=2"],
                                   ["transfer-encoding", "chunked"]],
                          body=b'{"ok":true}')
        r = await task
    assert r.status_code == 201 and r.json() == {"ok": True}
    assert r.headers["x-luna"] == "1"
    assert r.headers.get_list("set-cookie") == ["a=1", "b=2"]
    await asyncio.sleep(0.05)
    assert tunnel.app.state.devices[AGENT].streams == {}
    await mac.close()


async def test_large_bodies_both_ways(tunnel):
    mac = await Mac.connect(tunnel)
    up, down = b"u" * 300_000, b"d" * 700_000
    async with tunnel.client() as c:
        task = asyncio.create_task(c.put(f"/t/{AGENT}/home/upload", content=up))
        opened, body = await mac.recv_request()
        assert body == up
        await mac.respond(opened["stream"], body=down)
        assert (await task).content == down
    await mac.close()


async def test_body_too_large(tunnel):
    mac = await Mac.connect(tunnel)
    async with tunnel.client() as c:
        r = await c.post(f"/t/{AGENT}/home/upload", content=b"x" * (1024 * 1024 + 1))
        assert r.status_code == 413

        async def gen():  # no content-length: caught while streaming
            for _ in range(5):
                yield b"y" * 300_000
        r = await c.post(f"/t/{AGENT}/home/upload", content=gen())
        assert r.status_code == 413
    await mac.close()


async def test_streamed_response_arrives_as_it_is_sent(tunnel):
    mac = await Mac.connect(tunnel)
    async with tunnel.client() as c:
        req = c.build_request("GET", f"/t/{AGENT}/home/api/stream", headers={"accept": "text/event-stream"})
        task = asyncio.create_task(c.send(req, stream=True))
        opened, _ = await mac.recv_request()
        sid = opened["stream"]
        await mac.send({"type": "head", "stream": sid, "status": 200,
                        "headers": [["content-type", "text/event-stream"]]})
        r = await task
        it = r.aiter_bytes()
        await mac.frame(frames.BODY, sid, b"data: one\n\n")
        assert await asyncio.wait_for(it.__anext__(), 2) == b"data: one\n\n"
        await mac.frame(frames.BODY, sid, b"data: two\n\n")
        assert await asyncio.wait_for(it.__anext__(), 2) == b"data: two\n\n"
        await mac.frame(frames.END, sid)
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(it.__anext__(), 2)
        assert r.headers["content-type"].startswith("text/event-stream")
        await r.aclose()
    await mac.close()


async def test_client_leaving_a_stream_resets_it_on_the_mac(tunnel):
    mac = await Mac.connect(tunnel)
    async with tunnel.client() as c:
        task = asyncio.create_task(c.send(c.build_request("GET", f"/t/{AGENT}/home/api/stream"), stream=True))
        opened, _ = await mac.recv_request()
        sid = opened["stream"]
        await mac.send({"type": "head", "stream": sid, "status": 200, "headers": []})
        r = await task
        await mac.frame(frames.BODY, sid, b"data: one\n\n")
        await r.aiter_bytes().__anext__()
        await r.aclose()  # left the response without reading to the end
    msg = await mac.recv_json()
    assert msg == {"type": "reset", "stream": sid, "reason": "client_gone"}
    assert tunnel.app.state.devices[AGENT].streams == {}
    await mac.close()


@pytest.mark.parametrize("code,status", [("not_approved", 403), ("remote_off", 403),
                                         ("luna_down", 503), ("unknown_luna", 404), ("weird", 502)])
async def test_refusals_from_the_mac(tunnel, code, status):
    mac = await Mac.connect(tunnel)
    async with tunnel.client() as c:
        task = asyncio.create_task(c.get(f"/t/{AGENT}/home/x"))
        opened, _ = await mac.recv_request()
        await mac.send({"type": "refuse", "stream": opened["stream"], "code": code})
        r = await task
    assert r.status_code == status and r.json()["detail"]["code"] == code
    assert r.headers["x-luna-tunnel-error"] == code
    await mac.close()


async def test_mac_reset_and_timeout(tunnel):
    mac = await Mac.connect(tunnel)
    async with tunnel.client() as c:
        task = asyncio.create_task(c.get(f"/t/{AGENT}/home/x"))
        opened, _ = await mac.recv_request()
        await mac.send({"type": "reset", "stream": opened["stream"], "reason": "luna_down"})
        assert (await task).status_code == 502

        task = asyncio.create_task(c.get(f"/t/{AGENT}/home/slow"))
        opened, _ = await mac.recv_request()
        r = await task  # head_timeout is 2 seconds in tests
        assert r.status_code == 504
        assert (await mac.recv_json()) == {"type": "reset", "stream": opened["stream"], "reason": "head_timeout"}
    await mac.close()


async def test_mac_dying_mid_request(tunnel):
    mac = await Mac.connect(tunnel)
    async with tunnel.client() as c:
        task = asyncio.create_task(c.get(f"/t/{AGENT}/home/x"))
        await mac.recv_request()
        await mac.close()
        r = await task
    assert r.status_code == 502 and r.json()["detail"]["code"] == "stream_reset"


async def test_stream_limit(tunnel):
    mac = await Mac.connect(tunnel)
    async with tunnel.client() as c:
        tasks = [asyncio.create_task(c.get(f"/t/{AGENT}/home/{i}")) for i in range(4)]
        opened = [(await mac.recv_request())[0] for _ in range(4)]
        r = await c.get(f"/t/{AGENT}/home/extra")
        assert r.status_code == 429
        for o in opened:
            await mac.respond(o["stream"], body=o["path"].encode())
        assert sorted([(await t).text for t in tasks]) == ["/0", "/1", "/2", "/3"]
        task = asyncio.create_task(c.get(f"/t/{AGENT}/home/after"))
        o, _ = await mac.recv_request()
        await mac.respond(o["stream"], body=b"ok")
        assert (await task).text == "ok"
    await mac.close()


async def test_interleaved_streams(tunnel):
    mac = await Mac.connect(tunnel)
    async with tunnel.client() as c:
        a = asyncio.create_task(c.get(f"/t/{AGENT}/home/a"))
        oa, _ = await mac.recv_request()
        b = asyncio.create_task(c.get(f"/t/{AGENT}/two/b"))
        ob, _ = await mac.recv_request()
        assert oa["stream"] != ob["stream"] and ob["luna"] == "two"
        for o in (oa, ob):
            await mac.send({"type": "head", "stream": o["stream"], "status": 200, "headers": []})
        await mac.frame(frames.BODY, ob["stream"], b"B1")
        await mac.frame(frames.BODY, oa["stream"], b"A1")
        await mac.frame(frames.BODY, ob["stream"], b"B2")
        await mac.frame(frames.END, ob["stream"])
        await mac.frame(frames.BODY, oa["stream"], b"A2")
        await mac.frame(frames.END, oa["stream"])
        assert (await a).text == "A1A2" and (await b).text == "B1B2"
    await mac.close()


async def test_bad_frame_ends_the_connection(tunnel):
    mac = await Mac.connect(tunnel)
    await mac.ws.send(b"\x09\x00\x00\x00\x01")
    assert await _until_closed(mac) == 4400


# ── websockets ───────────────────────────────────────────────────────────────

async def test_websocket_both_ways(tunnel):
    mac = await Mac.connect(tunnel)
    connecting = asyncio.create_task(_wsc(
        f"{tunnel.ws}/t/{AGENT}/home/api/ws?room=1", subprotocols=["luna.v1"],
        additional_headers={**tunnel.auth, "x-luna-viewer": viewer(client_id="c1")}))
    opened = await mac.recv_json()
    assert opened["type"] == "ws_open" and opened["path"] == "/api/ws" and opened["query"] == "room=1"
    assert opened["subprotocols"] == ["luna.v1"] and opened["viewer"] == {"client_id": "c1"}
    assert "authorization" not in {k.lower() for k, _ in opened["headers"]}
    sid = opened["stream"]
    await mac.send({"type": "ws_accept", "stream": sid, "subprotocol": "luna.v1"})
    ws = await connecting
    assert ws.subprotocol == "luna.v1"

    await ws.send("hello")
    assert await mac.recv() == (frames.WS_TEXT, sid, b"hello")
    await ws.send(b"\x00\x01")
    assert await mac.recv() == (frames.WS_BIN, sid, b"\x00\x01")
    await mac.frame(frames.WS_TEXT, sid, "héllo".encode())
    assert await ws.recv() == "héllo"
    await mac.frame(frames.WS_BIN, sid, b"\x02")
    assert await ws.recv() == b"\x02"

    await ws.close(code=1000)
    closed = await mac.recv_json()
    assert closed["type"] == "ws_close" and closed["stream"] == sid
    await asyncio.sleep(0.05)
    assert tunnel.app.state.devices[AGENT].streams == {}
    await mac.close()


async def test_websocket_closed_by_the_mac_and_refused(tunnel):
    mac = await Mac.connect(tunnel)
    connecting = asyncio.create_task(_wsc(f"{tunnel.ws}/t/{AGENT}/home/ws",
                                                        additional_headers=tunnel.auth))
    opened = await mac.recv_json()
    await mac.send({"type": "ws_accept", "stream": opened["stream"]})
    ws = await connecting
    await mac.send({"type": "ws_close", "stream": opened["stream"], "code": 4001})
    with pytest.raises(websockets.ConnectionClosed) as exc:
        await ws.recv()
    assert exc.value.rcvd.code == 4001

    connecting = asyncio.create_task(_wsc(f"{tunnel.ws}/t/{AGENT}/home/ws",
                                                        additional_headers=tunnel.auth))
    opened = await mac.recv_json()
    while opened["type"] != "ws_open":
        opened = await mac.recv_json()
    await mac.send({"type": "refuse", "stream": opened["stream"], "code": "not_approved"})
    with pytest.raises(websockets.InvalidStatus):
        await connecting
    await mac.close()


async def test_websocket_needs_the_secret_and_a_device(tunnel):
    with pytest.raises(websockets.InvalidStatus):
        await websockets.connect(f"{tunnel.ws}/t/{AGENT}/home/ws")
    with pytest.raises(websockets.InvalidStatus):
        await websockets.connect(f"{tunnel.ws}/t/{AGENT}/home/ws", additional_headers=tunnel.auth)
