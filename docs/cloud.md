# agentring cloud (hosted mode)

agentring stays self-hosted and free. **agentring cloud** is the same software run by
the maintainer for people who don't want to run a server: install the app, sign in on
the web, scan a QR code, add one MCP URL to your agent. No Firebase project, no VPS,
no LiveKit, no voice API key.

Three pieces, two repositories:

| Piece | Where | License |
|---|---|---|
| **Hub mode** of the relay: many isolated tenants in one relay process | this repo, `relay/src/hub/` | Apache-2.0 |
| **Remote MCP server** (Streamable HTTP) with hosted voice AI | this repo, `daemon/` (`agentring mcp-http`) | Apache-2.0 |
| **Control plane**: landing, waitlist, accounts, dashboard, Stripe billing | private repo `agentring-cloud` | proprietary |

Hub mode and the remote MCP server are useful on their own to self-hosters (a team
relay with one tenant per person; one MCP URL instead of a local daemon).

```
 phone app ──https──▶  /t/{tenant_id}/v1/...  ┐
 agent (daemon) ─────▶ /t/{tenant_id}/v1/...  ├─ relay in hub mode ── tenants/{id}/relay.db
 control plane ──────▶ /admin/v1/...          ┘        │ shared FCM + LiveKit
 LiveKit ────────────▶ /v1/livekit/webhook (routed by room name)
 agent (MCP client) ─▶ /mcp  ── agentring mcp-http ── /t/{tenant_id}/v1/... (tenant API key)
```

## Hub mode (relay)

Enabled with `AGENTRING_HUB=1`. Each tenant is a full relay instance (its own SQLite
file, relay id, JWT secret, API key, event log, calls) mounted under a path:

- **Tenant base URL:** `{AGENTRING_PUBLIC_URL}/t/{tenant_id}`. Everything under it is
  the normal relay API from `protocol/relay.openapi.yaml`, with one difference: the API
  key, which agents hold, pairs only the account's first phone and removes none (`403`);
  the control plane does it through the admin API. The QR code's
  `relay_url` is the tenant base URL, so the app and the daemon need no changes.
- **Tenant id:** `tnt_` + ULID (`^tnt_[0-9A-HJKMNP-TV-Z]{26}$`).
- **Data:** `{AGENTRING_DATA_DIR}/hub.db` (tenant registry, usage) and
  `{AGENTRING_DATA_DIR}/tenants/{tenant_id}/relay.db`.
- **Shared services:** one FCM project (the operator's; `push_config` comes back in
  the pair response as today) and one LiveKit server. LiveKit room names are
  `{tenant_id}.{call_id}`; the hub receives the LiveKit webhook at
  `/v1/livekit/webhook` and hands it to the tenant named in the room.
- **Tenants are loaded lazily** on first request and unloaded after 15 min without
  requests, open sockets or open calls. `GET /admin/v1/tenants/{tid}` doesn't load a
  tenant or count as a request: polling it keeps nothing in memory. On start the hub loads the tenants that have a
  ringing or active call, so their timers keep running.
- **Disabled tenant:** every tenant request gets `403 tenant_disabled`.
- **No tenant-less API:** `/v1/*` (other than the LiveKit webhook) answers 404 in hub mode.
- **Request rate per tenant:** every request and WebSocket upgrade under `/t/{tenant_id}`
  takes a token from that tenant's bucket (`AGENTRING_HUB_RATE_BURST`, default 300,
  refilled at `AGENTRING_HUB_RATE_PER_S`, default 20 per second; `0` = no limit). An empty
  bucket gets `429 rate_limited` with `Retry-After` (seconds) before the request reaches
  the tenant's routes. Requests without a credential that works for the tenant (e.g.
  `POST /v1/pair`, or a revoked phone retrying) take from a bucket of the same size for
  that tenant and client address, so they can't use up what the tenant's agent and phones
  have; only existing tenants get buckets. A proxy in front with limits per address should
  leave room for about 200 requests at once: opening the app marks every unread message as
  read.
- **Retention (optional):** `AGENTRING_RETENTION_DAYS=N` deletes messages, events and
  finished calls older than N days, when a tenant loads and then hourly while it is
  loaded (also on a self-hosted relay). Calls answered in the current UTC month are kept
  until the month is over (they count against `call_seconds_per_month`). Unset or `0`
  (the default) keeps everything.

| Variable | Default | Meaning |
|---|---|---|
| `AGENTRING_HUB_RATE_PER_S` | `20` | Requests per second a tenant may make on average (`0` = no limit) |
| `AGENTRING_HUB_RATE_BURST` | `300` | Requests a tenant may make at once |
| `AGENTRING_RETENTION_DAYS` | unset (off) | Delete messages, events and finished calls older than this |
| `AGENTRING_HUB_MCP_TOKEN_FILE` / `AGENTRING_HUB_MCP_TOKEN` | unset | Scoped admin token for `mcp-http` (see [Admin API](#admin-api)) |

### Limits (quotas)

Per tenant, set by the admin API; `null` = unlimited. A tenant created without
`limits`, or without some of them, gets small finite defaults for the missing ones:
`{max_devices: 1, call_seconds_per_month: 600, messages_per_day: 100}`. To lift a limit,
send `null` for it explicitly. (The control plane always sends all three.)

| Limit | Enforced at | Error |
|---|---|---|
| `max_devices` | `POST /v1/pair` (active, non-revoked devices) | `402 quota_exceeded` |
| `call_seconds_per_month` | `POST /v1/calls`, and an active call is ended (`end_reason: "quota"`) when it runs out | `402 quota_exceeded` |
| `messages_per_day` | `POST /v1/messages` (agent and user messages, UTC day) | `402 quota_exceeded` |

Call seconds = answered time (`answered_at` → `ended_at`) of the tenant's calls in the
current UTC calendar month. While a call is active, `GET /v1/calls/{call_id}` also gives
`time_left_ms`, how long it can still last; the voice AI tells the user about 40 s before
the cut (`Prompts.minutes_low`).

### Voices and call time

`AGENTRING_VOICES` on the relay (e.g. `ara:female,eve:female,leo:male,rex:male,sal:neutral`)
lists the voices users may pick; they must be voices of the provider `mcp-http` uses. The
phone sets the pick with `PATCH /v1/settings`, the control plane with the admin `PATCH`;
`GET /v1/status` returns `voice` and `voices`, and `call_time` (`used_s`, `limit_s`,
`resets_at`) on plans with a call-time limit, which the apps show as minutes left.
`AGENTRING_VOICE_SAMPLE_URL` (an https URL template with `{voice}` and `{lang}`, `en` or
`es`) adds `voice_sample_url`, so the dashboard and the apps can play each voice. The
hosted samples are mp3 files from xAI's text-to-speech API, served by the control plane.

### Admin API

`Authorization: Bearer {admin token}` (`AGENTRING_HUB_ADMIN_TOKEN_FILE`, or
`AGENTRING_HUB_ADMIN_TOKEN`; at least 32 characters). Only meant for the control
plane on an internal network: requests that came through the public proxy
(`X-Forwarded-For` present) get 404, like the LiveKit webhook. Errors use the relay's
`{"error": {"code", "message"}}` shape.

- **Scoped MCP token (optional):** `AGENTRING_HUB_MCP_TOKEN_FILE` or
  `AGENTRING_HUB_MCP_TOKEN` (at least 32 characters, different from the admin token) is
  accepted only on the three calls `agentring mcp-http` makes:
  `GET /admin/v1/tenants/{tid}`, `POST /admin/v1/resolve-key` and
  `POST /admin/v1/tenants/{tid}/agent-tokens`. Every other admin route answers it like a
  wrong token (`401 unauthorized`). Give `mcp-http` this token as its
  `AGENTRING_HUB_ADMIN_TOKEN_FILE` / `AGENTRING_HUB_ADMIN_TOKEN` (no daemon change), so
  the internet-facing MCP server can't create, change or delete tenants, rotate keys,
  pair phones or revoke them; keep the full admin token for the control plane only.
- **Failed authentication** is logged (`warn`, with the source address and route,
  never the token) and limited per source address: after 10 failures, one more attempt
  every 6 s; meanwhile every request from that address, even with the right token, gets
  `429 rate_limited` with `Retry-After`. The admin API authenticates before parsing the
  body.
- **Audit log:** successful mutating calls are logged at `info` with method, route,
  status and tenant id (no keys or tokens); `resolve-key` and `agent-tokens` at `debug`.

```
Limits  = { max_devices: int|null, call_seconds_per_month: int|null, messages_per_day: int|null }
Usage   = { month: "2026-11", call_seconds: int, calls: int, messages_today: int, devices: int }
Tenant  = { tenant_id, base_url, agent_name, limits: Limits, disabled: bool, priority: bool, created_at: ms, usage: Usage,
            voice: string|null, voices?: VoiceOption[] }   # voices: AGENTRING_VOICES, when set
```

| Method & path | Body | Response |
|---|---|---|
| `POST /admin/v1/tenants` | `{agent_name?, limits?, priority?}` | `201 {tenant: Tenant, api_key}` — the key is shown only here and on rotation |
| `GET /admin/v1/tenants/{tid}` | | `200 Tenant` |
| `PATCH /admin/v1/tenants/{tid}` | `{agent_name?, limits?, disabled?, priority?, voice?}` (limits merge per field; `voice`: one of `voices`, or null for the default) | `200 Tenant` |
| `POST /admin/v1/tenants/{tid}/api-key` | | `200 {api_key}` (old key and its agent tokens stop working at once; every agent WebSocket, also one still replaying history, is closed with 4401) |
| `DELETE /admin/v1/tenants/{tid}` | | `204` (data deleted) |
| `POST /admin/v1/tenants/{tid}/pairing-tokens` | `{ttl_s?}` | `201 PairingToken` (same shape as `/v1/pairing-tokens`) |
| `POST /admin/v1/tenants/{tid}/agent-tokens` | `{ttl_s?}` (30–3600, default 600) | `201 {agent_token: "at_…", expires_at: ms}` |
| `GET /admin/v1/tenants/{tid}/devices` | | `200 {devices: Device[]}` |
| `DELETE /admin/v1/tenants/{tid}/devices/{device_id}` | | `204` |
| `POST /admin/v1/resolve-key` | `{api_key}` (an API key or an agent token) | `200 {tenant_id, base_url}` (plus `expires_at: ms` for an agent token), `404 not_found`, or `403 tenant_disabled` |

**Priority** (`priority`, default `false`; tenants from before the field have `false`)
marks a tenant for the reserved voice slots of `mcp-http`. Only the full admin token can
set it (create or `PATCH`); the scoped MCP token can only read it with `GET`.
The control plane sets `priority: true` on paying tenants; `mcp-http` keeps
`AGENTRING_MCP_RESERVED_PRIORITY_CALLS` (default 1) of its `AGENTRING_MCP_MAX_CALLS` for them.
Of the other slots, the last free one is not for a tenant without priority that has had 8 or more
unanswered calls in the past hour: a call holds its slot while it rings.

**Agent tokens** let the control plane act as a tenant's agent without keeping its API
key (e.g. "send me a test message" / "call me now" buttons): `Authorization: Bearer at_…`
works on the tenant's relay API and on `agentring mcp-http` exactly like the key, quotas
included, until it expires. Only their SHA-256 is kept, in memory: rotating the key,
deleting the tenant or restarting the relay revokes them. A tenant has at most 50 live
agent tokens; issuing another drops its oldest.

## Remote MCP server

`agentring mcp-http` serves the same tools as `agentring mcp` (`send_message`,
`get_replies`, `call`, `status`) over MCP Streamable HTTP at `POST /mcp`.

- **Auth:** `Authorization: Bearer ak_…` (the tenant's relay API key, or an agent token
  `at_…` from the admin API, which is also what [OAuth](#oauth-chatgpt-claudeai-connectors)
  clients get as their access token); anything else gets `401` with
  `WWW-Authenticate: Bearer realm="agentring"`. With `AGENTRING_OAUTH_RESOURCE_METADATA`
  set, the challenge also names the protected-resource metadata:
  `Bearer realm="agentring", resource_metadata="<url>"` (and `, error="invalid_token"` when
  a token was sent but refused).
- **Which relay:** with `AGENTRING_HUB_ADMIN_URL` + admin token
  (`AGENTRING_HUB_ADMIN_TOKEN_FILE` or `AGENTRING_HUB_ADMIN_TOKEN`), the key is resolved
  to `{tenant_id, base_url}` with `POST /admin/v1/resolve-key` (positive answers cached
  5 minutes by a hash of the key, an agent token never past its `expires_at`; `404` →
  `401` to the client; the hub unreachable or
  refusing the admin token → `503`). The admin URL must be the relay's internal
  address (the admin API hides from proxied requests). If `AGENTRING_RELAY_URL` is also
  set, tenants are reached at `{AGENTRING_RELAY_URL}/t/{tenant_id}` (internal) instead
  of the public `base_url`. Without a hub, every key is checked against the one relay
  in `AGENTRING_RELAY_URL` with `GET /v1/status` (self-hosted).
- **Voice:** `call` runs the voice AI on the server (provider and key from the server's
  environment, as for `agentring call --ai`; the call's `voice` picks `male`, `female` or one
  of that provider's voices, and `caller_name` the name the phone shows; without `voice`, the
  voice the user picked in the app or on the dashboard, from the relay's `GET /v1/status`), with a global cap on concurrent calls
  (`AGENTRING_MCP_MAX_CALLS`, default 4; over it the tool error is `busy`). The
  relay's own one-call-per-tenant rule still applies. `agents.yaml` is never used.
  A `call` requested with an agent token runs with a fresh agent token of its own (1 h,
  minted through the admin API, never sent to the client or logged), so the voice AI can
  still follow the call, end it and leave the missed-call message when the client's
  token expires mid-call; if the hub can't mint one, the request's token is used.
- **Plan limits:** a `quota_exceeded` tool error ends with "The user's agentring plan
  limit is reached" and, with `AGENTRING_UPGRADE_URL` set, the link to upgrade; a call
  the relay ended for minutes (`end_reason: quota`) returns a `note` saying so. Shortly
  before that cut, the voice AI says the minutes are running out and, with
  `AGENTRING_UPGRADE_URL` set, names the site to get more.
- **Long requests:** `call` and a waiting `get_replies` answer as `text/event-stream`
  with an SSE keep-alive comment every 15 s.
- **State:** per tenant, the daemon's usual SQLite mirror (`Store`, synced with the
  REST events API) in `{AGENTRING_MCP_DATA_DIR}/tenants/{tenant_id}.db`; it records
  which replies `get_replies` already returned, shared by all the tenant's sessions.
  When a tenant is deleted, its mirror goes too: as soon as a request finds the tenant
  gone, or else at the next hourly sweep (`AGENTRING_MCP_SWEEP_S`, 0 = off), which asks
  `GET /admin/v1/tenants/{tid}` for each mirror on disk. Only that call's own
  `404 Tenant not found` deletes anything; a network error, a 5xx or any other 404
  leaves the mirror and stops the sweep until the next one.
- **Sessions:** `Mcp-Session-Id` from `initialize`, in memory (a restart means
  clients re-initialize; the per-tenant state is on disk). `DELETE /mcp` ends one. A
  tenant has up to 100: a new one replaces its own oldest idle session, never another
  tenant's.
- **Limits**, so that one tenant can't take the server from the others: 32 messages in
  a batch (`400`); 16 tool calls running at once per tenant
  (`AGENTRING_MCP_MAX_INFLIGHT`; `429` with `Retry-After`); 512 connections in all
  (`AGENTRING_MCP_MAX_CONNECTIONS`; `503`) and 32 with a request open per tenant
  (`AGENTRING_MCP_MAX_TENANT_CONNECTIONS`; `429`); 8 MiB in a response (a JSON-RPC
  error instead); and a client that stops reading is cut off after 30 s.
- Install in Claude Code:
  `claude mcp add --transport http agentring https://{domain}/mcp --header "Authorization: Bearer ak_…"`

All options: [agents.md](agents.md#remote-mcp-http).

## OAuth (ChatGPT, claude.ai connectors)

ChatGPT custom connectors (and so ChatGPT dots) and claude.ai custom connectors take an
MCP URL and sign the user in with OAuth; they can't send a fixed `Authorization` header.
On agentring cloud the **control plane is the OAuth 2.1 authorization server** (MCP
authorization spec), and `mcp-http` stays the resource server without any new token
validation:

- **Issuer** `https://agentring.io`. Metadata: `/.well-known/oauth-authorization-server`
  (RFC 8414) and `/.well-known/oauth-protected-resource` and
  `/.well-known/oauth-protected-resource/mcp` (RFC 9728, resource `https://agentring.io/mcp`).
  `mcp-http` runs with
  `AGENTRING_OAUTH_RESOURCE_METADATA=https://agentring.io/.well-known/oauth-protected-resource/mcp`,
  so its `401` tells the client where to start.
- **Clients** register themselves: `POST /oauth/register` (RFC 7591), public clients only
  (`token_endpoint_auth_method: none`), redirect URIs https (or http on localhost).
- **Authorization:** `GET /oauth/authorize`, code flow with PKCE `S256` required, the
  `resource` parameter (RFC 8707) accepted. The user signs in to agentring.io if needed
  (magic link or Google) and allows or denies the client on a consent page.
- **Tokens:** `POST /oauth/token` with `authorization_code` (single-use codes valid 60 s,
  stored hashed, PKCE checked; a code used twice revokes the connection it opened) or
  `refresh_token` (rotated on every use; the replaced one still works for 60 s, so a client
  whose response got lost can retry). A connection unused for 180 days is dropped.
  `POST /oauth/revoke` (RFC 7009) disconnects the client.
- **Access token = a hub agent token** (`at_…`, 1 h) minted for the account's tenant
  through the admin API. `mcp-http` and the relay already accept those, quotas included.
  Refresh tokens live only in the control plane's database, hashed, tied to the account and
  the client. Disconnecting an app on the dashboard stops its refreshes at once; an access
  token already issued keeps working until it expires (at most 1 h). Deleting the account
  deletes the tenant, which ends every token at once.
- Agent tokens are kept in the relay's memory: a relay restart or an API key rotation
  revokes every access token. `mcp-http` then answers `401` (with OAuth on, also for a
  token the relay refused during a request, except a phone call, whose result is
  returned), and clients refresh.

## Control plane (private repo)

Landing page with waitlist and pricing, magic-link sign-in, one tenant per account
(created on first sign-in through the admin API), dashboard (QR pairing, devices,
API key rotation, MCP install command, usage vs. plan), Stripe Checkout + customer
portal + webhook that sets the tenant's limits.

### Plans

| | Free | Pro — $12/month plus tax |
|---|---|---|
| Phones | 1 | 5 |
| Call minutes / month (incl. hosted voice AI) | 10 | 100 |
| Messages / day | 100 | 2000 |
| Self-hosted | always free, no limits | |

Limits as admin-API values — Free: `{max_devices: 1, call_seconds_per_month: 600,
messages_per_day: 100}`; Pro: `{max_devices: 5, call_seconds_per_month: 6000,
messages_per_day: 2000}`.

## Deploy

One Coolify project: relay (hub mode), LiveKit, `agentring mcp-http` and the control
plane, on one hostname: `/t/*`, `/v1/livekit/webhook` (internal only) → relay;
`/rtc*` → LiveKit; `/mcp` → MCP server; everything else → control plane.
