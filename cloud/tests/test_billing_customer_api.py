"""039/008 — customer billing API: public pricing, summary, grants, usage,
statement, limits. Customer surfaces expose credits only — the tests assert
internal pricing fields never leak."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from cloud.billing import ledger
from cloud.billing.grants import grant_admin_gift, grant_trial_gift
from cloud.billing.models import AgentCreditLimit, AgentLimitPeriod, BillableEvent, RatedCharge
from cloud.billing.seed import seed_billing
from cloud.db.models import Membership

pytestmark = pytest.mark.asyncio

SAME_ORIGIN = {"origin": "http://localhost:8100"}
ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000010")

# Strings that must never appear in any customer-facing payload.
FORBIDDEN = ("margin", "micro_usd", "llm_constants", "model_tier", "skus", "vendor_cost")


async def _seed(db_session):
    await seed_billing(db_session)
    await db_session.commit()


def _event(agent_id, call_id, *, op=None, root=None, root_type="chat", service="llm",
           plugin=None, model="claude-sonnet-5", at=None, attempt=1):
    # Prod invariant: source_idempotency_key = "{operation_id}:{attempt}" and
    # RatedCharge.logical_call_id = operation_id, while BillableEvent.call_id is
    # a DIFFERENT id ("{agent}:{tenant_call}"). `op` = the operation id used to
    # link the charge; defaults to call_id for the simple same-id tests.
    return BillableEvent(
        source_idempotency_key=f"{op or call_id}:{attempt}",
        call_id=call_id,
        account_id=ACCOUNT_ID,
        agent_id=agent_id,
        root_action_id=root,
        root_action_type=root_type,
        plugin=plugin,
        service=service,
        sku=f"{service}.test",
        context="agent",
        model=model,
        attempt_number=attempt,
        event_at=at or datetime.now(timezone.utc),
    )


def _charge_row(call_id, credits, status="settled"):
    return RatedCharge(
        logical_call_id=call_id,
        account_id=ACCOUNT_ID,
        credits=credits,
        charge_status=status,
    )


async def _seed_usage(db_session, agent_id):
    """3 logical calls: chat with 2 attempts (charge counted once), a playbook
    child call, and a plugin call under the same playbook root."""
    await ledger.ensure_billing_account(db_session, ACCOUNT_ID)
    now = datetime.now(timezone.utc)
    db_session.add_all([
        _event(agent_id, "call-1", root="root-chat", root_type="chat", at=now - timedelta(minutes=5)),
        _event(agent_id, "call-1", root="root-chat", root_type="chat",
               at=now - timedelta(minutes=4), attempt=2),
        _event(agent_id, "call-2", root="root-pb", root_type="playbook_run",
               at=now - timedelta(minutes=3)),
        _event(agent_id, "call-3", root="root-pb", root_type="playbook_run",
               service="plugin", plugin="whatsapp", model=None, at=now - timedelta(minutes=2)),
        _charge_row("call-1", 40),
        _charge_row("call-2", 25),
        _charge_row("call-3", 10),
    ])
    await db_session.commit()


# ── Public pricing ───────────────────────────────────────────────────────────

async def test_public_pricing_unpublished_503(anon_client):
    resp = await anon_client.get("/api/public/pricing")
    assert resp.status_code == 503


async def test_public_pricing_shape_and_no_internal_leaks(anon_client, db_session):
    await _seed(db_session)
    resp = await anon_client.get("/api/public/pricing")
    assert resp.status_code == 200
    body = resp.json()

    assert body["credit_value_usd_cents"] == 1
    assert body["trial"]["gift_credits"] == 1800
    assert body["hosting"]["price_credits"] == 999
    assert body["topup_steps_usd_cents"] == [1000, 2500, 5000, 10000]

    products = {p["key"]: p for p in body["products"]}
    assert products["hobby_19"]["price_usd_cents"] == 1900
    assert products["hobby_19"]["paid_credits"] == 1900
    assert products["recurring_99"]["bonus_credits"] == 1100
    assert products["recurring_199_yearly"]["interval"] == "year"
    # Yearly gift = two months of the package's paid monthly credits.
    assert products["recurring_99_yearly"]["yearly_gift_credits"] == 19800

    text = resp.text.lower()
    for token in FORBIDDEN:
        assert token not in text, f"internal field {token!r} leaked to public pricing"


# ── Auth boundaries ──────────────────────────────────────────────────────────

async def test_billing_endpoints_require_auth(anon_client):
    for path in ("/api/billing/summary", "/api/billing/grants", "/api/billing/products",
                 "/api/billing/usage/summary", "/api/billing/usage/breakdown",
                 "/api/billing/usage/actions", "/api/billing/statement"):
        assert (await anon_client.get(path)).status_code == 401, path


# ── Summary ──────────────────────────────────────────────────────────────────

async def test_summary_trial_balances_and_payments_flag(admin_client, db_session, account):
    await _seed(db_session)
    await grant_trial_gift(db_session, account.id)
    await db_session.commit()

    resp = await admin_client.get("/api/billing/summary")
    assert resp.status_code == 200
    body = resp.json()
    assert body["posted_balance_credits"] == 1800
    assert body["balances"]["gift"] == 1800
    assert body["trial"]["is_trial"] is True
    assert body["trial"]["expires_at"] is not None
    assert body["trial"]["active_luna_cap"] == 2
    assert body["payments_enabled"] is False
    assert body["recovery"]["debt_credits"] == 0
    assert body["recovery"]["payment_action_required"] is False

    text = resp.text.lower()
    for token in FORBIDDEN:
        assert token not in text, f"internal field {token!r} leaked to summary"


async def test_summary_surfaces_subscription_and_dunning_state(admin_client, db_session, account):
    from cloud.billing.models import StripeSubscription

    await _seed(db_session)
    body = (await admin_client.get("/api/billing/summary")).json()
    assert body["subscription"] is None
    assert body["billing_status"] == "active"

    ba = await ledger.ensure_billing_account(db_session, account.id)
    ba.billing_status = "past_due"
    db_session.add(StripeSubscription(
        account_id=account.id, stripe_subscription_id="sub_ui1",
        product_key="recurring_99", stripe_price_id="price_recurring_99",
        status="past_due", pending_product_key="hobby_19",
        payment_action_required=True,
        next_payment_retry_at=datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc),
        current_period_end=datetime(2026, 8, 1, tzinfo=timezone.utc),
    ))
    await db_session.commit()

    body = (await admin_client.get("/api/billing/summary")).json()
    assert body["billing_status"] == "past_due"
    assert body["recovery"]["payment_action_required"] is True
    assert body["recovery"]["next_payment_retry_at"].startswith("2026-07-20T12:00")
    assert body["subscription"]["product_key"] == "recurring_99"
    assert body["subscription"]["status"] == "past_due"
    assert body["subscription"]["pending_product_key"] == "hobby_19"
    assert body["subscription"]["cancel_at_period_end"] is False
    assert body["subscription"]["current_period_end"].startswith("2026-08-01")


async def test_summary_hides_dead_subscription(admin_client, db_session, account):
    from cloud.billing.models import StripeSubscription

    await _seed(db_session)
    await ledger.ensure_billing_account(db_session, account.id)
    db_session.add(StripeSubscription(
        account_id=account.id, stripe_subscription_id="sub_dead1",
        product_key="recurring_99", status="canceled",
    ))
    await db_session.commit()
    body = (await admin_client.get("/api/billing/summary")).json()
    assert body["subscription"] is None
    assert body["recovery"]["payment_action_required"] is False


async def test_summary_paid_grant_ends_trial(admin_client, db_session, account):
    await _seed(db_session)
    await ledger.create_grant(
        db_session, account_id=account.id, source_type="topup",
        source_key=f"test-topup:{account.id}", credits=1000,
        visible_category="topup", effective_at=datetime.now(timezone.utc),
        expires_at=None, cash_paid_micro_usd=10_000_000,
    )
    await db_session.commit()
    body = (await admin_client.get("/api/billing/summary")).json()
    assert body["trial"]["is_trial"] is False
    assert body["balances"]["topup"] == 1000


# ── Grants ───────────────────────────────────────────────────────────────────

async def test_grants_burn_order(admin_client, db_session, account):
    await _seed(db_session)
    await grant_trial_gift(db_session, account.id)
    await ledger.create_grant(
        db_session, account_id=account.id, source_type="subscription_paid",
        source_key=f"test-paid:{account.id}", credits=500,
        visible_category="paid", effective_at=datetime.now(timezone.utc),
        expires_at=None, cash_paid_micro_usd=5_000_000,
    )
    await db_session.commit()

    rows = (await admin_client.get("/api/billing/grants")).json()
    assert len(rows) == 2
    by_cat = {r["category"]: r for r in rows}
    # Gift burns before paid (burn priority), so it is "use next" #1.
    assert by_cat["gift"]["use_next_order"] == 1
    assert by_cat["paid"]["use_next_order"] == 2
    assert by_cat["gift"]["remaining_credits"] == 1800


# ── Products ─────────────────────────────────────────────────────────────────

async def test_products_payments_disabled(admin_client, db_session):
    await _seed(db_session)
    body = (await admin_client.get("/api/billing/products")).json()
    assert body["payments_enabled"] is False
    assert {p["key"] for p in body["products"]} >= {"hobby_19", "recurring_99", "recurring_199"}


# ── Usage ────────────────────────────────────────────────────────────────────

async def test_usage_summary_totals_and_per_luna(admin_client, db_session, account, sample_agent):
    await _seed(db_session)
    await grant_trial_gift(db_session, account.id)
    await _seed_usage(db_session, sample_agent.id)
    now = datetime.now(timezone.utc)
    db_session.add(AgentCreditLimit(agent_id=sample_agent.id, daily_limit_credits=75,
                                    monthly_limit_credits=800, warning_threshold_pct=80))
    db_session.add(AgentLimitPeriod(
        agent_id=sample_agent.id, period_kind="daily",
        period_start=now.replace(hour=0, minute=0, second=0, microsecond=0),
        period_end=now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1),
        settled_credits=70, open_exposure_credits=5,
    ))
    await db_session.commit()

    body = (await admin_client.get("/api/billing/usage/summary?range=7d")).json()
    assert body["used_credits"] == 75  # 40 + 25 + 10
    assert body["today_credits"] == 75
    assert len(body["trend"]) == 1
    assert body["trend"][0]["credits"] == 75
    assert body["projection_is_estimate"] is True

    luna = body["per_luna"][0]
    assert luna["agent_name"] == "Test Agent"
    assert luna["daily"]["used_credits"] == 75  # settled + open exposure
    assert luna["daily"]["limit_credits"] == 75
    assert luna["warning_threshold_pct"] == 80


async def test_usage_summary_per_luna_covers_every_live_luna(
    admin_client, db_session, account, admin_user, sample_agent,
):
    """Whole shape of today, month and per_luna: a Luna with both limits and
    both current periods, one with a limit and no period, one with nothing,
    and neither an ended period nor a deleted Luna."""
    from cloud.db.models import Agent

    await _seed(db_session)
    await _seed_usage(db_session, sample_agent.id)
    now = datetime.now(timezone.utc)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month = day.replace(day=1)
    # A charge from last month counts for the range, not for today or the month.
    old = _charge_row("call-old", 500)
    old.created_at = month - timedelta(days=2)
    db_session.add(old)

    def _luna(name, **over):
        return Agent(account_id=account.id, creator_id=admin_user.id, name=name,
                     slug=f"test-account-{name.lower()}", status="running", **over)

    limited, plain = _luna("Limited", created_at=now + timedelta(seconds=1)), _luna(
        "Plain", created_at=now + timedelta(seconds=2))
    gone = _luna("Gone", created_at=now + timedelta(seconds=3), deleted_at=now)
    db_session.add_all([limited, plain, gone])
    await db_session.flush()
    db_session.add_all([
        AgentCreditLimit(agent_id=sample_agent.id, daily_limit_credits=75,
                         monthly_limit_credits=800, warning_threshold_pct=80),
        AgentCreditLimit(agent_id=limited.id, daily_limit_credits=10),
        AgentCreditLimit(agent_id=gone.id, daily_limit_credits=1),
        AgentLimitPeriod(agent_id=sample_agent.id, period_kind="daily", period_start=day,
                         period_end=day + timedelta(days=1), settled_credits=70,
                         open_exposure_credits=5),
        AgentLimitPeriod(agent_id=sample_agent.id, period_kind="monthly", period_start=month,
                         period_end=month + timedelta(days=32), settled_credits=300,
                         open_exposure_credits=7),
        # Yesterday's period is over: not reported.
        AgentLimitPeriod(agent_id=sample_agent.id, period_kind="daily",
                         period_start=day - timedelta(days=1), period_end=day,
                         settled_credits=999),
    ])
    await db_session.commit()

    # The range is given as dates: on the last days of a month "28d" no longer
    # reaches back to the charge from last month.
    span = {"range": "custom", "start": (month - timedelta(days=3)).isoformat(),
            "end": (now + timedelta(hours=1)).isoformat()}
    body = (await admin_client.get("/api/billing/usage/summary", params=span)).json()
    assert body["today_credits"] == 75
    assert body["month_credits"] == 75
    assert body["used_credits"] == 575
    daily_end, monthly_end = day + timedelta(days=1), month + timedelta(days=32)
    assert body["per_luna"] == [
        {
            "agent_id": str(sample_agent.id), "agent_name": "Test Agent",
            "runtime_kind": "fly-machine",
            "daily": {"used_credits": 75, "limit_credits": 75,
                      "resets_at": daily_end.replace(tzinfo=None).isoformat()},
            "monthly": {"used_credits": 307, "limit_credits": 800,
                        "resets_at": monthly_end.replace(tzinfo=None).isoformat()},
            "warning_threshold_pct": 80,
        },
        {
            "agent_id": str(limited.id), "agent_name": "Limited",
            "runtime_kind": None,
            "daily": {"used_credits": 0, "limit_credits": 10, "resets_at": None},
            "monthly": {"used_credits": 0, "limit_credits": None, "resets_at": None},
            "warning_threshold_pct": None,
        },
        {
            "agent_id": str(plain.id), "agent_name": "Plain",
            "runtime_kind": None,
            "daily": {"used_credits": 0, "limit_credits": None, "resets_at": None},
            "monthly": {"used_credits": 0, "limit_credits": None, "resets_at": None},
            "warning_threshold_pct": None,
        },
    ]


async def test_usage_range_validation(admin_client, db_session):
    await _seed(db_session)
    assert (await admin_client.get("/api/billing/usage/summary?range=bogus")).status_code == 400
    assert (await admin_client.get("/api/billing/usage/summary?range=custom")).status_code == 400
    assert (
        await admin_client.get(
            "/api/billing/usage/summary?range=custom"
            "&start=2026-01-01T00:00:00%2B00:00&end=2027-06-01T00:00:00%2B00:00"
        )
    ).status_code == 400  # > 366 days


async def test_usage_breakdown_dimensions(admin_client, db_session, account, sample_agent):
    await _seed(db_session)
    await _seed_usage(db_session, sample_agent.id)

    rows = (await admin_client.get("/api/billing/usage/breakdown?by=agent&range=7d")).json()
    assert rows[0]["key"] == "Test Agent"
    assert rows[0]["credits"] == 75

    rows = (await admin_client.get("/api/billing/usage/breakdown?by=action_type&range=7d")).json()
    by_key = {r["key"]: r["credits"] for r in rows}
    assert by_key == {"chat": 40, "playbook_run": 35}

    rows = (await admin_client.get("/api/billing/usage/breakdown?by=plugin&range=7d")).json()
    by_key = {r["key"]: r["credits"] for r in rows}
    assert by_key["whatsapp"] == 10

    assert (await admin_client.get("/api/billing/usage/breakdown?by=sku")).status_code == 400


async def test_breakdown_keeps_tombstoned_agent_names(admin_client, db_session, account, sample_agent):
    await _seed(db_session)
    await _seed_usage(db_session, sample_agent.id)
    sample_agent.deleted_at = datetime.now(timezone.utc)
    await db_session.commit()

    rows = (await admin_client.get("/api/billing/usage/breakdown?by=agent&range=7d")).json()
    assert rows[0]["key"] == "Test Agent"  # history keeps the name after delete


async def test_usage_actions_grouping_and_csv(admin_client, db_session, account, sample_agent):
    await _seed(db_session)
    await _seed_usage(db_session, sample_agent.id)

    rows = (await admin_client.get("/api/billing/usage/actions?range=7d")).json()
    by_root = {r["root_action_id"]: r for r in rows}
    # call-1 has 2 attempts/events but its 40-credit charge counts once.
    assert by_root["root-chat"]["credits"] == 40
    assert by_root["root-chat"]["label"] == "Chat"
    # The playbook root groups two calls: 25 + 10.
    assert by_root["root-pb"]["credits"] == 35
    assert len(by_root["root-pb"]["children"]) == 2
    assert by_root["root-pb"]["label"] == "Playbook run"

    resp = await admin_client.get("/api/billing/usage/actions.csv?range=7d")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert "attachment" in resp.headers["content-disposition"]
    lines = resp.text.strip().splitlines()
    assert lines[0] == "time,luna,action,service,status,credits"
    assert len(lines) == 3  # two roots + header

    text = resp.text.lower() + str(rows).lower()
    for token in FORBIDDEN:
        assert token not in text, f"internal field {token!r} leaked to actions"


# ── Usage by channel (046) ───────────────────────────────────────────────────

async def _seed_channels(db_session, agent_id):
    """One call per channel + a legacy NULL-channel call (folds into web) +
    two distinct scheduler triggers."""
    await ledger.ensure_billing_account(db_session, ACCOUNT_ID)
    now = datetime.now(timezone.utc)

    # Model production: BillableEvent.call_id ("agent:...") differs from the
    # operation id ("op-...") that RatedCharge.logical_call_id carries. The two
    # link only via source_idempotency_key = "{op}:{attempt}". This guards the
    # undercount bug where a join on call_id dropped nearly every charge.
    def ev(op, *, channel, job=None, root=None, rtype="chat", at=None):
        e = _event(agent_id, f"agent:{op}", op=op, root=root, root_type=rtype, at=at or now)
        e.channel = channel
        e.job_id = job
        return e

    db_session.add_all([
        ev("op-web", channel="web"),
        ev("op-legacy", channel=None),          # NULL → folds into web
        ev("op-wa", channel="whatsapp"),
        ev("op-tg", channel="telegram"),
        ev("op-sc1", channel="scheduler", job="digest", root="r1"),
        ev("op-sc2", channel="scheduler", job="backup", root="r2"),
        # A playbook fired by a scheduler trigger stays under Scheduled
        # (channel precedence beats root_action_type=playbook_run).
        ev("op-sc3", channel="scheduler", job="pb-trigger", rtype="playbook_run"),
        # A user/chat-initiated playbook run → Playbooks section.
        ev("op-pb", channel="web", job="daily-report", rtype="playbook_run"),
        # A goal-seek heartbeat wake (042/phase08) → Goals section, keyed by
        # the stable goalseek-{goal_id} job id. Wakes really ride
        # channel="scheduler" (heartbeat triggers), so this seeds the
        # realistic shape — the goals arm must beat the scheduler arm.
        ev("op-gs", channel="scheduler", job="goalseek-g1", rtype="goalseek_run"),
        _charge_row("op-web", 200),
        _charge_row("op-legacy", 5),
        _charge_row("op-wa", 30),
        _charge_row("op-tg", 10),
        _charge_row("op-sc1", 40),
        _charge_row("op-sc2", 8),
        _charge_row("op-sc3", 15),
        _charge_row("op-pb", 60),
        _charge_row("op-gs", 25),
    ])
    await db_session.commit()


async def test_usage_channels_sections_and_ymax(admin_client, db_session, account, sample_agent):
    await _seed(db_session)
    await _seed_channels(db_session, sample_agent.id)

    body = (await admin_client.get("/api/billing/usage/channels?range=7d")).json()
    secs = body["sections"]
    assert set(secs) == {"web", "scheduler", "playbooks", "goals", "whatsapp", "telegram"}
    assert secs["web"]["total"] == 205          # 200 web + 5 legacy NULL
    assert secs["whatsapp"]["total"] == 30
    assert secs["telegram"]["total"] == 10
    # Scheduler bucket includes the scheduled playbook (precedence).
    assert secs["scheduler"]["total"] == 40 + 8 + 15
    # Playbooks = only the non-scheduled playbook run.
    assert secs["playbooks"]["total"] == 60
    # Goals = the goal-seek wake (042/phase08).
    assert secs["goals"]["total"] == 25
    # Section totals stay additive to the account total (no double counting).
    assert sum(s["total"] for s in secs.values()) == 205 + 30 + 10 + 63 + 60 + 25
    # y_max = max(peak single-day, 200): web peak 205 wins.
    assert body["y_max"] == 205
    # Every trend covers the same day span.
    spans = {len(s["trend"]) for s in secs.values()}
    assert len(spans) == 1
    # Scheduler splits into its triggers, largest first (digest > pb-trigger > backup).
    trigs = {t["key"]: t["total"] for t in secs["scheduler"]["items"]}
    assert trigs == {"digest": 40, "backup": 8, "pb-trigger": 15}
    assert secs["scheduler"]["items"][0]["key"] == "digest"
    assert secs["scheduler"]["triggers"] == secs["scheduler"]["items"]  # alias
    # Playbooks split per playbook id.
    pbs = {t["key"]: t["total"] for t in secs["playbooks"]["items"]}
    assert pbs == {"daily-report": 60}
    # Goals split per goal job id.
    gls = {t["key"]: t["total"] for t in secs["goals"]["items"]}
    assert gls == {"goalseek-g1": 25}

    text = str(body).lower()
    for token in FORBIDDEN:
        assert token not in text, f"internal field {token!r} leaked to channels"


async def test_usage_channels_ymax_floor(admin_client, db_session, account, sample_agent):
    """A quiet account still scales against the 200 floor."""
    await _seed(db_session)
    await ledger.ensure_billing_account(db_session, ACCOUNT_ID)
    e = _event(sample_agent.id, "agent:op-q", op="op-q", root="rq")
    e.channel = "web"
    db_session.add_all([e, _charge_row("op-q", 3)])
    await db_session.commit()

    body = (await admin_client.get("/api/billing/usage/channels?range=7d")).json()
    assert body["y_max"] == 200
    assert body["sections"]["web"]["total"] == 3


async def test_usage_channels_agent_filter(admin_client, db_session, account, sample_agent):
    await _seed(db_session)
    await _seed_channels(db_session, sample_agent.id)

    other = uuid.uuid4()
    body = (await admin_client.get(
        f"/api/billing/usage/channels?range=7d&agent_id={other}")).json()
    assert all(s["total"] == 0 for s in body["sections"].values())


# ── Statement ────────────────────────────────────────────────────────────────

async def test_statement_running_balance(admin_client, db_session, account):
    await _seed(db_session)
    await grant_admin_gift(db_session, account.id, credits=1000, expires_days=None,
                           source_key=f"test-gift:{account.id}", actor="test", reason="seed")
    await ledger.charge(db_session, account_id=account.id, idempotency_key="c1",
                        credits=100, service="llm", reason="chat")
    await ledger.charge(db_session, account_id=account.id, idempotency_key="c2",
                        credits=50, service="llm", reason="chat")
    await db_session.commit()

    rows = (await admin_client.get("/api/billing/statement")).json()
    assert [r["credits"] for r in rows] == [-50, -100, 1000]  # newest first
    assert [r["balance_after"] for r in rows] == [850, 900, 1000]
    assert rows[0]["type"] == "charge"
    assert rows[2]["type"] == "grant"


# ── Limits ───────────────────────────────────────────────────────────────────

async def test_limits_owner_can_set(admin_client, db_session, account, sample_agent):
    await _seed(db_session)
    resp = await admin_client.put(
        f"/api/billing/limits/{sample_agent.id}",
        json={"daily_limit_credits": 100, "monthly_limit_credits": 900,
              "warning_threshold_pct": 75},
        headers=SAME_ORIGIN,
    )
    assert resp.status_code == 200
    lim = await db_session.get(AgentCreditLimit, sample_agent.id)
    assert (lim.daily_limit_credits, lim.monthly_limit_credits, lim.warning_threshold_pct) == (100, 900, 75)

    # Clearing limits: nulls are legal (no limit).
    resp = await admin_client.put(
        f"/api/billing/limits/{sample_agent.id}", json={}, headers=SAME_ORIGIN,
    )
    assert resp.status_code == 200
    await db_session.refresh(lim)
    assert lim.daily_limit_credits is None


async def test_limits_member_forbidden(regular_client, regular_user, db_session, account, sample_agent):
    await _seed(db_session)
    db_session.add(Membership(account_id=account.id, user_id=regular_user.id, role="member"))
    await db_session.commit()

    resp = await regular_client.put(
        f"/api/billing/limits/{sample_agent.id}",
        json={"daily_limit_credits": 10}, headers=SAME_ORIGIN,
    )
    assert resp.status_code == 403


async def test_limits_cross_origin_rejected(admin_client, db_session, account, sample_agent):
    await _seed(db_session)
    resp = await admin_client.put(
        f"/api/billing/limits/{sample_agent.id}",
        json={"daily_limit_credits": 10},
        headers={"origin": "https://evil.example"},
    )
    assert resp.status_code == 403


async def test_limits_unknown_or_deleted_agent_404(admin_client, db_session, account, sample_agent):
    await _seed(db_session)
    resp = await admin_client.put(
        f"/api/billing/limits/{uuid.uuid4()}", json={}, headers=SAME_ORIGIN,
    )
    assert resp.status_code == 404

    sample_agent.deleted_at = datetime.now(timezone.utc)
    await db_session.commit()
    resp = await admin_client.put(
        f"/api/billing/limits/{sample_agent.id}", json={}, headers=SAME_ORIGIN,
    )
    assert resp.status_code == 404
