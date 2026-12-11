from __future__ import annotations

import os
from dataclasses import dataclass


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass
class Settings:
    # luna-service → tunnel (forwarded requests, device status).
    service_secret: str = ""
    # tunnel → luna-service (authorize, hello, event).
    callback_secret: str = ""
    luna_service_url: str = "http://localhost:8100"
    max_streams: int = 32
    max_body_bytes: int = 25 * 1024 * 1024
    head_timeout: float = 120.0
    stream_idle_timeout: float = 30 * 60.0
    queue_put_timeout: float = 30.0
    hello_timeout: float = 10.0
    ping_interval: float = 25.0
    reauthorize_interval: float = 60.0
    queue_size: int = 64

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            service_secret=os.environ.get("TUNNEL_SERVICE_SECRET", ""),
            callback_secret=os.environ.get("TUNNEL_CALLBACK_SECRET", ""),
            luna_service_url=os.environ.get("TUNNEL_LUNA_SERVICE_URL", "http://localhost:8100").rstrip("/"),
            max_streams=_int("TUNNEL_MAX_STREAMS", 32),
            max_body_bytes=_int("TUNNEL_MAX_BODY_BYTES", 25 * 1024 * 1024),
        )
