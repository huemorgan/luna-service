# 085 — phone-tunnel: reach a Luna on a Mac from a phone, through luna.com.ai

Requested by roy (2026-12-11): use Luna Local from the phone, through the gateway, with the same
login, where the app also lists the local Lunas. "Without the gateway there is no ability to use
mobile as remote. We already need to secure that part so let's use it." On the open question of
where the connections live: "they can be hosted on several different computers, the Lunas, so I
agree, let's do it in a different service."

Companion plans: luna-mac (tunnel client, approval prompt, per-Luna switch), luna-local-core
(sign-in for tunneled requests), luna-control (the iPhone app lists and opens local Lunas).

Status: plan written, nothing built. Everything ships with the feature off.

## Problem

A Luna on a Mac listens on `127.0.0.1` only. Nothing outside the Mac can reach it, and we do not
want open ports, router setup or a VPN. luna-service already knows each Mac as a local agent
(plan 083: one row per device, a per-device token that expires and can be revoked) and already
has the phone's sign-in (PR 1: `X-Luna-Session`) and the `/a/<slug>/` proxy that puts a Luna's
web UI and API behind the account's login. But `/a/<slug>/` refuses a Mac (409), because there is
no address to forward to.

luna-service runs two uvicorn workers and may run more instances later. A connection a Mac holds
open lands on one worker; a phone request lands on any. So the open connections must live in one
place that every worker can reach by address.

## Design

```
phone / browser ──HTTPS──▶ luna-service  /l/<slug>/…      (login, membership, policy, audit)
                               │  HTTP, service secret
                               ▼
                           luna-tunnel   /t/<luna id>/…    (new service, holds the tunnels)
                               ▲  one outbound WSS per Mac, device token
                               │
                           Luna.app on the Mac ──▶ http://127.0.0.1:<port>  (the right Luna)
```

### 1. luna-tunnel, a new service (`tunnel/` in this repo)

A small FastAPI app with its own Dockerfile and its own Render web service
(`luna-tunnel`, `tunnel.luna.com.ai`, one instance, one worker, so every tunnel is in one
process). It has no database and no secrets except two shared with luna-service:
`TUNNEL_SERVICE_SECRET` (luna-service → tunnel calls) and `TUNNEL_CALLBACK_SECRET`
(tunnel → luna-service calls). It stores nothing and logs no header values and no bodies.

**Mac side: `GET wss://tunnel.luna.com.ai/connect`**, `Authorization: Bearer <device gateway
token>`. The tunnel asks luna-service who this is (`POST /api/internal/tunnel/authorize`, below)
before it accepts, and again every 60 seconds; a refusal closes the connection (4401 token dead,
4403 feature off or remote access not allowed, 4409 replaced by a newer connection of the same
device). One connection per device; a second one replaces the first.

**Frames.** Text frames are JSON control messages; binary frames carry stream data:
1 byte kind, 4 bytes stream id (big endian), payload.

| Direction | Message | Meaning |
|---|---|---|
| Mac → tunnel | `hello {protocol: 1, app_version, lunas: [{key, name, port_ok, remote}]}` | Sent first and whenever the list changes. `key` is the Luna's stable id on that Mac; `remote` is the per-Luna switch. |
| tunnel → Mac | `ready {protocol, max_streams, max_body_bytes}` | The answer to the first hello. |
| tunnel → Mac | `open {stream, luna, method, path, query, headers, viewer}` | A request for one Luna. `viewer` = `{user_id, email, client_id, client_label, client_kind}` as luna-service authenticated it. |
| both | binary `BODY` / `END` | Request body up, response body down, in chunks of at most 64 KiB. |
| Mac → tunnel | `head {stream, status, headers}` | Response start. |
| tunnel → Mac | `ws_open {stream, luna, path, query, headers, viewer}` | A websocket for one Luna. |
| Mac → tunnel | `ws_accept {stream, subprotocol?}` | The Luna took the websocket. |
| both | binary `WS_TEXT` / `WS_BIN`, `ws_close {stream, code}` | Websocket messages. |
| Mac → tunnel | `event {luna, client_id, event}` | An approval, a denial or a revoke made on the Mac, for the access log. |
| both | `reset {stream, reason}` | Either side gives up on a stream (client went away, Luna down, not approved). |
| Mac → tunnel | `refuse {stream, code}` | `not_approved`, `remote_off`, `luna_down`, `unknown_luna`. Maps to 403 / 403 / 503 / 404. |
| both | `ping` / `pong` | Every 25 seconds; two misses close the connection. |

Limits (settings of the tunnel service): 32 open streams per device, 25 MiB request body, 30
minutes idle per stream, bounded per-stream queues so a slow phone slows the Luna's response
instead of growing memory.

**luna-service side: `ANY /t/<agent id>/<luna key>/<path>`** and the websocket of the same path,
`Authorization: Bearer <TUNNEL_SERVICE_SECRET>`, the viewer in `x-luna-viewer` (JSON, base64).
Answers the Mac's response as a stream; 503 `device_offline` when no tunnel is connected;
`POST /devices {agent_ids}` says which Macs are connected and lists their Lunas;
`POST /devices/<agent id>/disconnect` cuts one off at once (unlink, revoke); `/healthz`.
A message kind the tunnel does not know is ignored, so a newer app works with an older tunnel.

Growing later: more tunnel services (`luna-tunnel-2`, …), each device pinned to one by a
`tunnel_host` the authorize call hands out and luna-service remembers. Nothing in the protocol
changes. Not built now.

### 2. luna-service

**Policy.** Four new keys in the `local_agents` settings row (plan 083, strict types, default
off): `remote_enabled` (`false`; master switch and kill switch), `remote_allowed_emails` (`[]`;
when not empty only these people), `remote_max_streams` (`32`), `remote_session_minutes` (`720`;
how long an approved phone stays approved without being used).

**Schema, migration `0025_phone_tunnel`** (additive, no backfill):

- `local_lunas`: `id`, `agent_id` (the device), `luna_key`, `name`, `slug` (unique, same rule as
  an agent's), `remote_enabled`, `last_seen_at`, `created_at`, `deleted_at`. One row per Luna on a
  Mac; the Mac's `hello` keeps it current. A Mac that never says hello has none and nothing below
  applies to it.
- `remote_clients`: `id`, `account_id`, `user_id`, `kind` (`ios` / `web`), `label`,
  `created_at`, `last_used_at`, `revoked_at`. One row per phone or browser that asked for a local
  Luna. The Mac holds the approvals; this table is for listing and revoking from the dashboard.
- `remote_access_log`: `id`, `account_id`, `agent_id`, `local_luna_id`, `client_id`, `user_id`,
  `event` (`requested`, `approved`, `denied`, `revoked`, `session_started`), `at`. No paths, no
  content.

**Internal API for the tunnel** (`cloud/api/phone_tunnel_routes.py`, bearer
`TUNNEL_CALLBACK_SECRET`, refused when the secret is unset):

- `POST /api/internal/tunnel/authorize` `{token}` → `{agent_id, account_id, limits}` or a
  refusal code. Uses the same checks, in the same order, as a model call from that Mac
  (`gateway_proxy`): token, feature on, `remote_enabled`, row linked, account active, allow list.
- `POST /api/internal/tunnel/hello` `{agent_id, lunas[]}` → upserts `local_lunas`, tombstones the
  ones the Mac no longer lists.
- `POST /api/internal/tunnel/event` `{agent_id, luna_key, client_id, event}` → writes
  `remote_access_log` (the Mac's approve / deny / revoke).

**Client identity.** A phone or browser that opens a local Luna needs an id the Mac can approve.
`POST /api/remote-clients` (session) `{kind, label}` → `{client_id, client_secret}` once; the app
keeps the secret in the Keychain and sends `X-Luna-Client: <id>.<secret>`; a browser gets the
same value in an `HttpOnly` cookie scoped to `/l/`. luna-service stores a sha256 only. A request
to `/l/` without a valid client gets one created (browser) or a 401 `client_required` (app).

**The route: `/l/<slug>/<path>`** (`cloud/api/phone_tunnel_routes.py`), all methods and the websocket.
In order: session and membership (as `/a/`); the `local_lunas` row by slug, its device row linked
and not deleted; policy `remote_enabled` and the allow list (404 for a person the policy leaves
out, so the feature is invisible); the Luna's own `remote_enabled` (403 `remote_off`); the
client; then forward to `{tunnel_host}/t/<agent id>/<luna key>/<path>` with the viewer. It has its own
forwarding function and reuses the hosted proxy's HTML path rewrite, page detection and websocket
pump as they are; `_proxy_request` is not changed, so hosted behaviour cannot move. It never sends `x-luna-proxy-secret`, cookies or the session to
the tunnel. Tunnel answers map to pages a person can read: `device_offline` → "This Mac is
offline or Luna is closed", `not_approved` → "Approve this phone on the Mac" (the page polls and
continues by itself), `remote_off` → "Remote access is off for this Luna".

`/a/<slug>/` keeps refusing a Mac exactly as today.

**Listing.** `GET /api/local-lunas` (session) → every Luna on every Mac of the account:
`{id, slug, name, device: {id, label}, online, remote_enabled, url: "/l/<slug>/"}`. `online`
comes from one call to the tunnel's `POST /devices`, cached 5 seconds. `GET /api/agents` is unchanged.

**Dashboard.** The "On your Mac" card (plan 083) lists the Mac's Lunas, each with Open (to
`/l/<slug>/`) when online and switched on, and a "Phones and browsers" list with Revoke.
Revoke marks `remote_clients.revoked_at` (refused at `/l/` at once) and is sent to the Mac on its
next request, which forgets its approval.

### 3. Who is trusted with what

- The Mac decides. A request reaches a Luna only if the Mac app has an approval for that
  `client_id` and that Luna, given by a person at the Mac. luna-service cannot approve for it.
- The tunnel never sees a session, a device token it can reuse elsewhere (it only forwards it to
  authorize), or the secret the Mac uses to sign a request in to its Luna.
- The Luna trusts only its own Mac app: tunneled requests carry a secret that the app made and
  that never leaves the Mac (luna-local-core plan).
- luna-service and the tunnel can read the traffic in passing (TLS ends at each). End-to-end
  encryption between the phone and the Mac is phase 2; the approval step already exchanges the
  ids a key exchange needs. Until then the product says so on the switch: "Messages pass through
  luna.com.ai on their way to your phone."
- A phone that reaches a local Luna can ask it to run commands on the Mac. So: off by default per
  Luna, approval per phone, approvals lapse when unused (`remote_session_minutes`), the Mac shows
  who is connected, and one click on the Mac or the dashboard cuts a phone off.

## Tests

- `tunnel/tests`: frame codec; a fake Mac and a fake luna-service around the real app: request
  and response, large and streamed bodies both ways, SSE, websocket, refusals, reset on client
  disconnect, replaced connection, re-authorization failing mid-connection, limits, ping timeout.
- `cloud/tests/test_phone_tunnel_*.py`: settings; internal API (every refusal of authorize
  matches the gateway's); hello upsert and tombstone; clients; `/l/` in order of its checks, with
  a hosted agent going through `/a/` next to every refusal; listing; dashboard routes; and that no
  secret header reaches the tunnel (canaries, as in plan 083).
- End to end, local: luna-service + tunnel + a real Luna on this Mac behind a scripted tunnel
  client; a browser at phone size opens `/l/<slug>/`, signs in, is asked for approval, chats,
  sees a streamed reply.

## Rollout

1. Merge with `remote_enabled: false`. Deploy luna-service (migration 0025 first, additive).
2. Create the `luna-tunnel` Render service and its two secrets; point `tunnel.luna.com.ai` at it.
3. `remote_enabled: true`, `remote_allowed_emails: [owner]`. Test from the owner's phone against
   the owner's Mac with the Mac app build that has the tunnel client.
4. Widen the allow list after phase 2 (end-to-end encryption) is decided.

Rollback: `remote_enabled: false` refuses every Mac's tunnel within 60 seconds and every `/l/`
request within 30. The tunnel service can be suspended without touching hosted Lunas.

## Risks

- One tunnel process is a single point for remote access only; local use and hosted Lunas do not
  depend on it. A restart drops every tunnel; Macs reconnect with backoff.
- Traffic passes through two of our services unencrypted in memory until phase 2.
- Render's free TLS and websocket idle limits: the 25 second ping keeps connections alive.
- A stolen phone session plus a stolen client secret is a remote user of the Mac's Luna until
  revoked. Mitigations are in section 3; the app adds Face ID.

- **Same origin.** `/l/<slug>/` serves a page from a Luna on a member's Mac on the luna.com.ai
  origin, as `/a/<slug>/` does for hosted Lunas. A script in that page runs with the viewer's
  luna.com.ai session. Only members of the Mac's account can open it, and a Luna's `Set-Cookie`
  for `luna_session` or `luna_client` is dropped, but a hostile Luna on a shared account could act
  as another member. Before the allow list is widened past single-person accounts, move `/l/` to
  its own origin (for example `local.luna.com.ai`) with a one-time hand-off from luna.com.ai.
- An unlinked Mac's tunnel is cut at the tunnel's next re-check (within 60 seconds), not at once;
  `/l/` refuses it at once because the row is no longer linked.

## Built so far

- `tunnel/`: the service, 35 tests.
- luna-service: policy keys, migration 0025, `cloud/gateway/phone_tunnel.py`,
  `cloud/api/phone_tunnel_routes.py` (also `GET /api/agent/local/remote`, where a Mac asks
  whether and where to connect), 32 tests in `cloud/tests/test_phone_tunnel.py`.
- Not built yet: the dashboard list (the API it needs is there), the Render service entry.

## Acceptance

- Feature off: nothing changes for hosted Lunas or for Macs; `/l/…` is a 404; the tunnel refuses.
- Feature on for the owner: the Mac shows online in `GET /api/local-lunas`; a phone browser opens
  `/l/<slug>/`, the Mac asks, after Allow the chat works with streaming; Revoke in the dashboard
  cuts it off on the next request; quitting Luna.app shows the offline page.

### End to end (2026-12-11)

`cloud/tests/test_phone_tunnel_e2e.py` runs luna-service, the real tunnel service, the Mac
app's tunnel client (luna-mac plan 010, `lunactl remote bridge`) and a stand-in Luna on
loopback ports: listing with the online mark, the question at the Mac, approval, requests as
the owner, streaming, websocket both ways, a foreign Origin refused, a second browser asking
again, revoke, and the switch at the Mac. It is skipped unless `LUNACTL` names a built lunactl.

### Dashboard and Render (2026-12-11)

- `cloud/ui/src/components/LocalLunaList.tsx`: under "On your Mac", the Lunas that can be
  opened, each with its state and an Open link to `/l/<slug>/`. Nothing shows while remote
  access is off for the account.
- `cloud/render.yaml`: the `luna-tunnel` service. Its two secrets and `CLOUD_TUNNEL_URL`,
  `CLOUD_TUNNEL_PUBLIC_URL`, `CLOUD_TUNNEL_SERVICE_SECRET`, `CLOUD_TUNNEL_CALLBACK_SECRET`
  on luna-service are set by hand at release; until then everything stays off.


## Close reasons (added after going live)

Through Render the websocket close codes the tunnel sends a Mac (4400 to 4409, 4503) arrive
as 1005, so the Mac could not tell "sign in again" from "try later". The tunnel now sends
`{"type":"bye","code":<close code>,"reason":"<short>"}` as the last text message before it
closes an accepted Mac connection, and still closes with the same code. A Mac that knows
`bye` uses its code; an older one ignores the message.
