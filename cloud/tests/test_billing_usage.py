"""cloud/billing/usage.py: the read helpers behind the usage page and the
local-agent status. The endpoint that was refactored onto them is covered in
test_billing_customer_api.py; this file covers what is new."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from cloud.billing import ledger, usage
from cloud.billing.models import AgentCreditLimit, AgentLimitPeriod, BillableEvent, RatedCharge
from cloud.db.models import Account, Agent, Membership

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 11, 22, 10, 30, tzinfo=timezone.utc)
DAY = datetime(2026, 11, 22, tzinfo=timezone.utc)
MONTH = datetime(2026, 11, 1, tzinfo=timezone.utc)


def call(account_id, agent_id, op: str, credits: int, at: datetime, *, attempts: int = 1) -> list:
    """One logical call as the gateway records it: an event per attempt
    (``"{operation}:{attempt}"``) and one rated charge keyed by the operation.
    ``call_id`` is deliberately a different id, as in production."""
    rows: list = [
        BillableEvent(
            source_idempotency_key=f"{op}:{n}", call_id=f"tenant-{op}", account_id=account_id,
            agent_id=agent_id, service="llm", sku="llm.test", context="agent",
            attempt_number=n, event_at=at,
        )
        for n in range(1, attempts + 1)
    ]
    rows.append(RatedCharge(logical_call_id=op, account_id=account_id, credits=credits, created_at=at))
    return rows


async def test_day_and_month_start_are_utc():
    tokyo = timezone(timedelta(hours=9))
    late = datetime(2026, 12, 1, 3, 0, tzinfo=tokyo)   # still 30 November in UTC
    assert usage.day_start(late) == datetime(2026, 11, 30, tzinfo=timezone.utc)
    assert usage.month_start(late) == MONTH
    assert usage.day_start(NOW) == DAY and usage.month_start(NOW) == MONTH
    # The same periods the ledger meters limits by.
    assert ledger._day_period(NOW)[0] == usage.day_start(NOW)
    assert ledger._month_period(NOW)[0] == usage.month_start(NOW)


async def test_charged_credits_by_agent(db_session, account, admin_user, sample_agent):
    other = Agent(account_id=account.id, creator_id=admin_user.id, name="Other",
                  slug="test-account-other", status="running")
    idle = Agent(account_id=account.id, creator_id=admin_user.id, name="Idle",
                 slug="test-account-idle", status="running")
    db_session.add_all([other, idle])
    await ledger.ensure_billing_account(db_session, account.id)
    await db_session.flush()
    db_session.add_all([
        *call(account.id, sample_agent.id, "op-1", 40, DAY + timedelta(hours=1)),
        # Two attempts are one charge, counted once.
        *call(account.id, sample_agent.id, "op-2", 25, DAY + timedelta(hours=2), attempts=2),
        *call(account.id, sample_agent.id, "op-3", 7, DAY - timedelta(hours=1)),     # yesterday
        *call(account.id, sample_agent.id, "op-4", 300, MONTH - timedelta(days=1)),  # last month
        *call(account.id, other.id, "op-5", 11, DAY + timedelta(hours=3)),
        # A charge with no event has no agent: in the account total only.
        RatedCharge(logical_call_id="op-6", account_id=account.id, credits=1000,
                    created_at=DAY + timedelta(hours=4)),
    ])
    await db_session.commit()
    ids = [sample_agent.id, other.id, idle.id]

    assert await usage.charged_credits_by_agent(db_session, ids, DAY, account_id=account.id) == {
        sample_agent.id: 65, other.id: 11,
    }
    assert await usage.charged_credits_by_agent(db_session, ids, MONTH) == {
        sample_agent.id: 72, other.id: 11,
    }
    assert await usage.charged_credits_by_agent(db_session, [other.id], MONTH) == {other.id: 11}
    assert await usage.charged_credits_by_agent(db_session, [], MONTH) == {}
    assert await usage.charged_credits_by_agent(db_session, [idle.id], MONTH) == {}

    assert await usage.account_charged_credits(db_session, account.id, DAY) == 1076
    assert await usage.account_charged_credits(db_session, account.id, MONTH) == 1083
    assert await usage.account_charged_credits(
        db_session, account.id, MONTH, DAY + timedelta(hours=2),
    ) == 47
    assert await usage.account_charged_credits(db_session, uuid.uuid4(), MONTH) == 0


async def test_charged_credits_by_agent_never_crosses_accounts(
    db_session, account, admin_user, regular_user, sample_agent,
):
    """An event of another account that carries the same operation id cannot
    attribute this account's charge to that account's agent."""
    theirs = Account(slug="their-account", name="Theirs", created_by=regular_user.id)
    db_session.add(theirs)
    await db_session.flush()
    db_session.add(Membership(account_id=theirs.id, user_id=regular_user.id, role="owner"))
    their_agent = Agent(account_id=theirs.id, creator_id=regular_user.id, name="Theirs",
                        slug="their-account-theirs", status="running")
    db_session.add(their_agent)
    await ledger.ensure_billing_account(db_session, account.id)
    await ledger.ensure_billing_account(db_session, theirs.id)
    await db_session.flush()
    db_session.add_all([
        RatedCharge(logical_call_id="shared-op", account_id=account.id, credits=90, created_at=DAY),
        BillableEvent(
            source_idempotency_key="shared-op:1", call_id="x", account_id=theirs.id,
            agent_id=their_agent.id, service="llm", sku="llm.test", context="agent",
            attempt_number=1, event_at=DAY,
        ),
    ])
    await db_session.commit()

    ids = [sample_agent.id, their_agent.id]
    assert await usage.charged_credits_by_agent(db_session, ids, MONTH) == {}
    assert await usage.charged_credits_by_agent(db_session, ids, MONTH, account_id=account.id) == {}
    assert await usage.charged_credits_by_agent(db_session, ids, MONTH, account_id=theirs.id) == {}


async def test_limit_use_by_agent(db_session, account, admin_user, sample_agent):
    bare = Agent(account_id=account.id, creator_id=admin_user.id, name="Bare",
                 slug="test-account-bare", status="running")
    db_session.add(bare)
    await db_session.flush()
    db_session.add_all([
        AgentCreditLimit(agent_id=sample_agent.id, daily_limit_credits=500, warning_threshold_pct=80),
        AgentLimitPeriod(agent_id=sample_agent.id, period_kind="daily", period_start=DAY,
                         period_end=DAY + timedelta(days=1), settled_credits=58,
                         open_exposure_credits=4),
        AgentLimitPeriod(agent_id=sample_agent.id, period_kind="daily",
                         period_start=DAY - timedelta(days=1), period_end=DAY, settled_credits=400),
    ])
    await db_session.commit()

    out = await usage.limit_use_by_agent(db_session, [sample_agent.id, bare.id], NOW)
    mine = out[sample_agent.id]
    assert (mine.daily_limit, mine.monthly_limit, mine.warning_threshold_pct) == (500, None, 80)
    assert (mine.daily_used, mine.monthly_used) == (62, 0)
    assert mine.daily_resets_at is not None and mine.monthly_resets_at is None
    assert out[bare.id] == usage.LimitUse()
    assert await usage.limit_use_by_agent(db_session, [], NOW) == {}
    # The day after, yesterday's period no longer counts.
    later = await usage.limit_use_by_agent(db_session, [sample_agent.id], NOW + timedelta(days=1))
    assert later[sample_agent.id].daily_used == 0 and later[sample_agent.id].daily_limit == 500
