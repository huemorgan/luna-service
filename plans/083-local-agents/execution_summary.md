# 083 — Execution summary (local agents)

Written 2026-11-22; the section "Merge" at the end was added on 2026-11-27. The work is on branch
`mac-app/local-agents`, cut from `ba7c254` (`origin/main`, re-checked against the remote on
2026-11-22 and again on 2026-11-27: unchanged). It is 43 commits including the one that adds this
folder. **It was merged into `main` on 2026-11-27, on the owner's approval of that day, together
with one commit that corrects a test and one that writes the record of the merge.** The feature is
off by default (`enabled: false`), so the merge changes nothing for a hosted Luna until the owner
turns it on. The longer records, one per package, are in luna-mac
`plan/005-gateway-sign-in-and-credits/execution/5a-*.md`.

The branch lives in a work clone and is kept as 43 patches (luna-mac
`patches/luna-service/0001-*.patch` to `0043-*.patch`). This file names commits by patch number;
the subject lines are the same. For the merge the branch itself was fetched from the work clone,
so the commits on `main` are the commits of the branch.

## Outcome

A Luna running in the Luna for Mac app can sign in with the account, receive a per-device gateway
token and a config bundle, and spend the account's credits through `/proxy`, always metered, under
per-device rate and credit limits. Every path that assumes a Fly machine refuses or skips such an
agent. The dashboard lists the account's Macs. Before the folder `plans/083-local-agents/` was
added the branch was `58 files changed, 11645 insertions(+), 89 deletions(-)`, of which
`cloud/tests` is `17 files changed, 7824 insertions(+)`.

## What was done, by package

| Package | Patches | What |
|---|---|---|
| 5a-1 | 0001 to 0005 | Migration `0023`; token expiry, label and single-use link id; the policy settings with their admin API; `build_local_bundle`. |
| 5a-2a | 0006 to 0011 | Mac sign-in ending on a loopback redirect; `start_local_hosting`; `POST /api/local-agents/link`. |
| 5a-2b | 0012 to 0019 | Device routes (status, config, rotate, unlink); dashboard routes (list, rename, disconnect); removal revokes tokens; admin list and revoke; usage read helpers. |
| 5a-3a | 0020 to 0027 | Hosted proxy behaviour pinned first; per-device limiter; `touch_due`; forced enforce mode; the proxy admission path; device-route bucket; discovery and connect follow the allow list. |
| 5a-3b | 0028 to 0034 | Guards on every hosted-only route, relay, router, job and the reconciler; `runtime_kind` in the usage summary. |
| 5a-4a | 0035 to 0038 | Dashboard section "On your Mac" (`cloud/ui`). |
| 5a-4b | 0039 to 0043 | Two fixes found by race tests; the PostgreSQL race tests; the vision amendment; this folder. |

## Tests

Command, from the repo root:
`./cloud/.venv/bin/python -m pytest cloud/tests -q -k "not test_refund_of_spent_credits_creates_debt_repaid_by_next_grant"`

| When | Database | Result |
|---|---|---|
| `ba7c254`, before any change | SQLite | 875 passed, 9 skipped, 1 deselected |
| after 5a-1 | SQLite | 1097 passed, 10 skipped |
| after 5a-2a | SQLite | 1187 passed, 10 skipped |
| after 5a-2b | SQLite | 1330 passed, 10 skipped |
| after 5a-3a | SQLite | 1392 passed, 10 skipped |
| after 5a-3b and 5a-4a | SQLite | 1452 passed, 10 skipped |
| after 5a-4b | SQLite | 1452 passed, 24 skipped, 1 deselected |
| after 5a-4b | SQLite plus PostgreSQL 18.7 on `localhost:5435` | 1475 passed, 1 skipped, 1 deselected |

0 failed in every run. The 24 skips without PostgreSQL are 8 in `test_billing_migrations.py`, 1 in
`test_local_agent_tokens.py` (the migration test), 14 in `test_local_agent_races.py` (all "local
Postgres (5435) not running") and 1 in `test_tenant_isolation.py` ("set ISOLATION_PG_URL to run").
With PostgreSQL only the last one is skipped: it is an existing hosted-fleet test that needs an
admin URL of its own and was left as it is.

Migration on PostgreSQL: chain to head (`0023`, 56 tables), `downgrade 0022`, `upgrade head`. After
the upgrade `gateway_tenant_tokens` has `label text`, `last_used_at timestamp with time zone`,
`expires_at timestamp with time zone`, `link_jti text`, all nullable, and
`CREATE UNIQUE INDEX uq_gateway_tenant_tokens_link_jti ... (link_jti)`; after the downgrade the four
columns and the index are gone and the table is as on `0022`; after the second upgrade it is as
after the first.

`cloud/ui`: `npm run build` passes. `npm run lint` exits 1 with `78 problems (76 errors, 2
warnings)`, the same 78 as on `origin/main`; the branch adds no lint problem. `cloud/ui` has no test
runner and none was added.

## What the race tests found

`cloud/tests/test_local_agent_races.py`, 14 tests, PostgreSQL only. Each parks the first request
after it has locked and written and before it commits, starts the second, waits until
`pg_stat_activity` shows a backend waiting on a lock, and lets the first go.

Held as designed: one sign-in code presented twice gives one Mac and one 409 `code_already_used`;
the cap on Macs holds under two links (one 409 `local_agent_limit`); two rotates leave the asking
token and one new token; a rotate behind a disconnect mints nothing (401 `token_revoked`); a
disconnect or a removal behind a rotate also kills the new token; two metered requests against a
daily limit that fits one give one 200 and one 402 `luna_daily_limit`.

Two defects found and fixed, each in its own commit:

1. Patch 0039. Two links at once on an account that has no `billing_accounts` row (an account from
   before billing existed; sign-up creates the row today) ended in an unhandled unique violation, a
   500. Link now takes the account lock inside a savepoint.
2. Patch 0040. A sign-in that waited behind a disconnect of the same Mac answered 200 with a fresh
   token while the row stayed `unlinked`, so the gateway refused the app's first call. Nothing was
   served that should not have been. Link now locks the device row and reads it again before it
   writes; a row removed meanwhile is left alone and the Mac links as a new device.

Each lock was checked by removing it and seeing tests fail: no row lock in link (2 tests fail), no
savepoint (1), no account lock in link (4), no agent lock in the device routes (4), no lock in the
dashboard disconnect (2), no `FOR UPDATE` in `lock_billing_account` (4), the tombstone written
after the revoke in removal (2).

## Not verified

- Nothing ran against the production database, Render, Fly, Stripe, Google sign-in or a real
  provider. Upstreams and the identity provider are stand-ins in every test.
- More than one worker. The policy cache, the agent-kind cache, the limiter and the `last_used_at`
  throttle are per process; every test runs one process.
- A real server closing a real connection, and a real websocket client reading close code 4409.
- The dashboard section against a running service: every state was seen against fixtures. Only
  Chrome was used.
- The real Mac app. It does not exist yet (luna-mac packages 5b and 5c).
- `scripts/rollout_image.py` and `scripts/migrate_accounts.py` were read, not run.
- The `hosting_fee: "standard"` paths on PostgreSQL. The race tests run under the default `none`.

## Open issues

1. **A stream the client stops leaves its billing hold unsettled** until reconciliation. Shared
   stream code, older than this branch, rare for a hosted agent, routine on a Mac (pressing stop).
   Needs its own plan before the feature is on for anyone but the owner.
2. **Error reports from a Mac share error groups with the hosted fleet**, marked only by
   `runtime_kind: "local"` in the event context, with no image version. Set
   `accept_error_reports: false` or teach the error pages the difference before widening.
3. **`hosting_fee: "standard"` is not ready**: a Mac at `payment_due` cannot recover, and a sign-in
   racing a disconnect can deadlock on the billing row. The default `none` has neither.
4. **`GET /api/local-agents` does not say whether this user may link.** With an allow list every
   other signed-in user sees an empty "No Macs yet" section.
5. **UI lint is red on `origin/main`** (78 problems), so "lint passes" cannot be a merge check until
   that is cleaned up separately.
6. Limits and caches are per worker: the rate ceiling is the setting times the number of workers,
   and the switch reaches another worker up to 30 seconds late.
7. Sign-in (`/auth/login?client=mac`) and link have no request limit.
8. Admin pages that list agents still show Macs next to hosted actions (which the API refuses); the
   admin page for the settings is not built.
9. The five commits of 5a-1 (patches 0001 to 0005) end with a co-author trailer; the 38 after
   them do not. Strip or keep when applying.
10. Before applying: `git fetch`, and if `origin/main` moved, re-check that migration `0023` and
    plan folder `083` are still free.

## Merge — 2026-11-27

- Approval: the owner gave it on 2026-11-27 in the chat of the Luna for Mac project (recorded at
  the top of `PLAN.md`). It covers the merge into `main` and the deploy that the push starts, with
  the feature off. It does not cover turning the feature on.
- `origin/main` still stood at `ba7c254`. `main` was moved forward over the 43 commits of the
  branch, one commit that corrects a test (next point) and the commit that writes this section.
  No commit of the branch was changed, nothing was renumbered, and there is no merge commit. The
  five commits of 5a-1 keep their co-author trailer (open issue 9). Open issue 10 was checked:
  migration `0023` and plan folder `083` were still free.
- Before the push the suite ran once more on fresh clones of `ba7c254` and of the branch, with the
  command under "Tests", no network beyond loopback and no `.env` file. On 2026-11-27 one test of
  the branch failed, without and with PostgreSQL:
  `test_billing_customer_api.py::test_usage_summary_per_luna_covers_every_live_luna`
  (`assert 75 == 575`). It books a charge two days before the first of the month and then asks for
  the range `28d`, which no longer reaches that charge from the 27th of a month on. The route is
  right; the dates of the test were not. The 44th commit ("billing tests: the per-Luna summary test
  holds on the last days of a month") asks for the range by dates and changes no other file. No
  other test of the branch was found to depend on the day of the month.
- The runs on the 44 commits (tree `2955154e`), each with 0 failed:

  | Clone | Database | Result |
  |---|---|---|
  | `ba7c254` | SQLite | 875 passed, 9 skipped, 1 deselected |
  | the 44 commits | SQLite | 1452 passed, 24 skipped, 1 deselected |
  | the 44 commits | SQLite plus PostgreSQL 18.7 on `localhost:5435` | 1475 passed, 1 skipped, 1 deselected |

  The skips are the ones named under "Tests". Migration on a scratch PostgreSQL 18.7: `upgrade
  head` (`0023`, 56 tables), `downgrade 0022`, `upgrade head`, each ending with 0; the four columns
  and the index come, go and come again as described under "Tests". The production database is
  PostgreSQL 16; the migration was not run on that version.
- `cloud/ui` at the 44th commit, in a fresh clone with Node 22: `npm run build` ends with 0.
  Between `ba7c254` and that commit nothing changes in `cloud/Dockerfile`, `cloud/render.yaml`,
  `cloud/pyproject.toml`, `cloud/uv.lock` or the two package files of `cloud/ui`, and the code
  outside the tests imports no package that the image does not already install.
- This section and the lines about the approval and the rollout in `PLAN.md` were written after
  those runs, so the pushed tree differs from the tested one in these two files only.
- What is said under "Not verified" still holds, with one change: the Mac app now exists. It was
  tried against a stand-in of this service on loopback, not against this service.
- Not done with the merge, and not covered by the approval: the feature was not turned on, and
  nothing was changed on Fly or in any setting of the service.
