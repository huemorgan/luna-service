"""The per-device request limiter of local agents: bucket, open-request
count, release, pruning. Pure in-memory code, no database and no app."""

from __future__ import annotations

import uuid

import pytest

from cloud.gateway import local_limits
from cloud.gateway.local_limits import Refused, Slot

A = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
B = uuid.UUID("00000000-0000-0000-0000-0000000000b2")


class Clock:
    def __init__(self, at: float = 1000.0) -> None:
        self.at = at

    def __call__(self) -> float:
        return self.at

    def advance(self, seconds: float) -> None:
        self.at += seconds


@pytest.fixture
def clock(monkeypatch):
    local_limits.reset()
    c = Clock()
    monkeypatch.setattr(local_limits, "_monotonic", c)
    yield c
    local_limits.reset()


def _acquire(agent=A, *, per_minute=60, burst=3, max_concurrent=100):
    return local_limits.acquire(
        agent, per_minute=per_minute, burst=burst, max_concurrent=max_concurrent,
    )


def _burn(n, agent=A, **kw):
    """Take and give back ``n`` slots: only the bucket is spent."""
    for _ in range(n):
        slot = _acquire(agent, **kw)
        assert isinstance(slot, Slot)
        slot.release()


# ── The bucket ────────────────────────────────────────────────────────────────

def test_a_new_device_has_a_full_bucket_and_then_is_refused(clock):
    _burn(3)
    refused = _acquire()
    assert refused == Refused(local_limits.RATE_LIMIT, 1)
    assert local_limits.in_flight(A) == 0  # a refused request holds no slot


def test_the_bucket_refills_at_the_sustained_rate(clock):
    _burn(3)                       # 60 per minute: one token a second
    clock.advance(0.5)
    assert isinstance(_acquire(), Refused)
    clock.advance(0.5)
    _burn(1)
    assert isinstance(_acquire(), Refused)
    clock.advance(2.0)
    _burn(2)
    assert isinstance(_acquire(), Refused)


def test_the_bucket_never_holds_more_than_the_burst(clock):
    _burn(3)
    clock.advance(3600)
    _burn(3)
    assert isinstance(_acquire(), Refused)


def test_retry_after_is_whole_seconds_until_one_token_and_at_least_one(clock):
    _burn(2, per_minute=6, burst=2)          # one token every 10 s
    assert _acquire(per_minute=6, burst=2) == Refused(local_limits.RATE_LIMIT, 10)
    clock.advance(3.5)
    assert _acquire(per_minute=6, burst=2) == Refused(local_limits.RATE_LIMIT, 7)
    clock.advance(6.4)
    assert _acquire(per_minute=6, burst=2) == Refused(local_limits.RATE_LIMIT, 1)
    _burn(1, agent=B, per_minute=6000, burst=1)
    assert _acquire(B, per_minute=6000, burst=1).retry_after == 1   # 10 ms, rounded up


def test_a_refused_request_costs_nothing(clock):
    _burn(3)
    for _ in range(50):
        assert isinstance(_acquire(), Refused)
    clock.advance(1.0)
    _burn(1)                       # the token that came in is still there


def test_devices_do_not_share_a_bucket(clock):
    _burn(3, agent=A)
    assert isinstance(_acquire(A), Refused)
    _burn(3, agent=B)


def test_a_policy_change_applies_to_the_next_request(clock):
    _burn(3)
    assert isinstance(_acquire(), Refused)
    # A larger bucket does not hand out the difference at once …
    assert isinstance(_acquire(burst=10), Refused)
    # … a faster rate refills faster from now on …
    clock.advance(0.1)
    _burn(1, per_minute=600, burst=10)
    # … and a smaller bucket cuts what was saved up.
    clock.advance(3600)
    _burn(2, burst=2)
    assert isinstance(_acquire(burst=2), Refused)


# ── Open requests ─────────────────────────────────────────────────────────────

def test_open_requests_are_counted_and_capped(clock):
    slots = [_acquire(burst=50, max_concurrent=2) for _ in range(2)]
    assert all(isinstance(s, Slot) for s in slots)
    assert local_limits.in_flight(A) == 2
    assert _acquire(burst=50, max_concurrent=2) == Refused(local_limits.CONCURRENCY_LIMIT, 1)
    slots[0].release()
    assert local_limits.in_flight(A) == 1
    third = _acquire(burst=50, max_concurrent=2)
    assert isinstance(third, Slot)
    assert isinstance(_acquire(burst=50, max_concurrent=2), Refused)


def test_a_request_over_the_open_count_takes_no_token(clock):
    held = _acquire(burst=2, max_concurrent=1)
    for _ in range(20):
        assert _acquire(burst=2, max_concurrent=1).code == local_limits.CONCURRENCY_LIMIT
    held.release()
    _burn(1, burst=2, max_concurrent=1)      # the second token was never spent
    assert _acquire(burst=2, max_concurrent=1).code == local_limits.RATE_LIMIT


def test_release_counts_once_however_often_it_is_called(clock):
    first = _acquire(burst=50, max_concurrent=2)
    second = _acquire(burst=50, max_concurrent=2)
    assert not first.released
    first.release()
    first.release()
    first.release()
    assert first.released and not second.released
    assert local_limits.in_flight(A) == 1    # the second slot is still held
    second.release()
    assert local_limits.in_flight(A) == 0


def test_open_requests_of_one_device_do_not_block_another(clock):
    _acquire(A, burst=50, max_concurrent=1)
    assert isinstance(_acquire(A, burst=50, max_concurrent=1), Refused)
    assert isinstance(_acquire(B, burst=50, max_concurrent=1), Slot)


def test_a_slot_nobody_released_is_forgotten_after_its_maximum_age(clock):
    leaked = _acquire(burst=50, max_concurrent=1)
    clock.advance(local_limits.SLOT_MAX_AGE_SECONDS - 1)
    assert isinstance(_acquire(burst=50, max_concurrent=1), Refused)
    clock.advance(2)
    fresh = _acquire(burst=50, max_concurrent=1)
    assert isinstance(fresh, Slot)
    leaked.release()                         # late release of the forgotten slot
    assert local_limits.in_flight(A) == 1    # does not free the new one
    fresh.release()
    assert local_limits.in_flight(A) == 0


# ── The device routes' own bucket ─────────────────────────────────────────────

def test_device_routes_have_their_own_bucket(clock):
    for _ in range(local_limits.DEVICE_ROUTES_BURST):
        assert local_limits.check_device_routes(A) is None
    assert local_limits.check_device_routes(A) == 1
    # The proxy's bucket of the same device is untouched, and the other way round.
    _burn(3)
    assert local_limits.check_device_routes(B) is None
    clock.advance(60)
    for _ in range(local_limits.DEVICE_ROUTES_BURST):
        assert local_limits.check_device_routes(A) is None
    assert local_limits.check_device_routes(A) is not None


def test_device_routes_sustain_sixty_a_minute(clock):
    for _ in range(local_limits.DEVICE_ROUTES_BURST):
        local_limits.check_device_routes(A)
    served = 0
    for _ in range(600):                     # ten minutes, one try every second
        clock.advance(1.0)
        served += local_limits.check_device_routes(A) is None
    assert served == 600
    assert local_limits.DEVICE_ROUTES_PER_MINUTE == 60


# ── Pruning ───────────────────────────────────────────────────────────────────

def test_idle_devices_are_forgotten(clock):
    for n in range(40):
        agent = uuid.UUID(int=n + 1)
        _burn(1, agent=agent)
        local_limits.check_device_routes(agent)
    held = _acquire(B, burst=50)
    assert local_limits.tracked() == 40 + 40 + 1 + 1
    clock.advance(120)                       # every bucket is full again
    local_limits.check_device_routes(A)
    # Left: A's device bucket, and B's open request.
    assert local_limits.tracked() == 2
    assert local_limits.in_flight(B) == 1
    held.release()
    assert local_limits.tracked() == 1


def test_a_bucket_in_use_survives_pruning(clock):
    _burn(3)
    clock.advance(61)                        # prune runs; only 61 s of refill
    _burn(3)
    assert isinstance(_acquire(), Refused)
    clock.advance(0.2)
    assert isinstance(_acquire(), Refused)   # still the same, spent bucket
