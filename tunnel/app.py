"""luna-tunnel (plan 085).

A Mac's Luna.app keeps one websocket open here (``/connect``). luna-service
forwards a signed-in person's request for a Luna on that Mac to ``/t/…`` and
this process sends it down the Mac's websocket and streams the answer back.

One process, one worker: every tunnel lives in this process's memory. Nothing
is stored, and no header value or body is ever logged.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import json
import logging
import time
from dataclasses import dataclass, field

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse

from tunnel import frames
from tunnel.authorizer import Authorizer, Grant, HttpAuthorizer, Refusal
from tunnel.settings import Settings

log = logging.getLogger("tunnel")

PROTOCOL = 1

# Close codes of the Mac's websocket.
CLOSE_TOKEN = 4401  # the device token is dead: sign in again
CLOSE_NOT_ALLOWED = 4403  # feature off, or not allowed for this account
CLOSE_REPLACED = 4409  # a newer connection of the same device took over
CLOSE_PROTOCOL = 4400  # the Mac broke the protocol
CLOSE_TIMEOUT = 4408  # no hello, or no pong
CLOSE_UNAVAILABLE = 4503  # luna-service could not be asked; try again

_TOKEN_CODES = {"token_missing", "token_unknown", "token_revoked", "token_expired", "agent_unlinked"}

# What a Mac's ``refuse`` becomes for the caller.
_REFUSE_STATUS = {"not_approved": 403, "remote_off": 403, "luna_down": 503, "unknown_luna": 404}

# Never forwarded to the Mac: this hop's own, and anything that authenticates
# a person or a service to luna-service or to this service.
_DROP_REQUEST = {
    "host", "authorization", "cookie", "x-luna-viewer", "x-luna-session", "x-luna-client",
    "x-luna-proxy-secret", "x-luna-user", "connection", "keep-alive", "transfer-encoding",
    "upgrade", "proxy-authorization", "te", "trailer", "content-length",
    "sec-websocket-key", "sec-websocket-version", "sec-websocket-extensions", "sec-websocket-accept",
}
_DROP_RESPONSE = {"connection", "keep-alive", "transfer-encoding", "content-length", "upgrade",
                  "proxy-authenticate", "te", "trailer"}


@dataclass
class Stream:
    id: int
    queue: asyncio.Queue
    opened_at: float = field(default_factory=time.monotonic)


class Device:
    def __init__(self, grant: Grant, ws: WebSocket, settings: Settings):
        self.agent_id = grant.agent_id
        self.account_id = grant.account_id
        self.max_streams = min(grant.max_streams or settings.max_streams, settings.max_streams)
        self.ws = ws
        self.settings = settings
        self.lunas: list[dict] = []
        self.app_version = ""
        self.streams: dict[int, Stream] = {}
        self.last_pong = time.monotonic()
        self.connected_at = time.time()
        self.closed = False
        self._next = 0
        self._send_lock = asyncio.Lock()

    def open_stream(self) -> Stream:
        for _ in range(0xFFFF):
            self._next = self._next % 0xFFFFFFFF + 1
            if self._next not in self.streams:
                break
        stream = Stream(self._next, asyncio.Queue(maxsize=self.settings.queue_size))
        self.streams[stream.id] = stream
        return stream

    def drop_stream(self, stream: Stream) -> None:
        self.streams.pop(stream.id, None)

    async def send_json(self, message: dict) -> None:
        async with self._send_lock:
            await self.ws.send_text(json.dumps(message, separators=(",", ":")))

    async def send_frame(self, kind: int, stream: int, payload: bytes = b"") -> None:
        async with self._send_lock:
            await self.ws.send_bytes(frames.encode(kind, stream, payload))

    async def deliver(self, stream_id: int, event: tuple) -> None:
        """Hand an event from the Mac to the request waiting for it. A reader
        that stays full for too long loses its stream, not the whole device."""
        stream = self.streams.get(stream_id)
        if stream is None:
            return
        try:
            await asyncio.wait_for(stream.queue.put(event), self.settings.queue_put_timeout)
        except asyncio.TimeoutError:
            self.drop_stream(stream)
            await self._safe_reset(stream_id, "slow_reader")

    async def _safe_reset(self, stream_id: int, reason: str) -> None:
        try:
            await self.send_json({"type": "reset", "stream": stream_id, "reason": reason})
        except Exception:  # noqa: BLE001 - the device is going away
            pass

    def fail_all(self, reason: str) -> None:
        self.closed = True
        for stream in list(self.streams.values()):
            try:
                stream.queue.put_nowait(("reset", reason))
            except asyncio.QueueFull:
                # Make room: the waiting request must learn the device is gone.
                try:
                    stream.queue.get_nowait()
                    stream.queue.put_nowait(("reset", reason))
                except Exception:  # noqa: BLE001
                    pass
        self.streams.clear()


def _clean_lunas(raw) -> list[dict]:
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    seen: set[str] = set()
    for item in raw[:50]:
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        if not isinstance(key, str) or not (0 < len(key) <= 64) or key in seen:
            continue
        seen.add(key)
        name = item.get("name")
        out.append({
            "key": key,
            "name": name[:80] if isinstance(name, str) and name else key,
            "remote": item.get("remote") is True,
            "port_ok": item.get("port_ok") is not False,
        })
    return out


def _headers_list(raw) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if isinstance(raw, dict):
        raw = list(raw.items())
    if not isinstance(raw, list):
        return out
    for pair in raw:
        if (isinstance(pair, (list, tuple)) and len(pair) == 2
                and isinstance(pair[0], str) and isinstance(pair[1], str)):
            name = pair[0].lower()
            if name not in _DROP_RESPONSE:
                out.append((name, pair[1]))
    return out


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"detail": {"code": code, "message": message}}, status_code=status,
                        headers={"cache-control": "no-store", "x-luna-tunnel-error": code})


def create_app(settings: Settings | None = None, authorizer: Authorizer | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    authorizer = authorizer or HttpAuthorizer(settings.luna_service_url, settings.callback_secret)
    app = FastAPI(title="luna-tunnel", docs_url=None, redoc_url=None, openapi_url=None)
    devices: dict[str, Device] = {}
    app.state.devices = devices
    app.state.settings = settings

    # ── luna-service side ────────────────────────────────────────────────────

    def _service_ok(header: str | None) -> bool:
        if not settings.service_secret or not header:
            return False
        scheme, _, value = header.partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(value.strip(), settings.service_secret)

    def _require_service(request: Request) -> None:
        if not _service_ok(request.headers.get("authorization")):
            raise HTTPException(401, "Unauthorized")

    def _viewer(raw: str | None) -> dict:
        if not raw:
            return {}
        try:
            data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        except (ValueError, binascii.Error):
            return {}
        return data if isinstance(data, dict) else {}

    def _forward_headers(headers) -> list[list[str]]:
        return [[k, v] for k, v in headers.items() if k.lower() not in _DROP_REQUEST]

    def _device(agent_id: str) -> Device | None:
        device = devices.get(agent_id)
        return device if device is not None and not device.closed else None

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "devices": len(devices)}

    @app.post("/devices")
    async def device_status(request: Request):
        _require_service(request)
        try:
            body = await request.json()
            ids = [str(i) for i in body.get("agent_ids", [])][:500]
        except Exception:  # noqa: BLE001
            raise HTTPException(400, "Bad request")
        out = {}
        for agent_id in ids:
            device = _device(agent_id)
            out[agent_id] = (
                {"online": True, "lunas": device.lunas, "app_version": device.app_version,
                 "connected_at": device.connected_at}
                if device else {"online": False, "lunas": []}
            )
        return {"devices": out}

    @app.post("/devices/{agent_id}/disconnect")
    async def device_disconnect(request: Request, agent_id: str):
        """luna-service cut this Mac off (unlink, revoke, switch off): do not
        wait for the next re-authorization."""
        _require_service(request)
        device = _device(agent_id)
        if device is None:
            return {"disconnected": False}
        await _close(device, CLOSE_TOKEN, "revoked")
        return {"disconnected": True}

    @app.api_route("/t/{agent_id}/{luna_key}/{path:path}",
                   methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    async def forward(request: Request, agent_id: str, luna_key: str, path: str = ""):
        _require_service(request)
        device = _device(agent_id)
        if device is None:
            return _error(503, "device_offline", "This Mac is offline or Luna is closed.")
        if len(device.streams) >= device.max_streams:
            return _error(429, "too_many_streams", "Too many open requests for this Mac.")
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > settings.max_body_bytes:
            return _error(413, "body_too_large", "The request is too large.")

        stream = device.open_stream()
        handed_over = False
        try:
            await device.send_json({
                "type": "open", "stream": stream.id, "luna": luna_key, "method": request.method,
                "path": "/" + path, "query": request.url.query,
                "headers": _forward_headers(request.headers),
                "viewer": _viewer(request.headers.get("x-luna-viewer")),
            })
            sent = 0
            async for chunk in request.stream():
                if not chunk:
                    continue
                sent += len(chunk)
                if sent > settings.max_body_bytes:
                    await device._safe_reset(stream.id, "body_too_large")
                    return _error(413, "body_too_large", "The request is too large.")
                for part in frames.chunks(chunk):
                    await device.send_frame(frames.BODY, stream.id, part)
            await device.send_frame(frames.END, stream.id)

            try:
                event = await asyncio.wait_for(stream.queue.get(), settings.head_timeout)
            except asyncio.TimeoutError:
                await device._safe_reset(stream.id, "head_timeout")
                return _error(504, "luna_timeout", "Luna on the Mac did not answer in time.")

            kind = event[0]
            if kind == "refuse":
                code = event[1]
                return _error(_REFUSE_STATUS.get(code, 502), code, "The Mac refused this request.")
            if kind == "reset":
                return _error(502, "stream_reset", "The connection to the Mac was lost.")
            if kind != "head":
                await device._safe_reset(stream.id, "protocol")
                return _error(502, "protocol", "Unexpected answer from the Mac.")

            _, status_code, headers = event

            async def body():
                finished = False
                try:
                    while True:
                        try:
                            ev = await asyncio.wait_for(stream.queue.get(), settings.stream_idle_timeout)
                        except asyncio.TimeoutError:
                            return
                        if ev[0] == "body":
                            yield ev[1]
                        elif ev[0] == "end":
                            finished = True
                            return
                        else:  # reset, or anything unexpected: stop here
                            finished = ev[0] == "reset"
                            return
                finally:
                    device.drop_stream(stream)
                    if not finished and not device.closed:
                        # The caller went away, or we gave up: tell the Mac.
                        await device._safe_reset(stream.id, "client_gone")

            response = StreamingResponse(body(), status_code=status_code)
            response.raw_headers = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers]
            handed_over = True
            return response
        except (RuntimeError, WebSocketDisconnect, OSError):
            # The Mac's websocket died under us.
            return _error(503, "device_offline", "This Mac is offline or Luna is closed.")
        except asyncio.CancelledError:
            await device._safe_reset(stream.id, "client_gone")
            raise
        finally:
            if not handed_over:
                device.drop_stream(stream)

    @app.websocket("/t/{agent_id}/{luna_key}/{path:path}")
    async def forward_ws(websocket: WebSocket, agent_id: str, luna_key: str, path: str = ""):
        if not _service_ok(websocket.headers.get("authorization")):
            await websocket.close(code=4401)
            return
        device = _device(agent_id)
        if device is None:
            await websocket.close(code=4503)
            return
        if len(device.streams) >= device.max_streams:
            await websocket.close(code=4429)
            return
        stream = device.open_stream()
        try:
            await device.send_json({
                "type": "ws_open", "stream": stream.id, "luna": luna_key, "path": "/" + path,
                "query": websocket.url.query, "headers": _forward_headers(websocket.headers),
                "subprotocols": list(websocket.scope.get("subprotocols") or []),
                "viewer": _viewer(websocket.headers.get("x-luna-viewer")),
            })
            try:
                event = await asyncio.wait_for(stream.queue.get(), settings.head_timeout)
            except asyncio.TimeoutError:
                await device._safe_reset(stream.id, "head_timeout")
                await websocket.close(code=4504)
                return
            if event[0] != "ws_accept":
                code = {"not_approved": 4403, "remote_off": 4403, "unknown_luna": 4404}.get(
                    event[1] if event[0] == "refuse" else "", 4502)
                await websocket.close(code=code)
                return
            await websocket.accept(subprotocol=event[1] or None)

            async def down():  # Mac → caller
                while True:
                    ev = await stream.queue.get()
                    if ev[0] == "ws_text":
                        await websocket.send_text(ev[1])
                    elif ev[0] == "ws_bin":
                        await websocket.send_bytes(ev[1])
                    elif ev[0] == "ws_close":
                        await websocket.close(code=ev[1])
                        return
                    else:
                        await websocket.close(code=1011)
                        return

            async def up():  # caller → Mac
                while True:
                    msg = await websocket.receive()
                    if msg["type"] == "websocket.disconnect":
                        await device.send_json({"type": "ws_close", "stream": stream.id,
                                                "code": msg.get("code") or 1000})
                        return
                    if msg.get("text") is not None:
                        await device.send_frame(frames.WS_TEXT, stream.id, msg["text"].encode())
                    elif msg.get("bytes") is not None:
                        await device.send_frame(frames.WS_BIN, stream.id, msg["bytes"])

            tasks = [asyncio.create_task(down()), asyncio.create_task(up())]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in done:
                task.exception()  # retrieved, so nothing is logged as never-retrieved
            if tasks[0] in done and not device.closed:
                pass  # the Mac closed it; nothing more to tell it
        except (RuntimeError, WebSocketDisconnect, OSError):
            pass
        finally:
            device.drop_stream(stream)
            if not device.closed:
                await device._safe_reset(stream.id, "client_gone")
            try:
                await websocket.close(code=1001)
            except Exception:  # noqa: BLE001 - already closed
                pass

    # ── Mac side ─────────────────────────────────────────────────────────────

    async def _bye(ws: WebSocket, code: int, reason: str = "") -> None:
        """Close a Mac's accepted connection, saying why in a message first: a
        proxy in front of the tunnel may drop the websocket's close code."""
        try:
            await ws.send_text(json.dumps({"type": "bye", "code": code, "reason": reason[:100]}))
        except Exception:  # noqa: BLE001 - already closed
            pass
        try:
            await ws.close(code=code, reason=reason[:100])
        except Exception:  # noqa: BLE001 - already closed
            pass

    async def _close(device: Device, code: int, reason: str) -> None:
        if devices.get(device.agent_id) is device:
            del devices[device.agent_id]
        device.fail_all(reason)
        await _bye(device.ws, code, reason)

    def _close_code(refusal: Refusal) -> int:
        if refusal.retry:
            return CLOSE_UNAVAILABLE
        return CLOSE_TOKEN if refusal.code in _TOKEN_CODES else CLOSE_NOT_ALLOWED

    async def _keepalive(device: Device, token: str) -> None:
        next_auth = time.monotonic() + settings.reauthorize_interval
        while not device.closed:
            await asyncio.sleep(settings.ping_interval)
            if device.closed:
                return
            if time.monotonic() - device.last_pong > settings.ping_interval * 2.5:
                await _close(device, CLOSE_TIMEOUT, "ping_timeout")
                return
            try:
                await device.send_json({"type": "ping"})
            except Exception:  # noqa: BLE001
                await _close(device, CLOSE_TIMEOUT, "send_failed")
                return
            if time.monotonic() >= next_auth:
                next_auth = time.monotonic() + settings.reauthorize_interval
                result = await authorizer.authorize(token)
                if isinstance(result, Refusal) and not result.retry:
                    await _close(device, _close_code(result), result.code)
                    return
                if isinstance(result, Grant) and result.agent_id != device.agent_id:
                    await _close(device, CLOSE_TOKEN, "token_changed_owner")
                    return

    async def _handle_text(device: Device, raw: str) -> bool:
        """One control message from the Mac. False ends the connection."""
        try:
            msg = json.loads(raw)
            kind = msg["type"]
        except (ValueError, KeyError, TypeError):
            return False
        if kind == "pong":
            device.last_pong = time.monotonic()
            return True
        if kind == "ping":
            await device.send_json({"type": "pong"})
            return True
        if kind == "hello":
            device.lunas = _clean_lunas(msg.get("lunas"))
            version = msg.get("app_version")
            device.app_version = version[:40] if isinstance(version, str) else ""
            asyncio.create_task(authorizer.hello(device.agent_id, device.lunas))
            return True
        if kind == "event":
            payload = {k: msg.get(k) for k in ("luna", "client_id", "event")
                       if isinstance(msg.get(k), str) and len(msg.get(k)) <= 80}
            if len(payload) == 3:
                asyncio.create_task(authorizer.event(device.agent_id, payload))
            return True

        if kind not in ("head", "refuse", "reset", "ws_accept", "ws_close"):
            return True  # unknown: ignored, so a newer app can talk to an older tunnel
        stream_id = msg.get("stream")
        if not isinstance(stream_id, int):
            return False
        if kind == "head":
            status_code = msg.get("status")
            if not isinstance(status_code, int) or not 100 <= status_code <= 599:
                return False
            await device.deliver(stream_id, ("head", status_code, _headers_list(msg.get("headers"))))
        elif kind == "refuse":
            await device.deliver(stream_id, ("refuse", str(msg.get("code") or "refused")[:40]))
        elif kind == "reset":
            await device.deliver(stream_id, ("reset", str(msg.get("reason") or "")[:40]))
        elif kind == "ws_accept":
            sub = msg.get("subprotocol")
            await device.deliver(stream_id, ("ws_accept", sub if isinstance(sub, str) else ""))
        elif kind == "ws_close":
            code = msg.get("code")
            await device.deliver(stream_id, ("ws_close", code if isinstance(code, int) and 1000 <= code <= 4999 else 1000))
        return True

    async def _handle_bytes(device: Device, data: bytes) -> bool:
        try:
            kind, stream_id, payload = frames.decode(data)
        except frames.FrameError:
            return False
        if kind == frames.BODY:
            await device.deliver(stream_id, ("body", payload))
        elif kind == frames.END:
            await device.deliver(stream_id, ("end",))
        elif kind == frames.WS_TEXT:
            try:
                await device.deliver(stream_id, ("ws_text", payload.decode("utf-8")))
            except UnicodeDecodeError:
                return False
        elif kind == frames.WS_BIN:
            await device.deliver(stream_id, ("ws_bin", payload))
        return True

    @app.websocket("/connect")
    async def connect(websocket: WebSocket):
        scheme, _, token = (websocket.headers.get("authorization") or "").partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            await websocket.close(code=CLOSE_TOKEN)
            return
        result = await authorizer.authorize(token)
        if isinstance(result, Refusal):
            # Accept first: a close before accept is a bare HTTP 403 and the
            # Mac could not tell "sign in again" from "try later".
            await websocket.accept()
            await _bye(websocket, _close_code(result), result.code)
            return
        await websocket.accept()
        device = Device(result, websocket, settings)

        try:
            first = await asyncio.wait_for(websocket.receive_text(), settings.hello_timeout)
            msg = json.loads(first)
            if msg.get("type") != "hello" or msg.get("protocol") != PROTOCOL:
                await _bye(websocket, CLOSE_PROTOCOL, "hello_expected")
                return
        except asyncio.TimeoutError:
            await _bye(websocket, CLOSE_TIMEOUT, "hello_timeout")
            return
        except (ValueError, KeyError, WebSocketDisconnect, RuntimeError):
            await _bye(websocket, CLOSE_PROTOCOL, "hello_expected")
            return

        old = devices.get(device.agent_id)
        if old is not None:
            await _close(old, CLOSE_REPLACED, "replaced")
        devices[device.agent_id] = device
        await _handle_text(device, first)
        await device.send_json({"type": "ready", "protocol": PROTOCOL,
                                "max_streams": device.max_streams,
                                "max_body_bytes": settings.max_body_bytes})
        log.info("device connected agent=%s lunas=%d", device.agent_id, len(device.lunas))
        keepalive = asyncio.create_task(_keepalive(device, token))
        code, reason = CLOSE_PROTOCOL, "protocol"
        try:
            while not device.closed:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    code, reason = 1000, "disconnected"
                    break
                if message.get("text") is not None:
                    ok = await _handle_text(device, message["text"])
                elif message.get("bytes") is not None:
                    ok = await _handle_bytes(device, message["bytes"])
                else:
                    ok = True
                if not ok:
                    break
        except (WebSocketDisconnect, RuntimeError, OSError):
            code, reason = 1000, "disconnected"
        finally:
            keepalive.cancel()
            if not device.closed:
                await _close(device, code, reason)
            log.info("device gone agent=%s reason=%s", device.agent_id, reason)

    return app
