# claude.ai Web API — Reverse-Engineered Endpoint Map

Source: live capture of the claude.ai web client (Chrome 150, build ts `1786484189`, client sha `57cf08ca12d745e4f66d6515ba1dae9857ebd141`) through a MITM proxy, Aug 2026. All identifiers sanitized (`{ORG}`, `{CHAT}`, `{USER}`).

## Auth model

- **Cookie-based.** The API is authenticated by the HttpOnly `sessionKey` cookie (value `sk-ant-sid02-...`; a `sessionKeyV3` cookie carries the same value).
- `routingHint` cookie (sk-ant-rh-...) is an ES256 JWT with claims `sub` (account UUID `{USER}`), `iss: claude-ai-routing`, onboarding_complete/phon e_verified/age_verified flags, `name`.
- `sessionKeyLC` / `sessionKeyV3LC` are epoch-ms timestamps, not tokens.
- `cf_clearance` + `__cf_bm` + `_cfuvid` (Cloudflare) are required for API calls; replays need the full cookie jar.
- `x-activity-session-id` header: `{ACTIVITY_SESSION}` (matches `activitySessionId` cookie).
- No `/api/oauth/*` endpoints are used by the web client (auth cookies come from Cloudflare + internal SSO).

## Endpoints observed (host: claude.ai)

| Method | Path | Purpose | Notes |
|---|---|---|---|
| POST | `/api/organizations/{ORG}/chat_conversations/{CHAT}/completion` | **Streaming chat completion (SSE)** | Core endpoint, see below |
| GET | `/api/organizations/{ORG}/chat_conversations_v2?limit=30&starred=false&consistency=eventual` | Chat list | |
| GET | `/api/organizations/{ORG}` | Org details | |
| GET | `/api/organizations/{ORG}/memory/settings` | Memory settings | |
| GET | `/api/organizations/{ORG}/memory` | Memory content | |
| GET | `/api/organizations/{ORG}/cowork_settings` | Co-worker settings | |
| GET | `/api/organizations/{ORG}/experiences` | | |
| GET | `/api/organizations/{ORG}/mcp/remote_servers_with_connection` | MCP servers | |
| GET | `/api/organizations/{ORG}/marketplaces` | | |
| GET | `/api/organizations/{ORG}/plugins` | | |
| GET | `/api/organizations/{ORG}/paused_subscription_details` | | |
| GET | `/api/organizations/{ORG}/skills` | | |
| GET | `/edge-api/bootstrap/{ORG}/app_start` | Boot bootstrap (contains account UUID + tagged_id) | |

## Completion endpoint (core)

```
POST /api/organizations/{ORG}/chat_conversations/{CHAT}/completion
```

### Request (captured verbatim structure — RE-VERIFIED live Aug 2026)

Headers:

```
Accept: text/event-stream
Content-Type: application/json
Anthropic-Client-Platform: web_claude_ai
Anthropic-Device-Id: {DEVICE_ID}          (matches anthropic-device-id cookie)
Origin: https://claude.ai
Referer: https://claude.ai/chat/{CHAT}     (https://claude.ai/new for the first message)
Cookie: <full jar: sessionKey, routingHint, lastActiveOrg, cf_clearance, __cf_bm, _cfuvid, activitySessionId, ...>
User-Agent: Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36
```

Notably absent from the captured completion request: `anthropic-client-sha` / `anthropic-client-build` / `anthropic-client-version` (those appear on other API GETs but not on the completion POST).

**Chat UUID is client-generated (UUIDv4)** — the web invents it at send time and POSTs to `/chat_conversations/{uuid}/completion`; the server creates the conversation. Verified by a fetch-hook capture: the completion URL carried a fresh uuid that had never appeared on the wire before. No `POST /chat_conversations` create call is needed.

Turn-1 body (JSON, `Content-Length: 5997` observed):

```json
{
  "prompt": "hi",
  "timezone": "Africa/Casablanca",
  "locale": "en-US",
  "model": "claude-haiku-4-5-20251001",
  "thinking_mode": "off",
  "tools": [ ... account integration tools (read_me, show_widget, artifacts_v0, repl_v0, widgets) ... ],
  "turn_message_uuids": {
    "human_message_uuid": "<UUIDv7>", "assistant_message_uuid": "<UUIDv7>"
  },
  "attachments": [], "files": [], "sync_sources": [],
  "rendering_mode": "messages",
  "create_conversation_params": {
    "name": "", "model": "claude-haiku-4-5-20251001", "include_conversation_preferences": true,
    "paprika_mode": null, "compass_mode": null, "tool_search_mode": "auto",
    "is_temporary": false, "enabled_imagine": true
  }
}
```

Follow-up turns: replace `create_conversation_params` with `"parent_message_uuid": "<uuid of the last assistant message>"` — the server keeps the thread (verified: turn 2 recalls turn-1 facts). `claude-sonnet-4-6` also sends `"effort": "low"` after `model`.

- `model` observed: `claude-haiku-4-5-20251001` (free plan default). Note the `YYYYMMDD` suffix pattern.
- `turn_message_uuids` are UUIDv7 (RFC 9562, timestamp-prefixed `019f...`); the server ECHOES `assistant_message_uuid` back as the message uuid.
- `tools` array is optional (`tools: []` accepted — verified).
- `thinking_mode: "off"` default.

### Response

SSE stream (`Content-Type: text/event-stream`). VERIFIED live format (Aug 2026) — standard Messages events, NOT the legacy `{"type":"completion"}` objects:

```
event: conversation_ready          (turn 1 only; payload is ONLY {"type":"conversation_ready"})
event: message_start               message.id = chatcompl_..., message.uuid == our assistant_message_uuid,
                                   message.parent_uuid == our human_message_uuid
event: content_block_start
event: content_block_delta         delta.type=text_delta, delta.text = incremental chunks (accumulate)
event: content_block_stop
event: message_delta               delta.stop_reason: end_turn
event: message_limit               rate-limit windows: message_limit.windows.{5h,7d} = {status, utilization, resets_at};
                                   message_limit.resolved.limit = {kind: session, percent, resets_at ISO, ...}
event: message_stop
```

- `conversation_ready` carries no conversation uuid (and no header does either) — track the uuid you generated.
- The next turn's `parent_message_uuid` is our own `assistant_message_uuid` (or the last assistant message uuid from `GET .../chat_conversations/{CHAT}?tree=True` when resuming).

## Replay / client notes (validated Aug 2026)

- **Minimal working header set: `Cookie` + `Content-Type: application/json` + `Accept: text/event-stream` + `User-Agent` (any browser-like UA).** Removing the User-Agent triggers a Cloudflare 403 managed challenge ("Just a moment...").
- `Origin`, `Referer`, `Anthropic-*` headers proven optional for completion.
- `tools` array optional; minimal body `{"prompt","timezone","locale","model","thinking_mode":"off"}` accepted.
- `Accept: application/json` is ignored — the endpoint ALWAYS returns `text/event-stream`.
- Creating a chat requires `POST /api/organizations/{ORG}/chat_conversations` with body `{"name": "..."}` (400 `name: Field required` otherwise); returns `{"uuid": ...}`.
- Response may set a fresh `__cf_bm` cookie (HttpOnly) on every request — save it for sticky sessions.
- Cloudflare challenge (403) occurs if cookies are stale or missing `cf_clearance`.
- HTTP/2: the origin (via Burp) answers with HTTP/2 — use curl `--http2 --proxy ... --cacert burp-ca.pem` or an h2-capable Python lib (stdlib `urllib` fails with `UnknownProtocol: HTTP/2` through the proxy; direct connections work).
- Client: `claude_client.py` (see usage below).

## Automated cookie export (chrome-mcp + burp-mcp)

`document.cookie` is NOT sufficient: `sessionKey`/`__cf_bm` are HttpOnly and the chrome-mcp bridge redacts cookie strings in results. Automated flow (2 MCP calls + 1 local parse):

1. In the claude.ai tab (chrome-mcp `chrome_javascript`), fire a unique-marker same-origin request so Burp captures the full Cookie header:
   ```js
   const marker = 'cookexp_' + Date.now();
   const r = await fetch('/api/organizations/{ORG}?x=' + marker,
     { credentials: 'include', headers: { 'Accept': 'application/json' } });
   return { marker, status: r.status };
   ```
2. `burp_get_proxy_http_history_regex` with `regex: <marker>` → take the request's `Cookie:` line (this includes HttpOnly cookies).
3. Convert to the client's JSON jar:
   ```bash
   echo '<full Cookie header value>' | /home/bld/claude-rev/export_cookies.sh > /tmp/claude-rev-cookies.json
   ```
   (`export_cookies.sh` parses `k=v;` pairs into a flat JSON dict; `sessionKey`/`sessionKeyV3`/`routingHint`/`cf_clearance`/`lastActiveOrg`/`activitySessionId`/`anthropic-device-id`/`__cf_bm`/`_cfuvid` sorted first). Validated: 25/25 cookies survive the round trip, incl. the fresh `__cf_bm` from the marker response.

## Sanitized identifiers

`{ORG}` = org uuid, `{CHAT}` = conversation uuid, `{USER}` = account uuid (appears as routingHint JWT `sub` and in RUM payloads), `{ACTIVITY_SESSION}` = activity session id. Do NOT copy real values into shared deliverables.
