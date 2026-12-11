"""Local agents: the policy (defaults, bounds, cache) and its admin API.

The feature ships switched off. These tests pin the defaults, every bound, the
fail-closed behaviour for a bad stored value, the two caches and the two admin
endpoints (auth, partial update, 422 for anything unknown or out of bounds).
"""

from __future__ import annotations

import re
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from cloud.db.models import Agent, AppSetting, AuditLog, GatewayModel
from cloud.gateway import local_agents as la

SETTINGS_URL = "/api/admin/local-agents/settings"
ACCOUNT_ID = "00000000-0000-0000-0000-000000000010"

# The contract: every key, with the value it has when nothing is stored.
EXPECTED_DEFAULTS = {
    "enabled": False,
    "allowed_emails": [],
    "allow_trial_accounts": True,
    "max_per_account": 3,
    "cap_overrides": {},
    "hosting_fee": "none",
    "default_daily_limit_credits": 500,
    "trial_default_daily_limit_credits": 200,
    "default_monthly_limit_credits": None,
    "enforcement": "enforce",
    "overdraft_floor_credits": 0,
    "honor_direct_context": False,
    "allowed_services": ["anthropic", "openai", "xai", "moonshot", "qwen", "openrouter"],
    "monthly_request_cap": 20000,
    "rate_limit_per_minute": 180,
    "rate_limit_burst": 40,
    "max_concurrent_requests": 8,
    "token_ttl_days": 90,
    "token_refresh_window_days": 30,
    "rotate_grace_seconds": 600,
    "low_balance_credits": 200,
    "default_primary_model": None,
    "default_fast_model": None,
    "host_name": "Luna credits",
    "accept_error_reports": True,
    "accept_feedback": True,
    "accept_chat_feed": False,
    "remote_enabled": False,
    "remote_allowed_emails": [],
    "remote_max_streams": 32,
    "remote_session_minutes": 720,
}


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    """The monotonic clock both caches read."""
    c = _Clock()
    monkeypatch.setattr(la, "_monotonic", c)
    return c


async def _store(db, value) -> None:
    row = (await db.execute(
        select(AppSetting).where(AppSetting.key == la.SETTINGS_KEY)
    )).scalar_one_or_none()
    if row is None:
        db.add(AppSetting(key=la.SETTINGS_KEY, value=value))
    else:
        row.value = value
    await db.commit()


async def _stored(db):
    return (await db.execute(
        select(AppSetting.value).where(AppSetting.key == la.SETTINGS_KEY)
    )).scalar_one_or_none()


# ── Defaults ──────────────────────────────────────────────────────────────────


def test_defaults_are_the_documented_ones():
    assert la.DEFAULT_POLICY.public_dict() == EXPECTED_DEFAULTS
    assert set(la.POLICY_KEYS) == set(EXPECTED_DEFAULTS)


def test_the_feature_ships_switched_off():
    assert la.DEFAULT_POLICY.enabled is False
    assert la.LocalAgentPolicy().enabled is False
    assert la.effective_policy({}).enabled is False
    assert la.effective_policy(None).enabled is False


def test_stored_object_overlays_the_defaults():
    policy = la.effective_policy({"enabled": True, "max_per_account": 7})
    assert policy.enabled is True
    assert policy.max_per_account == 7
    rest = {k: v for k, v in policy.public_dict().items() if k not in ("enabled", "max_per_account")}
    assert rest == {k: v for k, v in EXPECTED_DEFAULTS.items() if k not in ("enabled", "max_per_account")}


def test_policy_is_immutable():
    with pytest.raises(Exception):
        la.DEFAULT_POLICY.enabled = True
    assert la.DEFAULT_POLICY.enabled is False


# ── Fail closed on a bad stored value ─────────────────────────────────────────


@pytest.mark.parametrize("stored", [
    {"enabled": True, "max_per_account": 999},            # out of bounds
    {"enabled": True, "overdraft_floor_credits": -5},
    {"enabled": True, "enforcement": "off"},              # not an allowed word
    {"enabled": True, "allowed_services": "anthropic"},   # wrong type
    {"enabled": "yes"},                                    # not a real boolean
    {"enabled": 1},
    {"enabled": True, "token_ttl_days": 10},               # window (30) not below ttl
    ["enabled"],                                           # not an object
    "enabled",
])
def test_invalid_stored_value_switches_the_feature_off(stored):
    policy = la.effective_policy(stored)
    assert policy.enabled is False
    assert policy.public_dict() == EXPECTED_DEFAULTS


def test_unknown_stored_key_is_ignored_and_the_rest_is_honoured():
    # A key written by a newer version cannot widen anything this code does.
    policy = la.effective_policy({"enabled": True, "added_in_a_later_version": 5})
    assert policy.enabled is True
    assert "added_in_a_later_version" not in policy.public_dict()


def test_invalid_stored_value_is_not_logged(caplog, monkeypatch):
    # The migration tests run Alembic in this process, and Alembic's logging
    # setup disables every logger that already exists. Switch this one back on
    # so the test reads the real message whatever ran before it.
    monkeypatch.setattr(la.log, "disabled", False)
    with caplog.at_level("DEBUG"):
        la.effective_policy({"enabled": True, "allowed_emails": ["canary-not-an-address"]})
    assert "canary-not-an-address" not in caplog.text
    assert "allowed_emails" in caplog.text  # the key is named, the value is not


# ── Bounds ────────────────────────────────────────────────────────────────────

OUT_OF_BOUNDS = [
    ("enabled", "true"), ("enabled", 1), ("enabled", None),
    ("allow_trial_accounts", "false"), ("honor_direct_context", 0),
    ("accept_error_reports", "yes"), ("accept_feedback", 1), ("accept_chat_feed", "no"),
    ("max_per_account", 0), ("max_per_account", 51), ("max_per_account", "3"),
    ("max_per_account", 3.0), ("max_per_account", True), ("max_per_account", None),
    ("cap_overrides", {"not-a-uuid": 1}), ("cap_overrides", {ACCOUNT_ID: 51}),
    ("cap_overrides", {ACCOUNT_ID: -1}), ("cap_overrides", {ACCOUNT_ID: "2"}),
    ("cap_overrides", {ACCOUNT_ID: True}), ("cap_overrides", []), ("cap_overrides", None),
    ("hosting_fee", "free"), ("hosting_fee", None),
    ("default_daily_limit_credits", 0), ("default_daily_limit_credits", 1_000_001),
    ("default_daily_limit_credits", "500"),
    ("trial_default_daily_limit_credits", 0), ("trial_default_daily_limit_credits", 1_000_001),
    ("default_monthly_limit_credits", 0), ("default_monthly_limit_credits", 10_000_001),
    ("enforcement", "off"), ("enforcement", "observe"), ("enforcement", None),
    ("overdraft_floor_credits", -1), ("overdraft_floor_credits", 2001),
    ("allowed_services", "anthropic"), ("allowed_services", ["Anthropic"]),
    ("allowed_services", ["has space"]), ("allowed_services", [5]), ("allowed_services", None),
    ("monthly_request_cap", 0), ("monthly_request_cap", 10_000_001),
    ("rate_limit_per_minute", 0), ("rate_limit_per_minute", 6001),
    ("rate_limit_burst", 0), ("rate_limit_burst", 1001),
    ("max_concurrent_requests", 0), ("max_concurrent_requests", 65),
    ("token_ttl_days", 0), ("token_ttl_days", 366),
    ("token_ttl_days", 30),   # not above the default refresh window of 30
    ("token_refresh_window_days", 0), ("token_refresh_window_days", 181),
    ("token_refresh_window_days", 90),  # not below the default ttl of 90
    ("rotate_grace_seconds", -1), ("rotate_grace_seconds", 3601),
    ("low_balance_credits", -1), ("low_balance_credits", 100_001),
    ("default_primary_model", "no-provider"), ("default_primary_model", 5),
    ("default_primary_model", "anthropic:"), ("default_fast_model", "Anthropic:model"),
    ("default_fast_model", "anthropic:has space"),
    ("host_name", ""), ("host_name", "   "), ("host_name", "x" * 41),
    ("host_name", "two\nlines"), ("host_name", None), ("host_name", 5),
    ("allowed_emails", "someone@example.com"), ("allowed_emails", ["not-an-address"]),
    ("allowed_emails", [5]), ("allowed_emails", None),
    ("allowed_emails", [f"user{i}@example.com" for i in range(201)]),
]


@pytest.mark.parametrize("key,value", OUT_OF_BOUNDS, ids=lambda v: str(v)[:32])
def test_out_of_bounds_value_is_refused(key, value):
    with pytest.raises(la.PolicyError) as exc:
        la.merge_patch({}, {key: value})
    assert exc.value.errors, "a refusal names what is wrong"
    for err in exc.value.errors:
        assert set(err) == {"loc", "msg", "type"}  # never the input value


EDGES = [
    ("max_per_account", 1), ("max_per_account", 50),
    ("cap_overrides", {ACCOUNT_ID: 0}), ("cap_overrides", {ACCOUNT_ID: 50}),
    ("hosting_fee", "standard"),
    ("default_daily_limit_credits", None), ("default_daily_limit_credits", 1),
    ("default_daily_limit_credits", 1_000_000),
    ("trial_default_daily_limit_credits", None), ("trial_default_daily_limit_credits", 1_000_000),
    ("default_monthly_limit_credits", 1), ("default_monthly_limit_credits", 10_000_000),
    ("enforcement", "account"),
    ("overdraft_floor_credits", 0), ("overdraft_floor_credits", 2000),
    ("allowed_services", []), ("allowed_services", ["anthropic", "browser-use"]),
    ("monthly_request_cap", None), ("monthly_request_cap", 1), ("monthly_request_cap", 10_000_000),
    ("rate_limit_per_minute", 1), ("rate_limit_per_minute", 6000),
    ("rate_limit_burst", 1), ("rate_limit_burst", 1000),
    ("max_concurrent_requests", 1), ("max_concurrent_requests", 64),
    ("token_ttl_days", 31), ("token_ttl_days", 365),
    ("token_refresh_window_days", 1), ("token_refresh_window_days", 89),
    ("rotate_grace_seconds", 0), ("rotate_grace_seconds", 3600),
    ("low_balance_credits", 0), ("low_balance_credits", 100_000),
    ("default_primary_model", None), ("default_primary_model", "anthropic:claude-test"),
    ("host_name", "x"), ("host_name", "x" * 40),
    ("allowed_emails", []), ("allowed_emails", ["someone@example.com"]),
]


@pytest.mark.parametrize("key,value", EDGES, ids=lambda v: str(v)[:32])
def test_value_at_the_edge_of_its_bounds_is_accepted(key, value):
    policy, stored = la.merge_patch({}, {key: value})
    assert policy.public_dict()[key] == value
    assert stored == {key: value}


def test_refresh_window_must_stay_below_the_ttl():
    with pytest.raises(la.PolicyError):
        la.merge_patch({}, {"token_ttl_days": 20})  # default window is 30
    policy, _ = la.merge_patch({}, {"token_ttl_days": 20, "token_refresh_window_days": 5})
    assert (policy.token_ttl_days, policy.token_refresh_window_days) == (20, 5)
    # The check also sees what is already stored.
    with pytest.raises(la.PolicyError):
        la.merge_patch({"token_refresh_window_days": 60}, {"token_ttl_days": 45})


def test_unknown_key_is_refused():
    with pytest.raises(la.PolicyError) as exc:
        la.merge_patch({}, {"enabled": True, "not_a_setting": 1})
    assert exc.value.errors == [
        {"loc": ["not_a_setting"], "msg": "Unknown setting", "type": "extra_forbidden"},
    ]


@pytest.mark.parametrize("patch", [None, [], "enabled", 5])
def test_patch_must_be_an_object(patch):
    with pytest.raises(la.PolicyError):
        la.merge_patch({}, patch)


def test_merge_keeps_earlier_keys_and_stores_only_what_was_set():
    _, stored = la.merge_patch({}, {"enabled": True})
    policy, stored = la.merge_patch(stored, {"max_per_account": 5})
    assert stored == {"enabled": True, "max_per_account": 5}
    assert policy.enabled is True and policy.max_per_account == 5
    # A stored key from another version is dropped at the next write.
    _, stored = la.merge_patch({"enabled": True, "added_in_a_later_version": 1}, {"max_per_account": 4})
    assert stored == {"enabled": True, "max_per_account": 4}


def test_emails_are_normalised_and_matched_without_case():
    policy, stored = la.merge_patch({}, {
        "allowed_emails": ["  Someone@Example.COM ", "someone@example.com", "other@example.com"],
    })
    assert stored == {"allowed_emails": ["someone@example.com", "other@example.com"]}
    assert policy.email_allowed("SOMEONE@example.com") is True
    assert policy.email_allowed(" other@example.com ") is True
    assert policy.email_allowed("third@example.com") is False
    assert policy.email_allowed("") is False
    assert policy.email_allowed(None) is False


def test_empty_allow_list_does_not_restrict_by_email():
    assert la.DEFAULT_POLICY.email_allowed("anyone@example.com") is True


def test_cap_overrides_apply_per_account():
    other = "00000000-0000-0000-0000-0000000000aa"
    policy, stored = la.merge_patch({}, {"cap_overrides": {ACCOUNT_ID.upper(): 10, other: 0}})
    assert stored == {"cap_overrides": {ACCOUNT_ID: 10, other: 0}}  # canonical ids
    assert policy.cap_for(uuid.UUID(ACCOUNT_ID)) == 10
    assert policy.cap_for(ACCOUNT_ID) == 10
    assert policy.cap_for(other) == 0  # 0 blocks that account
    assert policy.cap_for(uuid.uuid4()) == 3


def test_split_head():
    assert la.split_head(None) is None
    assert la.split_head("anthropic:claude-test") == ("anthropic", "claude-test")
    assert la.split_head("openai:ft:model:x") == ("openai", "ft:model:x")


# ── Policy cache ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_policy_with_nothing_stored_is_the_defaults(db_session):
    policy = await la.get_policy(db_session)
    assert policy.public_dict() == EXPECTED_DEFAULTS


@pytest.mark.asyncio
async def test_get_policy_reads_the_stored_object(db_session):
    await _store(db_session, {"enabled": True, "host_name": "Dev credits"})
    policy = await la.get_policy(db_session)
    assert policy.enabled is True
    assert policy.host_name == "Dev credits"


@pytest.mark.asyncio
async def test_get_policy_is_cached_for_thirty_seconds(db_session, clock):
    assert (await la.get_policy(db_session)).enabled is False
    await _store(db_session, {"enabled": True})

    clock.now += 29.0
    assert (await la.get_policy(db_session)).enabled is False  # still the cached one

    clock.now += 1.5
    assert (await la.get_policy(db_session)).enabled is True


@pytest.mark.asyncio
async def test_invalidate_policy_cache_takes_effect_at_once(db_session, clock):
    await _store(db_session, {"enabled": True})
    assert (await la.get_policy(db_session)).enabled is True

    await _store(db_session, {"enabled": False})
    assert (await la.get_policy(db_session)).enabled is True  # cached
    la.invalidate_policy_cache()
    assert (await la.get_policy(db_session)).enabled is False


@pytest.mark.asyncio
async def test_get_policy_fails_closed_on_a_bad_stored_row(db_session):
    await _store(db_session, {"enabled": True, "max_concurrent_requests": 10_000})
    policy = await la.get_policy(db_session)
    assert policy.enabled is False
    assert policy.max_concurrent_requests == 8


# ── Agent kind cache and helpers ──────────────────────────────────────────────


async def _local_agent(db, admin_user, account, *, status=la.STATUS_LINKED) -> Agent:
    agent = Agent(
        id=uuid.uuid4(), account_id=account.id, creator_id=admin_user.id,
        name="My Mac", slug=f"test-account-my-mac-{uuid.uuid4().hex[:6]}",
        status=status, runtime_kind=la.LOCAL_RUNTIME_KIND,
        config_overrides={"local": {"device_id": str(uuid.uuid4())}},
    )
    db.add(agent)
    await db.commit()
    return agent


@pytest.mark.asyncio
async def test_agent_kind_of_a_hosted_agent(db_session, sample_agent):
    kind = await la.agent_kind_cached(db_session, sample_agent.id)
    assert kind == la.AgentKind(is_local=False, status="running", deleted=False)
    assert la.is_local(sample_agent) is False


@pytest.mark.asyncio
async def test_agent_kind_of_a_local_agent(db_session, admin_user, account):
    agent = await _local_agent(db_session, admin_user, account)
    kind = await la.agent_kind_cached(db_session, agent.id)
    assert kind == la.AgentKind(is_local=True, status="linked", deleted=False)
    assert la.is_local(agent) is True


@pytest.mark.asyncio
async def test_agent_kind_is_cached_and_invalidated_per_agent(db_session, admin_user, account, clock):
    from datetime import datetime, timezone

    agent = await _local_agent(db_session, admin_user, account)
    other = await _local_agent(db_session, admin_user, account)
    assert (await la.agent_kind_cached(db_session, agent.id)).status == "linked"
    assert (await la.agent_kind_cached(db_session, other.id)).status == "linked"

    agent.status = la.STATUS_UNLINKED
    other.status = la.STATUS_UNLINKED
    other.deleted_at = datetime.now(timezone.utc)
    await db_session.commit()

    assert (await la.agent_kind_cached(db_session, agent.id)).status == "linked"  # cached
    la.invalidate_agent_kind_cache(agent.id)
    assert (await la.agent_kind_cached(db_session, agent.id)).status == "unlinked"
    # Invalidating one agent leaves the other entry alone ...
    assert (await la.agent_kind_cached(db_session, other.id)).status == "linked"
    # ... which then expires on its own.
    clock.now += 30.5
    assert await la.agent_kind_cached(db_session, other.id) == la.AgentKind(
        is_local=True, status="unlinked", deleted=True,
    )


@pytest.mark.asyncio
async def test_agent_kind_of_a_missing_agent_is_not_cached(db_session, admin_user, account):
    missing = uuid.uuid4()
    kind = await la.agent_kind_cached(db_session, missing)
    assert kind == la.AgentKind(is_local=False, status=None, deleted=True)
    assert missing not in la._kind_cache


@pytest.mark.asyncio
async def test_agent_kind_cache_stays_bounded(db_session, sample_agent, clock, monkeypatch):
    monkeypatch.setattr(la, "_KIND_CACHE_MAX", 3)
    for _ in range(3):
        la._kind_cache[uuid.uuid4()] = (clock.now - 1, la.AgentKind(False, "running", False))
    await la.agent_kind_cached(db_session, sample_agent.id)
    assert list(la._kind_cache) == [sample_agent.id]  # the expired entries were pruned


def test_refuse_if_local_blocks_only_local_agents(sample_agent_stub):
    hosted, local = sample_agent_stub
    la.refuse_if_local(hosted, "Start")  # no error for a hosted agent
    la.refuse_if_local(None, "Start")
    with pytest.raises(HTTPException) as exc:
        la.refuse_if_local(local, "Start")
    assert exc.value.status_code == 409
    assert exc.value.detail == {
        "code": "not_available_for_local_agent",
        "message": "Start is not available for a Luna running on a Mac.",
    }


@pytest.fixture
def sample_agent_stub():
    hosted = Agent(name="Hosted", slug="hosted", runtime_kind="fly-machine", status="running")
    local = Agent(name="My Mac", slug="my-mac", runtime_kind=la.LOCAL_RUNTIME_KIND, status="linked")
    return hosted, local


def test_iso_utc():
    from datetime import datetime, timedelta, timezone

    assert la.iso_utc(None) is None
    assert la.iso_utc(datetime(2026, 11, 22, 10, 0, 0, 999999, tzinfo=timezone.utc)) == "2026-11-22T10:00:00Z"
    assert la.iso_utc(datetime(2026, 11, 22, 10, 0, 0)) == "2026-11-22T10:00:00Z"  # naive = UTC
    plus2 = timezone(timedelta(hours=2))
    assert la.iso_utc(datetime(2026, 11, 22, 12, 0, 0, tzinfo=plus2)) == "2026-11-22T10:00:00Z"


# ── Admin API ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_settings_returns_the_defaults(admin_client):
    r = await admin_client.get(SETTINGS_URL)
    assert r.status_code == 200
    assert r.json() == {"settings": EXPECTED_DEFAULTS, "stored": {}, "updated_at": None}


@pytest.mark.asyncio
async def test_put_settings_is_a_partial_update(admin_client, db_session):
    r = await admin_client.put(SETTINGS_URL, json={"enabled": True, "max_per_account": 5})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["settings"] == {**EXPECTED_DEFAULTS, "enabled": True, "max_per_account": 5}
    assert body["stored"] == {"enabled": True, "max_per_account": 5}
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", body["updated_at"])

    # A second update changes its own key and keeps the earlier ones.
    r = await admin_client.put(SETTINGS_URL, json={"host_name": "Dev credits"})
    assert r.status_code == 200, r.text
    assert r.json()["stored"] == {"enabled": True, "max_per_account": 5, "host_name": "Dev credits"}

    r = await admin_client.get(SETTINGS_URL)
    assert r.json()["settings"] == {
        **EXPECTED_DEFAULTS, "enabled": True, "max_per_account": 5, "host_name": "Dev credits",
    }
    assert await _stored(db_session) == {"enabled": True, "max_per_account": 5, "host_name": "Dev credits"}


@pytest.mark.asyncio
async def test_put_settings_unknown_key_is_422_and_stores_nothing(admin_client, db_session):
    r = await admin_client.put(SETTINGS_URL, json={"enabled": True, "not_a_setting": 1})
    assert r.status_code == 422
    assert r.json() == {"detail": [
        {"loc": ["body", "not_a_setting"], "msg": "Unknown setting", "type": "extra_forbidden"},
    ]}
    assert await _stored(db_session) is None
    assert (await admin_client.get(SETTINGS_URL)).json()["settings"]["enabled"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("patch,bad_key", [
    ({"max_per_account": 51}, "max_per_account"),
    ({"max_per_account": "3"}, "max_per_account"),
    ({"enabled": "true"}, "enabled"),
    ({"overdraft_floor_credits": 2001}, "overdraft_floor_credits"),
    ({"enforcement": "off"}, "enforcement"),
    ({"hosting_fee": "free"}, "hosting_fee"),
    ({"allowed_services": ["Not A Slug"]}, "allowed_services"),
    ({"cap_overrides": {"not-a-uuid": 1}}, "cap_overrides"),
    ({"host_name": ""}, "host_name"),
    ({"rate_limit_per_minute": 0}, "rate_limit_per_minute"),
])
async def test_put_settings_out_of_bounds_is_422(admin_client, db_session, patch, bad_key):
    # One good key rides along: nothing may be half-applied.
    r = await admin_client.put(SETTINGS_URL, json={"low_balance_credits": 150, **patch})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert [e["loc"] for e in detail] == [["body", bad_key]]
    assert await _stored(db_session) is None


@pytest.mark.asyncio
async def test_put_settings_cross_field_rule_is_422(admin_client, db_session):
    r = await admin_client.put(SETTINGS_URL, json={"token_ttl_days": 20})
    assert r.status_code == 422
    assert "token_refresh_window_days must be less than token_ttl_days" in r.json()["detail"][0]["msg"]
    assert await _stored(db_session) is None

    r = await admin_client.put(SETTINGS_URL, json={"token_ttl_days": 20, "token_refresh_window_days": 5})
    assert r.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [[], ["enabled"], "enabled", 5, None])
async def test_put_settings_body_must_be_an_object(admin_client, db_session, body):
    r = await admin_client.put(SETTINGS_URL, json=body)
    assert r.status_code == 422
    assert await _stored(db_session) is None


@pytest.mark.asyncio
async def test_put_settings_refusal_does_not_echo_the_value(admin_client):
    r = await admin_client.put(SETTINGS_URL, json={"allowed_emails": ["canary-not-an-address"]})
    assert r.status_code == 422
    assert "canary-not-an-address" not in r.text


@pytest.mark.asyncio
async def test_settings_need_an_admin(regular_client, anon_client, db_session):
    for client, expected in ((regular_client, 403), (anon_client, 401)):
        r = await client.get(SETTINGS_URL)
        assert r.status_code == expected
        assert "settings" not in r.text
        r = await client.put(SETTINGS_URL, json={"enabled": True})
        assert r.status_code == expected
    assert await _stored(db_session) is None


@pytest.mark.asyncio
async def test_put_settings_rejects_a_cross_origin_request(admin_client, db_session):
    r = await admin_client.put(
        SETTINGS_URL, json={"enabled": True}, headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 403
    assert await _stored(db_session) is None

    from cloud.tests.conftest import TEST_SETTINGS
    r = await admin_client.put(
        SETTINGS_URL, json={"enabled": True}, headers={"Origin": TEST_SETTINGS.base_url},
    )
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_put_settings_takes_effect_at_once(admin_client, db_session, clock):
    """The switch is live for this process immediately, in both directions:
    the kill switch must not wait for the 30 s cache."""
    assert (await la.get_policy(db_session)).enabled is False  # now cached

    r = await admin_client.put(SETTINGS_URL, json={"enabled": True})
    assert r.status_code == 200
    assert (await la.get_policy(db_session)).enabled is True

    r = await admin_client.put(SETTINGS_URL, json={"enabled": False})
    assert r.status_code == 200
    assert (await la.get_policy(db_session)).enabled is False


@pytest.mark.asyncio
async def test_refused_put_leaves_the_cached_policy_alone(admin_client, db_session):
    await admin_client.put(SETTINGS_URL, json={"enabled": True})
    assert (await la.get_policy(db_session)).enabled is True
    r = await admin_client.put(SETTINGS_URL, json={"enabled": False, "max_per_account": 0})
    assert r.status_code == 422
    la.invalidate_policy_cache()
    assert (await la.get_policy(db_session)).enabled is True  # the refused patch stored nothing


@pytest.mark.asyncio
async def test_put_settings_is_audited(admin_client, db_session, admin_user):
    await admin_client.put(SETTINGS_URL, json={"enabled": True})
    await admin_client.put(SETTINGS_URL, json={"max_per_account": 5})
    await admin_client.put(SETTINGS_URL, json={"max_per_account": 500})  # refused: no audit row

    rows = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == "local_agents.settings_updated")
        .order_by(AuditLog.created_at)
    )).scalars().all()
    assert len(rows) == 2
    assert all(r.actor_user_id == admin_user.id and r.target == "local_agents" for r in rows)
    assert rows[0].before_state == {} and rows[0].after_state == {"enabled": True}
    assert rows[1].before_state == {"enabled": True}
    assert rows[1].after_state == {"enabled": True, "max_per_account": 5}
    assert rows[1].metadata_ == {"keys": ["max_per_account"]}


@pytest.mark.asyncio
async def test_put_settings_head_must_be_in_the_catalog(admin_client, db_session):
    db_session.add_all([
        GatewayModel(provider="anthropic", model="claude-big", kinds=["reasoning"], enabled=True),
        GatewayModel(provider="anthropic", model="claude-small", kinds=["summarization"], enabled=True),
        GatewayModel(provider="anthropic", model="claude-off", kinds=["reasoning"], enabled=False),
    ])
    await db_session.commit()

    for patch in (
        {"default_primary_model": "anthropic:not-in-catalog"},
        {"default_primary_model": "anthropic:claude-off"},     # disabled
        {"default_primary_model": "anthropic:claude-small"},   # wrong purpose
        {"default_fast_model": "anthropic:claude-big"},        # wrong purpose
        {"default_primary_model": "openai:claude-big"},        # wrong provider
    ):
        r = await admin_client.put(SETTINGS_URL, json=patch)
        assert r.status_code == 422, patch
        assert r.json()["detail"][0]["loc"] == ["body", next(iter(patch))]
    assert await _stored(db_session) is None

    r = await admin_client.put(SETTINGS_URL, json={
        "default_primary_model": "anthropic:claude-big", "default_fast_model": "anthropic:claude-small",
    })
    assert r.status_code == 200, r.text
    assert r.json()["settings"]["default_primary_model"] == "anthropic:claude-big"

    # The model leaves the catalog later: unrelated updates still go through,
    # and the head can be cleared.
    row = (await db_session.execute(
        select(GatewayModel).where(GatewayModel.model == "claude-big")
    )).scalar_one()
    row.enabled = False
    await db_session.commit()
    assert (await admin_client.put(SETTINGS_URL, json={"low_balance_credits": 150})).status_code == 200
    assert (await admin_client.put(SETTINGS_URL, json={"default_primary_model": None})).status_code == 200


@pytest.mark.asyncio
async def test_bad_stored_row_shows_as_off_and_can_be_repaired(admin_client, db_session):
    await _store(db_session, {"enabled": True, "max_per_account": 999})

    r = await admin_client.get(SETTINGS_URL)
    assert r.status_code == 200
    assert r.json()["settings"] == EXPECTED_DEFAULTS            # off
    assert r.json()["stored"] == {"enabled": True, "max_per_account": 999}  # shown as it is

    # An update that leaves the bad key in place is refused and names it.
    r = await admin_client.put(SETTINGS_URL, json={"host_name": "Dev credits"})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "max_per_account"]

    r = await admin_client.put(SETTINGS_URL, json={"max_per_account": 9})
    assert r.status_code == 200
    assert r.json()["settings"]["enabled"] is True
    assert r.json()["settings"]["max_per_account"] == 9
