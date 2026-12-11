"""Binary frames of the tunnel: 1 byte kind, 4 bytes stream id (big endian), payload.

Text websocket frames are JSON control messages and are not handled here.
"""

from __future__ import annotations

import struct

BODY = 1  # request body (tunnel → Mac) or response body (Mac → tunnel)
END = 2  # end of that body
WS_TEXT = 3  # one websocket text message, UTF-8
WS_BIN = 4  # one websocket binary message

KINDS = frozenset({BODY, END, WS_TEXT, WS_BIN})
MAX_CHUNK = 64 * 1024
_HEAD = struct.Struct(">BI")


class FrameError(ValueError):
    pass


def encode(kind: int, stream: int, payload: bytes = b"") -> bytes:
    if kind not in KINDS:
        raise FrameError(f"unknown frame kind {kind}")
    if not 0 < stream <= 0xFFFFFFFF:
        raise FrameError("stream id out of range")
    return _HEAD.pack(kind, stream) + payload


def decode(data: bytes) -> tuple[int, int, bytes]:
    if len(data) < _HEAD.size:
        raise FrameError("frame too short")
    kind, stream = _HEAD.unpack_from(data)
    if kind not in KINDS:
        raise FrameError(f"unknown frame kind {kind}")
    if stream == 0:
        raise FrameError("stream id 0")
    return kind, stream, data[_HEAD.size:]


def chunks(data: bytes, size: int = MAX_CHUNK):
    for i in range(0, len(data), size):
        yield data[i:i + size]
