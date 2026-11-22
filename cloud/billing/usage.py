"""Usage read helpers: credits charged, and each Luna's use of its limits.

Read-only queries shared by the customer usage page
(``GET /api/billing/usage/summary``) and the local-agent endpoints (the
status a Mac asks for, the dashboard's device list). Nothing here writes,
and nothing here decides whether a call is allowed: ``ledger.authorize`` is
the only authority on limits.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from cloud.billing.models import (
    AgentCreditLimit,
    AgentLimitPeriod,
    BillableEvent,
    RatedCharge,
)


def day_start(now: datetime) -> datetime:
    """Start of the UTC day of ``now``."""
    return now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def month_start(now: datetime) -> datetime:
    """Start of the UTC month of ``now``."""
    return day_start(now).replace(day=1)


def next_day_start(now: datetime) -> datetime:
    """When the UTC day of ``now`` ends: the moment a daily limit resets."""
    return day_start(now) + timedelta(days=1)


def next_month_start(now: datetime) -> datetime:
    """When the UTC month of ``now`` ends: the moment a monthly limit resets."""
    start = month_start(now)
    if start.month == 12:
        return start.replace(year=start.year + 1, month=1)
    return start.replace(month=start.month + 1)


async def account_charged_credits(
    db: AsyncSession,
    account_id: uuid.UUID,
    since: datetime,
    until: datetime | None = None,
) -> int:
    """Credits of the account's rated charges created in ``[since, until)``."""
    conds = [RatedCharge.account_id == account_id, RatedCharge.created_at >= since]
    if until is not None:
        conds.append(RatedCharge.created_at < until)
    return int((await db.execute(
        select(func.coalesce(func.sum(RatedCharge.credits), 0)).where(*conds)
    )).scalar_one())


async def charged_credits_by_agent(
    db: AsyncSession,
    agent_ids: list[uuid.UUID],
    since: datetime,
    *,
    account_id: uuid.UUID | None = None,
) -> dict[uuid.UUID, int]:
    """Credits of the rated charges created since ``since``, per agent.

    A charge has no agent of its own; the agent is on the call's first
    attempt event. This is the join the dashboard's per-agent sparklines use
    (``source_idempotency_key`` is ``"{operation_id}:{attempt}"`` and
    ``logical_call_id`` is the operation id), so the numbers agree with the
    usage page. Agents with no charge are absent from the result. Pass
    ``account_id`` when every agent belongs to one account: it narrows the
    scan to that account's charges.
    """
    if not agent_ids:
        return {}
    first_attempt = (
        (BillableEvent.source_idempotency_key == RatedCharge.logical_call_id.concat(":1"))
        & (BillableEvent.account_id == RatedCharge.account_id)
        & (BillableEvent.attempt_number == 1)
    )
    conds = [RatedCharge.created_at >= since, BillableEvent.agent_id.in_(agent_ids)]
    if account_id is not None:
        conds.append(RatedCharge.account_id == account_id)
    rows = (await db.execute(
        select(BillableEvent.agent_id, func.sum(RatedCharge.credits))
        .select_from(RatedCharge)
        .join(BillableEvent, first_attempt)
        .where(*conds)
        .group_by(BillableEvent.agent_id)
    )).all()
    return {agent_id: int(credits or 0) for agent_id, credits in rows}


@dataclass(frozen=True)
class LimitUse:
    """One Luna's limits and how much of the current day and month counts
    against them. ``*_used`` is settled credits plus open holds, the number
    ``ledger.authorize`` compares with the limit; it is only counted while a
    limit of that kind is set, so it is 0 for a kind that has none.
    ``*_resets_at`` is None when the Luna has no period row for that kind yet.
    """

    daily_limit: int | None = None
    monthly_limit: int | None = None
    warning_threshold_pct: int | None = None
    daily_used: int = 0
    monthly_used: int = 0
    daily_resets_at: datetime | None = None
    monthly_resets_at: datetime | None = None


async def limit_use_by_agent(
    db: AsyncSession, agent_ids: list[uuid.UUID], now: datetime,
) -> dict[uuid.UUID, LimitUse]:
    """``LimitUse`` for each of the agents (every id gets an entry)."""
    if not agent_ids:
        return {}
    limits = {
        row.agent_id: row for row in (await db.execute(
            select(AgentCreditLimit).where(AgentCreditLimit.agent_id.in_(agent_ids))
        )).scalars().all()
    }
    current: dict[uuid.UUID, dict[str, AgentLimitPeriod]] = {}
    for row in (await db.execute(
        select(AgentLimitPeriod).where(
            AgentLimitPeriod.agent_id.in_(agent_ids),
            AgentLimitPeriod.period_end > now,
        )
    )).scalars().all():
        current.setdefault(row.agent_id, {})[row.period_kind] = row

    out: dict[uuid.UUID, LimitUse] = {}
    for agent_id in agent_ids:
        lim = limits.get(agent_id)
        cur = current.get(agent_id, {})
        daily, monthly = cur.get("daily"), cur.get("monthly")
        out[agent_id] = LimitUse(
            daily_limit=lim.daily_limit_credits if lim else None,
            monthly_limit=lim.monthly_limit_credits if lim else None,
            warning_threshold_pct=lim.warning_threshold_pct if lim else None,
            daily_used=(daily.settled_credits + daily.open_exposure_credits) if daily else 0,
            monthly_used=(monthly.settled_credits + monthly.open_exposure_credits) if monthly else 0,
            daily_resets_at=daily.period_end if daily else None,
            monthly_resets_at=monthly.period_end if monthly else None,
        )
    return out
