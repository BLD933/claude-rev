# Claude-Rev & OpenAI-Compatible Harness

A modular Python package and OpenAI-compatible FastAPI server proxy for the reverse-engineered `claude.ai` web API, complete with Model Context Protocol (MCP) server support.

## Usage (local)

### 1. Cookie Jar Management
Refresh your session cookie jar from `fetch_cookies.sh`:
```bash
python3 -m claude_rev --refresh
```

### 2. Interactive REPL
```bash
python3 -m claude_rev
```
Commands inside REPL: `/help`, `/model <alias>`, `/mcp status`, `/tools on`, etc.

### 3. OpenAI-Compatible Server Proxy
Run the FastAPI server (maps `/v1/chat.completions` and `/v1/models` to claude.ai with SSE streaming support):
```bash
pip install -r requirements.txt
python3 run.py
```
Or with uvicorn:
```bash
uvicorn server:app --host 0.0.0.0 --port 8000
```

### 4. Tool calling (opencode / OpenAI clients)
The proxy supports OpenAI `tools` end-to-end:

- Your `tools` are advertised to claude.ai as text-protocol `TOOL:name({...})`
  calls (claude.ai's built-in sandboxed tools are explicitly disabled since they
  don't run on the user's machine).
- When claude.ai emits a `TOOL:` line, the proxy returns real OpenAI
  `tool_calls` in the response (`finish_reason: "tool_calls"`) — non-streaming
  and streaming.
- Feed the tool result back as a `role: "tool"` message; the proxy forwards it
  as `[Tool result]:` on the same claude.ai thread.
- When tools are present, the client's system message is replaced with a
  neutral one + the `TOOL:` contract. This avoids claude.ai refusing the tool
  protocol because the client's system prompt impersonates another product.
- If the model still refuses to use the tools (detected via known refusal
  phrases), the proxy nudges it once on the same thread and re-parses before
  giving up.
- Conversation state (claude.ai `chat_id`/parent uuid) is tracked in memory so
  multi-turn memory and tool loops work across stateless HTTP requests. Idle
  sessions expire after 1h (capped at 64).

```bash
curl -s localhost:8000/v1/chat/completions -H 'Content-Type: application/json' -d '{
  "model": "sonnet",
  "messages": [{"role": "user", "content": "Run: echo hi"}],
  "tools": [{"type": "function", "function": {
     "name": "bash",
     "description": "Run a shell command",
     "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}}}}
  ]
}'
# -> choices[0].message.tool_calls = [{"function": {"name": "bash",
#     "arguments": "{\"cmd\": \"echo hi\"}"}}]
```

---

## Deploying (hosted, multi-user)

The server is designed to run 24/7 on any host (Render/Railway/Fly.io/VPS) while
cookie refresh stays on *your* workstation. Three things are wired up to make
this work:

### A. Configurable cookie jar + live reload
The jar path is read from the environment on **every request** — pushing an
updated jar needs no restart.

| Env var | Purpose | Default |
|---|---|---|
| `CLAUDE_REV_JAR` | single jar path | `/tmp/claude-rev-cookies.json` |
| `CLAUDE_REV_JARS` | comma-separated pool paths (wins over dir) | — |
| `CLAUDE_REV_JAR_DIR` | dir scanned for `*.json` jars (pool) | `/tmp/claude-rev-jars` |
| `CLAUDE_REV_ADMIN_TOKEN` | bearer token for `/admin/*` | empty = no auth |
| `CLAUDE_REV_PORT` | listen port | `8000` |

### B. Account pool (round-robin + automatic rotation)
Set `CLAUDE_REV_JARS` (or drop `*.json` jars into `CLAUDE_REV_JAR_DIR`) for
multiple claude.ai accounts. Requests are load-balanced round-robin; an account
that returns **403** (invalid session / tier / Cloudflare) or **429** (rate
limit) is marked *unhealthy* and skipped for the rest of the cycle.

```bash
CLAUDE_REV_JARS=/data/jars/acct-1.json,/data/jars/acct-2.json python3 run.py
```

### C. Offline session keeper (`push_jar.sh`)
`fetch_cookies.sh` needs a logged-in claude.ai browser, which the server won't
have. Run this on your workstation in a loop: it refreshes the jar from the
browser and pushes it to the server — the server picks it up live.

```bash
CLAUDE_REV_SERVER=https://your-host:8000 \
CLAUDE_REV_ADMIN_TOKEN=secret \
CLAUDE_REV_WATCH=3600 \
./push_jar.sh
```
`CLAUDE_REV_JAR_NAME` (e.g. `acct-1.json`) selects the pool slot to overwrite.
Admin endpoints: `POST /admin/update-jar` (bearer auth) and `GET /admin/health`.

### Docker
```bash
docker build -t claude-rev .
docker run -d -p 8000:8000 \
  -e CLAUDE_REV_ADMIN_TOKEN=secret \
  -v claude-rev-jars:/data/jars \
  claude-rev
```

### Pointing opencode (or any OpenAI client) at it
```json
{
  "provider": {
    "claude-rev": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Claude Rev",
      "options": { "baseURL": "https://your-host:8000/v1" },
      "models": {
        "sonnet": { "name": "Claude Sonnet 4.6" },
        "haiku":  { "name": "Claude Haiku 4.5" },
        "opus":   { "name": "Claude Opus 4.7" }
      }
    }
  }
}
```

---

## Notes
- Reverse-engineered from the claude.ai web API; **not affiliated with Anthropic**.
- Hosting relies on your claude.ai session(s) — expect Cloudflare/rate-limit
  behaviour and keep the jar fresh. One account = one rate-limit budget; a pool
  of accounts spreads the load (still at your own risk vs. claude.ai ToS).
- Remaining unimplemented areas use shims; some behaviour may differ from the
  official API.