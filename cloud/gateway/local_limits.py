"""Request limits for local agents: per device, in this process's memory.

A local agent (a Luna on a user's Mac) holds a gateway token its owner can
read and use from a script. The gateway therefore bounds what one device may
ask of it:

- a token bucket for the sustained request rate (``rate_limit_per_minute``,
  ``rate_limit_burst`` of the local-agent policy);
- a count of proxied requests that are still open
  (``max_concurrent_requests``);
- a second, fixed bucket for the device's own ``/api/agent/local/*`` routes
  and for what it asks of ``/api/agent/gateway/*``.

Everything is keyed by the agent id, so all tokens of a device share one
allowance. Nothing is stored: with N workers the effective ceiling is up to N
times the setting, and a restart starts every device with a full bucket.

The proxy and ``/api/agent/gateway/*`` never come here for a hosted agent.
The ``/api/agent/local/*`` routes count the agent a presented token belongs
to before they know its kind; a hosted agent's token is refused there anyway.

Every function is synchronous and never awaits, so within one event loop a
check and the change that follows it cannot be interleaved.
"""

from __future__ import annotations

import itertools
import math
import time
import uuid
from dataclasses import dataclass
from typing import Hashable

_monotonic = time.monotonic  # one place for tests to move the clock

# Why a request was refused; the proxy sends these as ``error.code``.
RATE_LIMIT = "local_rate_limit"
CONCURRENCY_LIMIT = "local_concurrency_limit"

# The four /api/agent/local/* routes: sustained rate and bucket size per device.
DEVICE_ROUTES_PER_MINUTE = 60
DEVICE_ROUTES_BURST = 20

# A slot nobody released (a response that was built and never sent, a bug) is
# forgotten after this long, so a leak cannot lock a device out for the life
# of the process. No proxied request is expected to stay open this long.
SLOT_MAX_AGE_SECONDS = 1800.0

_PRUNE_EVERY_SECONDS = 60.0


@dataclass
class _Bucket:
    tokens: float
    updated: float
    per_minute: int
    burst: int

    def level(self, now: float) -> float:
        """Tokens available at ``now``, without changing anything."""
        elapsed = max(0.0, now - self.updated)
        return min(float(self.burst), self.tokens + elapsed * self.per_minute / 60.0)


@dataclass(frozen=True)
class Refused:
    """A request over a limit. ``retry_after`` is whole seconds, at least 1."""

    code: str
    retry_after: int


class Slot:
    """One open proxied request of a device. ``release`` gives the place back
    and may be called any number of times, from any path; only the first call
    counts."""

    __slots__ = ("_agent_id", "_serial", "_released")

    def __init__(self, agent_id: uuid.UUID, serial: int) -> None:
        self._agent_id = agent_id
        self._serial = serial
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        held = _open.get(self._agent_id)
        if held is not None:
            held.pop(self._serial, None)
            if not held:
                del _open[self._agent_id]


_proxy_buckets: dict[Hashable, _Bucket] = {}
_device_buckets: dict[Hashable, _Bucket] = {}
# agent id → {slot serial: when it was taken}
_open: dict[uuid.UUID, dict[int, float]] = {}
_serials = itertools.count(1)
_last_prune = 0.0


def _take(buckets: dict[Hashable, _Bucket], key: Hashable, now: float,
          per_minute: int, burst: int) -> float:
    """Take one token. Returns 0.0 when taken, else the seconds until one is
    there. A device seen for the first time has a full bucket. The settings
    in force are the ones of this call, so a policy change applies at once."""
    bucket = buckets.get(key)
    if bucket is None:
        bucket = buckets[key] = _Bucket(float(burst), now, per_minute, burst)
    else:
        bucket.per_minute, bucket.burst = per_minute, burst
        bucket.tokens = bucket.level(now)
        bucket.updated = now
    if bucket.tokens >= 1.0:
        bucket.tokens -= 1.0
        return 0.0
    return (1.0 - bucket.tokens) * 60.0 / per_minute


def _drop_stale_slots(held: dict[int, float], now: float) -> None:
    for serial in [s for s, at in held.items() if now - at > SLOT_MAX_AGE_SECONDS]:
        del held[serial]


def _prune(now: float) -> None:
    """Forget idle devices: a bucket that is full again says nothing a new
    one would not, and a device with no open request needs no entry."""
    global _last_prune
    if now - _last_prune < _PRUNE_EVERY_SECONDS:
        return
    _last_prune = now
    for buckets in (_proxy_buckets, _device_buckets):
        for key in [k for k, b in buckets.items() if b.level(now) >= b.burst]:
            del buckets[key]
    for agent_id in list(_open):
        held = _open[agent_id]
        _drop_stale_slots(held, now)
        if not held:
            del _open[agent_id]


def acquire(agent_id: uuid.UUID, *, per_minute: int, burst: int,
            max_concurrent: int) -> Slot | Refused:
    """Admit one proxied request of a device, or say why not.

    The open-request count is checked first and costs nothing; a request it
    refuses takes no token from the bucket. A request the bucket refuses
    takes no slot. Whoever gets a ``Slot`` must release it on every path."""
    now = _monotonic()
    _prune(now)
    held = _open.get(agent_id)
    if held:
        _drop_stale_slots(held, now)
        if len(held) >= max_concurrent:
            return Refused(CONCURRENCY_LIMIT, 1)
    wait = _take(_proxy_buckets, agent_id, now, per_minute, burst)
    if wait > 0.0:
        return Refused(RATE_LIMIT, max(1, math.ceil(wait)))
    serial = next(_serials)
    _open.setdefault(agent_id, {})[serial] = now
    return Slot(agent_id, serial)


def check_device_routes(agent_id: uuid.UUID) -> int | None:
    """One request to the device's own routes (status, config, rotate,
    unlink). None when it may go on, else the whole seconds to wait. This
    bucket is separate from the proxy's and has no open-request count."""
    now = _monotonic()
    _prune(now)
    wait = _take(_device_buckets, agent_id, now, DEVICE_ROUTES_PER_MINUTE, DEVICE_ROUTES_BURST)
    if wait > 0.0:
        return max(1, math.ceil(wait))
    return None


def in_flight(agent_id: uuid.UUID) -> int:
    """How many proxied requests of the device are open in this process."""
    return len(_open.get(agent_id, ()))


def tracked() -> int:
    """How many entries this module holds (buckets and devices with an open
    request); for tests of the pruning."""
    return len(_proxy_buckets) + len(_device_buckets) + len(_open)


def reset() -> None:
    """Forget everything (tests)."""
    global _last_prune
    _proxy_buckets.clear()
    _device_buckets.clear()
    _open.clear()
    _last_prune = 0.0
