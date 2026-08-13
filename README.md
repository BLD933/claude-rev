# Claude-Rev & OpenAI-Compatible Harness

A modular Python package and OpenAI-compatible FastAPI server proxy for the reverse-engineered `claude.ai` web API, complete with Model Context Protocol (MCP) server support.

## Usage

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
python3 run.py
```
Or with uvicorn:
```bash
uvicorn server:app --host 0.0.0.0 --port 8000
```
