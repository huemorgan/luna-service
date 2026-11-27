# 083 — local-agents: a Luna on the user's Mac spends the account's credits through the gateway

Mirror of the luna-service half of luna-mac `plan/005-gateway-sign-in-and-credits/PLAN.md` (part 5a).
Branch `mac-app/local-agents`, cut from `ba7c254`. This file describes the code as it is on the
branch, which differs from the first design in several places; the differences are listed where
they matter.

Status: approved. The owner approved it on 2026-11-27 in the chat of the Luna for Mac project
("Do it!", his answer to the list of what waited on his word: merging the local-model changes into
Luna, publishing the local-model plugin, and deploying the Mac sign-in changes to luna-service).
The approval covers the merge of this branch into `main` and the deploy that the push starts, with
the feature off. It does not cover turning the feature on (Rollout step 6) or anything after it.
The branch went into `main` on 2026-11-27; "Rollout" says which steps were done.

## Problem

The Luna for Mac app runs an unmodified Luna on the user's own machine. Without this work that Luna
needs provider keys the user brings. The owner wants the Mac to sign in with the luna.com.ai account
and spend the same credits as a hosted Luna, on the same bill.

A hosted Luna's gateway token sits in a machine we control. A Mac's token sits on a computer the
user controls, where anyone with access can read it. So the token must be per device, expiring,
revocable at once, limited in rate and in credits, and always metered, and nothing that assumes a
Fly machine may ever run for such an agent.

## Design

A **local agent** is a row in `agents` with `runtime_kind = "local"`, `status` `linked` or
`unlinked`, no `runtime_ref`, no `internal_url`, and the device's facts under
`config_overrides["local"]` (`device_id`, `label`, `platform`, `os_version`, `app_version`, `arch`,
`linked_at`, `linked_by`). It is found by account, kind, not deleted, and `device_id`. Hosted
behaviour is unchanged for every row whose kind is not `local`.

### 1. Policy settings (`cloud/gateway/local_agents.py`)

One row in `app_settings`, key `local_agents`, read through `get_policy(db)` with a 30 second cache
per worker process. Types are strict (no coercion), unknown keys are refused on write and ignored
on read, and a stored row that does not validate gives the defaults with the feature off.

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Master switch and kill switch. |
| `allowed_emails` | `[]` | When not empty, only these people may sign in on a Mac. At most 200. |
| `allow_trial_accounts` | `true` | `false` refuses accounts that never bought credits. |
| `max_per_account` | `3` (1-50) | Cap on Macs per account, apart from the hosted cap. |
| `cap_overrides` | `{}` | Per account id, 0-50; 0 means that account links nothing. |
| `hosting_fee` | `"none"` | `"standard"` opens a hosting period for a Mac (see Risks). |
| `default_daily_limit_credits` | `500` | Daily limit written at first link. `null` = none. |
| `trial_default_daily_limit_credits` | `200` | The same for a trial account. |
| `default_monthly_limit_credits` | `null` | Monthly limit written at first link. |
| `enforcement` | `"enforce"` | `"account"` follows the account's billing mode instead. |
| `overdraft_floor_credits` | `0` (0-2000) | A Mac is refused at this balance; no overdraft by default. |
| `honor_direct_context` | `false` | `x-luna-context: direct` from a Mac is ignored. |
| `allowed_services` | `anthropic, openai, xai, moonshot, qwen` | Only these are proxied and listed. |
| `monthly_request_cap` | `20000` | Copied onto the agent's gateway guardrail at first link. |
| `rate_limit_per_minute`, `rate_limit_burst`, `max_concurrent_requests` | `180`, `40`, `8` | Per device, per worker. |
| `token_ttl_days`, `token_refresh_window_days`, `rotate_grace_seconds` | `90`, `30`, `600` | Token lifetime, when the app should rotate, how long the old token works after a rotate. |
| `low_balance_credits` | `200` | Below this the status says `low`. |
| `default_primary_model`, `default_fast_model` | `null` | Optional `provider:model` heads for the bundle. |
| `host_name` | `"Luna credits"` | Label the runtime shows. |
| `accept_error_reports`, `accept_feedback`, `accept_chat_feed` | `true`, `true`, `false` | What a Mac's Luna may send besides model calls. |

Admin API (`require_admin`, same origin): `GET` and `PUT /api/admin/local-agents/settings`. `PUT`
is a partial update; a bad value is a 422 that names the key and never echoes the value; every
change is in the audit log as `local_agents.settings_updated`.

### 2. Schema (`cloud/alembic/versions/0023_local_agents.py`)

`revision = "0023"`, `down_revision = "0022"`. Four nullable columns on `gateway_tenant_tokens`
(`label`, `last_used_at`, `expires_at`, `link_jti`) and the unique index
`uq_gateway_tenant_tokens_link_jti`. No backfill; existing tokens keep NULL in all four and behave
as before. `downgrade` drops the index and the columns. The ORM model and
`POST_BASELINE_COLUMNS` in `cloud/db/migrate.py` carry the same four names. No new table: a local
agent uses `agents`, `agent_credit_limits` and the billing tables as they are.

### 3. Sign-in (`cloud/api/auth_routes.py`)

`GET /auth/login?client=mac&challenge=<S256, 43 chars>&port=<1024-65535>&state=<22-64 chars>`. The
web and iOS branches are untouched. Every outcome of a Mac sign-in is a 302 to
`http://127.0.0.1:<port>/luna/callback` and never sets a cookie:

- success: `?code=<hand-off code>&state=<state>`; the code is signed, lives 120 seconds, names the
  user, the account, the PKCE challenge and a one-time id (`jti`);
- `?error=unavailable` (feature off), `restricted` (not on the allow list or sign-up closed),
  `cancelled` (the identity provider returned an error), `failed` (anything else), each with `state`.

The switch is checked before the code exchange and the allow list before an account is created, so
nobody the policy refuses gets an account or a trial gift. A Mac code is refused by
`/auth/mobile/token` and an iOS code by link.

### 4. Endpoints (`cloud/api/local_agent_routes.py`)

Every refusal is `{"detail": {"code", "message"}}`.

**Link.** `POST /api/local-agents/link`, no session, body `{code, verifier, device_id, label?,
platform, os_version, app_version, arch}`. Checks in order: feature on (403
`local_agents_disabled`); code valid (400 `invalid_code`); verifier matches (400
`verifier_mismatch`); user still an active member of an active account (403 `account_unavailable`);
allow list (403 `not_allowed`); trial rule (403 `trial_not_allowed`). Then, in one transaction
serialized on the account's billing row: the code's `jti` unused (409 `code_already_used`, with the
unique index as backstop); the device is found or created under the cap (409 `local_agent_limit`
with `limit` and `devices[]`); limits are written once, with `updated_by`, so they bind for paying
accounts too; every older token of the device is revoked and one is minted with an expiry. Answer
200, `Cache-Control: no-store`: `{created, agent, account, credential, config, credits, billing,
urls}`. The token appears once, in `credential.token`.

**Device routes**, authenticated by the gateway token (`Authorization: Bearer`), served under
`/api/agent/local/` and also under `/proxy/api/agent/local/`:

| Route | Answer |
|---|---|
| `GET status` | agent, account (the person who signed in last), credential with `refresh_after` and `last_used_at`, `credits` (balance, today, month, limits, `state`), `config_version`, `server_time` |
| `GET config` | `{"config": bundle}` with `ETag`; 304 on `If-None-Match` |
| `POST rotate` | a new token with a full lifetime; the asking token works `rotate_grace_seconds` more; every other token is revoked |
| `POST unlink` | every token revoked, row `unlinked`; works with the feature off and the account suspended |

Refusals: 401 `token_missing`, `token_unknown`, `token_revoked`, `token_expired`, `agent_unlinked`,
`local_agents_disabled`; 403 `not_a_local_agent`, `account_unavailable`; 429 `rate_limited` with
`Retry-After` (a bucket of 20 at once and 60 a minute per device, shared with discovery and
connect). `local_agents_disabled` and `account_unavailable` mean "keep the token".

**Dashboard routes**, session and same origin: `GET /api/local-agents` (`{enabled, limit, agents}`),
`PATCH /api/local-agents/{id}` (rename), `POST /api/local-agents/{id}/revoke` (disconnect).
`DELETE /api/agents/{id}` removes a Mac: tokens are revoked in the same transaction as the
tombstone. Any active member may do these; changing limits (`PUT /api/billing/limits/{id}`, the
existing endpoint) needs the owner.

**Admin routes**: `GET /api/admin/local-agents?limit&offset` and
`POST /api/admin/local-agents/{id}/revoke` (audited as `local_agents.revoked`, reaches removed
devices).

**Existing endpoints that changed**: `GET /api/agents` leaves Macs out (`?include_local=1` lists
them); the hosted cap and the Mac cap do not count each other; `per_luna[]` of the usage summary
has `runtime_kind`.

### 5. Config bundle (`local_agents.build_local_bundle`)

What link and `GET config` return: `version` (a hash of the rest), the gateway base URL, the
providers the allow list names that have an active pool key, each with the env variable names the
runtime reads, the model catalog cut to those providers, and the two model heads. It never
contains a provider key, anything from the control plane's environment, or the token. A service
whose env names are not plain `..._BASE_URL` / `..._API_KEY` is left out. Tests plant a canary in
every place a real key lives and assert no canary reaches the bundle or any answer about a Mac.

### 6. Token lifecycle (`cloud/gateway/tokens.py`)

`issue_token(..., label, expires_at, link_jti)`; `verify_token` also checks the expiry;
`inspect_token` describes a token without judging it; `token_agent_id` reads only the owner so a
route can lock the agent row before it judges the token; `revoke_all_tokens`; `expire_token_by`
only brings an expiry forward; `touch_due` and `touch_token` write `last_used_at` at most once per
300 seconds per token per worker, from proxy calls only. Hosted callers pass none of the new
arguments and get the token they always got. `local_agents.unlink_agent` is the one way a Mac
loses access (unlink, disconnect, admin revoke, removal): tokens revoked, row `unlinked`, hosting
period ended.

### 7. Gateway safety (`cloud/api/gateway_proxy.py`, `cloud/gateway/local_limits.py`, `cloud/gateway/enforcement.py`, `cloud/billing/ledger.py`)

A request with a Mac's token goes through, in order: token check (a dead token of a Mac answers
401 with `token_revoked` or `token_expired` and raises no critical `gateway_auth` event; an unknown
token still does); feature on (401 `local_agents_disabled`); row linked and not deleted, read on
every request (401 `agent_unlinked`); account active (403 `account_unavailable`); the per-device
limiter (429 `local_rate_limit` or `local_concurrency_limit` with `Retry-After`); the allow list
(403 `local_service_not_allowed`, one usage row, no upstream call); then the existing flow with
`enforcement.prepare(..., local_policy=policy)`.

Under the default policy `prepare` skips the fast path and decides in enforce mode whatever the
global billing mode and the account's override say; a billing failure refuses the call (402
`billing_temporarily_unavailable`) instead of serving it unmetered; the overdraft floor is the
policy's (0); `x-luna-context: direct` is ignored. The limiter slot is released on every path,
including a stream the client closes and a response that never starts; a slot nobody released is
forgotten after 30 minutes. Limits are in process memory, so per worker.

Discovery (`GET /api/agent/gateway/services`) lists only allowed services for a Mac and connect
refuses the others; `apply_gateway_env_delta` skips a Mac; `build_gateway_env` refuses one before
it issues a token.

### 8. Guards on hosted-only paths

`local_agents.refuse_if_local(agent, feature)` raises 409
`{"detail": {"code": "not_available_for_local_agent", "message": "<feature> is not available for a Luna running on a Mac."}}`.

| Where | For a Mac |
|---|---|
| `agent_routes.py`: start, stop, retry, upgrade-check, upgrade, details | the refusal; retry is refused before the row is set to `provisioning` |
| `proxy.py`: `/a/{slug}/…`, the token-gated GET | the refusal; no wake; `__luna_ready` says "This Luna runs on a Mac. Open the Luna app."; a websocket is closed with 4409 |
| inbound relays (Telegram, WhatsApp, scheduler fire) | 404 "Unknown agent" |
| agent-token routers: WhatsApp, Telegram, scheduler, webhook | the refusal on every call |
| agent-token routers: errors, feedback, chat feed | taken or not by `accept_error_reports` (events carry `runtime_kind: "local"`), `accept_feedback` (409 when off), `accept_chat_feed` (dropped when off); all obey the switch, the account status and the device bucket |
| admin: plugin install on one agent, issue token, benchmark target | the refusal |
| provisioning (`_provision_core`, `provision_luna_for_account*`), hosting jobs (provision, suspend, teardown), `reconcile_once` | nothing is built, started, stopped or marked for a Mac; teardown still revokes tokens |

### 9. Dashboard (`cloud/ui`)

`pages/localAgents.ts` (types and rules, no React), `components/LocalAgentCard.tsx`, a section "On
your Mac" in `pages/Dashboard.tsx` below the hosted cards, fed by `GET /api/local-agents`, hidden
when the feature is off and the list is empty or the account's limit is 0. A card shows the name,
Connected (used in the last 10 minutes), Idle or Disconnected, last used, today's credits against
the daily limit, the sign-in expiry, and Rename, Edit limit (a link to the usage page), Disconnect
and Remove. It never shows a hosted action. The admin page for the settings was not built; the
admin API is the contract.

### 10. Vision

`vision/vision.md` gets the amendment proposed on this branch: the "Not a Luna API" bullet names
the local agent as the one exception, and a section "Local agents (amendment, 2026-11)" follows
"One Bill. No BYOK. Pick Any Model.". It takes effect only if the owner accepts the patch.

## Where the code differs from the first design

- `hosting_fee: "standard"` uses a new `start_local_hosting`; the existing `start_hosting` would
  have queued machine provisioning for a Mac.
- The proxy trusts the cached agent kind only for "is this a Mac"; status, deletion and the
  account are read on every request.
- The limiter runs before the allow list, so a refused service still spends rate allowance.
- Unlink and disconnect work with the feature off and the account suspended.
- A removed Mac ends as `unlinked` plus tombstone, not `stopped`.
- Feedback switched off answers 409 instead of pretending success.
- Per-device usage numbers come from rated charges joined to their first attempt, not from the
  usage summary's per-agent meter.
- Link locks and re-reads the device row before it writes, and takes the account lock inside a
  savepoint (both found by the PostgreSQL race tests, see the execution summary).
- No admin page; no `can_link` field in `GET /api/local-agents`.

## Tests

`cloud/tests/test_local_agent_*.py`, ten files: settings, tokens, bundle, sign-in, link, devices,
dashboard, gateway, guards, races. On SQLite the suite is 1452 passed, 24 skipped; with a
PostgreSQL on `localhost:5435` the migration tests and the race tests run too (counts in the
execution summary). The race tests are PostgreSQL only: each parks one request inside its
transaction and waits until `pg_stat_activity` shows the other waiting on a lock.

Hosted behaviour is pinned by tests added to `cloud/tests/test_gateway.py` before the proxy changed
(patch 0020) and by a hosted `sample_agent` going through next to every refusal.

## Rollout

Steps 2 to 4 were done on 2026-11-27, on the approval at the top of this file; what was done is
written below the list. Step 5 follows the deploy. Steps 6 to 8 are not done and stay the owner's.

1. Review the patches, this plan, the execution summary and the vision amendment.
2. Confirm in the Render dashboard: `CLOUD_BASE_URL` is `https://luna.com.ai` (every bundle URL is
   built from it); `CLOUD_BILLING_WORKER` is not `0` (holds are settled by the worker); billing is
   seeded and Stripe checkout is usable if the global billing mode is `off`.
3. `git fetch origin`; rebase on `origin/main`; renumber migration `0023` and this folder if either
   number was taken; rerun the suite with PostgreSQL; re-export the patches.
4. Merge to `main`. Render deploys; `python -m cloud.db.migrate` applies the migration before the
   new code starts. It adds nullable columns and one unique index on a small table; old code
   ignores them.
5. The feature is off. Check: a hosted Luna still answers; `/auth/login?client=mac&…` ends on the
   loopback with `error=unavailable`; no new `gateway_auth` error group.
6. `PUT /api/admin/local-agents/settings` with `{"enabled": true, "allowed_emails": ["<owner>"]}`.
7. Link the owner's Mac with the real app, send one message, check the usage page and the
   dashboard card.
8. Widen `allowed_emails` only after the open issues marked "before anyone but the owner" in the
   execution summary are decided.

What was done on 2026-11-27:

- Step 1 is the owner's and is not claimed here.
- Step 2: `CLOUD_BASE_URL` is `https://luna.com.ai`, and `CLOUD_BILLING_WORKER` is not set, so the
  worker runs by its default. Both were read through Render's API. Billing seeding and Stripe
  checkout matter from step 6 on and were not looked at.
- Step 3: `origin/main` still stood at `ba7c254`, so nothing was rebased or renumbered. The suite
  ran again on fresh clones, without and with PostgreSQL; the numbers are in the execution summary.
  That run found one test of this branch that fails from the 27th of a month on, because of its
  own date arithmetic. One commit on top of the 43 corrects that test and changes no other file.
- Step 4: `main` was moved forward over those 44 commits and the one that writes this record.
- Step 5 follows the deploy at once. Its result is recorded in luna-mac
  `plan/005-gateway-sign-in-and-credits/execution/`, not here: a second push to `main` would
  deploy a second time.

Rollback: `{"enabled": false}` refuses every Mac within 30 seconds per worker and leaves hosted
Lunas alone; `POST /api/admin/local-agents/{id}/revoke` ends one device at once; reverting the
merge leaves the migration in place (harmless to old code), and `downgrade` exists.

## Risks

- A token on a user's computer can be copied. It is limited to the allowed services, the device's
  rate and credit limits, and the account's credits; it expires; it is revoked by a new sign-in,
  from the dashboard or by an admin; a stolen token that rotates is cut off by the next sign-in.
- Limits and both caches are per worker. With two workers the rate ceiling is up to twice the
  setting and the kill switch reaches the other worker up to 30 seconds late. Token revocation is
  read from the database on every call and is immediate.
- A stream the client stops leaves its billing hold unsettled until reconciliation. This is in the
  stream code shared with hosted agents and predates this work; on a Mac, pressing stop does it
  every time. It needs its own plan.
- `hosting_fee: "standard"`: a Mac whose renewal cannot be paid is refused (402) and cannot recover
  by itself, and a sign-in racing a disconnect can deadlock on the billing row (PostgreSQL aborts
  one of the two). Do not use `standard` before a plan covers both.
- Error reports from a Mac land in the same error groups as the hosted fleet, marked only by
  `runtime_kind: "local"` in the event context and with no image version.

## Acceptance

- Suite green on SQLite and with PostgreSQL; migration up, down and up on PostgreSQL; `cloud/ui`
  builds; no new lint problem.
- With the feature off, hosted behaviour is unchanged and a Mac sign-in ends with
  `error=unavailable`.
- With the feature on for the owner: a Mac links, a model call debits the account and shows under
  the Mac on the usage page, the daily limit refuses with `luna_daily_limit`, Disconnect in the
  dashboard makes the next call answer 401.
