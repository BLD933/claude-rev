"""OpenAI-compatible server harness for claude-rev (claude.ai).

Maps /v1/chat/completions and /v1/models onto claude.ai, with:

* Tool calling — OpenAI `tools` are advertised to claude.ai via the package's
  `TOOL:name({...})` text protocol, parsed back into OpenAI `tool_calls` so
  opencode can run the tools and return results.
* Conversation continuity — the proxy tracks each conversation's
  claude.ai `chat_id`/`parent_message_uuid` in memory (keyed by message
  prefix), so multi-turn memory works even though each HTTP request is
  stateless.
* Account pool — round-robin across cookie jars with automatic unhealthy
  marking on 403/429.

Deployment env:
  CLAUDE_REV_JAR        single cookie jar (fallback)
  CLAUDE_REV_JARS       comma-separated jar paths (pool)
  CLAUDE_REV_JAR_DIR    directory scanned for *.json jars
  CLAUDE_REV_ADMIN_TOKEN  bearer token for /admin/*
  CLAUDE_REV_PORT       listen port (default 8000)
"""
import asyncio
import hashlib
import json
import os
import tempfile
import threading
import time
import uuid
import uvicorn
from typing import List, Optional, Union

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse, JSONResponse
from pydantic import BaseModel

from claude_rev.api import AccountError, delete_chat, load_cookies, send_prompt
from claude_rev.config import (JAR_DIR, REFUSAL_RE, TOOL_NUDGE, org_from_jar,
                               parse_tool_calls, resolve_model, strip_tool_lines)
from claude_rev.pool import JarPool

app = FastAPI(title="Claude-Rev OpenAI-Compatible Proxy")

_pool = JarPool()


# ---------------------------------------------------------------- session -----

class _Session:
    __slots__ = ("chat_id", "parent_uuid", "snap", "tool_hash",
                 "last_seen", "jar", "org")


_sessions = {}
_session_lock = threading.Lock()
MAX_SESSIONS = 64
SESSION_TTL = 3600  # seconds


def _norm_msg(m):
    return json.dumps(m, sort_keys=True, default=str)


def _tool_hash(tools):
    return hashlib.sha1(json.dumps(tools or [], sort_keys=True,
                                   default=str).encode()).hexdigest()


def _evict(s):
    """Best-effort cleanup of the claude.ai conversation on the server."""
    if not s or not s.chat_id or not s.jar or not s.org:
        return
    try:
        cookies = load_cookies(s.jar)
    except Exception:
        return
    try:
        delete_chat(cookies, s.org, s.chat_id)
    except Exception:
        pass


def _prune():
    now = time.time()
    for k in [k for k, s in _sessions.items()
              if now - s.last_seen > SESSION_TTL]:
        _evict(_sessions.pop(k))
    while len(_sessions) >= MAX_SESSIONS:
        k = min(_sessions, key=lambda k: _sessions[k].last_seen)
        _evict(_sessions.pop(k))


def resolve_session(messages, tools):
    """Return (session|None, key|None, delta_messages).

    Finds the stored session whose message snapshot is a strict prefix of the
    current request (longest match). Delta = the messages not yet seen by the
    claude.ai thread. Returns a fresh session when nothing matches.
    """
    msgs = [_norm_msg(m) for m in messages]
    now = time.time()
    best = None
    with _session_lock:
        _prune()
        for s in _sessions.values():
            n = len(s.snap)
            if 0 < n < len(msgs) and msgs[:n] == s.snap:
                if best is None or n > len(best.snap):
                    best = s
    if best is None:
        return None, None, messages
    best.last_seen = now
    return best, None, messages[len(best.snap):]


def save_session(key, r, path, org, messages, tools):
    snap = [_norm_msg(m) for m in messages]
    now = time.time()
    with _session_lock:
        _prune()
        # replace an existing session with the identical snapshot (same
        # conversation state) rather than adding a duplicate
        for k, s in _sessions.items():
            if s.snap == snap:
                s.chat_id = r["chat_id"]
                s.parent_uuid = r["assistant_uuid"]
                s.tool_hash = _tool_hash(tools)
                s.jar = path
                s.org = org
                s.last_seen = now
                return s
        s = _Session()
        s.chat_id = r["chat_id"]
        s.parent_uuid = r["assistant_uuid"]
        s.snap = snap
        s.tool_hash = _tool_hash(tools)
        s.jar = path
        s.org = org
        s.last_seen = now
        key = key or uuid.uuid4().hex
        _sessions[key] = s
    return s


# ------------------------------------------------------------- prompt build ----

def content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict) and c.get("type") == "text" and c.get("text"):
                parts.append(c["text"])
        return "\n".join(parts)
    return str(content or "")


def serialize_message(m):
    role = m.get("role", "user")
    if role == "system":
        return f"System: {content_text(m.get('content'))}"
    if role == "user":
        return f"User: {content_text(m.get('content'))}"
    if role == "assistant":
        tc = m.get("tool_calls")
        if tc:
            calls = "; ".join(
                f"{t.get('function', {}).get('name', '?')}"
                f"({t.get('function', {}).get('arguments', '')})"
                for t in tc)
            return f"[Assistant requested tool: {calls}]"
        return f"Assistant: {content_text(m.get('content'))}"
    if role == "tool":
        return f"[Tool result]: {content_text(m.get('content'))}"
    return f"User: {content_text(m.get('content'))}"


def build_contract(tools):
    """Serialize OpenAI tool definitions into the package's TOOL: protocol."""
    if not tools:
        return ""
    lines = [
        "Environment note for you, the assistant: this conversation is served "
        "by a local proxy and the user is working on their own real computer. "
        "Any built-in tools you may have (bash_tool, file tools, Artifacts, "
        "sandbox commands, code execution, web search, and so on) run inside "
        "Anthropic's separate cloud sandbox and are completely useless here: "
        "they do NOT see the user's files and do NOT run on the user's machine. "
        "Do not call them.",
        "",
        "The ONLY way to touch the user's real machine is this protocol: to "
        "make a call, reply with exactly one line, with nothing else on that "
        "line:",
        'TOOL:name({"arg": "value"})',
        "",
        "Available calls (same one-line format):",
    ]
    for t in tools:
        fn = t.get("function") or {}
        name = fn.get("name", "")
        params = fn.get("parameters") or {}
        props = (params.get("properties") or {}).items()
        ex = {k: (0 if v.get("type") == "integer" else True
                  if v.get("type") == "boolean" else "...")
              for k, v in props}
        ex = json.dumps(ex)
        desc = (fn.get("description") or "").replace("\n", " ").strip()
        lines.append(f'TOOL:{name}({ex})  {desc}')
    lines += [
        "",
        "I will execute your line on the user's real machine and send you the "
        "actual output as the next message. Then you answer based on that real "
        "output. Never invent, guess, or simulate the output; if you need data "
        "or an action, emit the TOOL: line and stop.",
    ]
    return "\n".join(lines)


SANITIZED_SYSTEM = (
    "You are a software engineering assistant working on the user's real "
    "computer through a local agent harness. Help them with coding, files, "
    "commands, and web research. Follow the tool protocol below to access the "
    "user's machine."
)


def build_prompt(messages, tools, is_new, force_contract=False):
    """Compose the text prompt sent to claude.ai.

    New chat: all non-system messages, with the contract injected at the top
    (the client's system message is dropped when tools are present so its
    identity/impersonation framing can't make the model refuse the tool
    protocol). Resume: only the delta (tool results + new user message),
    re-adding the contract only when the tool set changed.
    """
    contract = build_contract(tools)
    if tools and (is_new or force_contract):
        if is_new:
            body = [serialize_message(m) for m in messages
                    if m.get("role") != "system"]
            return "\n\n".join([SANITIZED_SYSTEM, contract] + body)
        return "\n\n".join([SANITIZED_SYSTEM, contract] +
                           [serialize_message(m) for m in messages])
    return "\n\n".join(serialize_message(m) for m in messages)


def to_tool_calls(text):
    """Parse TOOL: lines from model output into OpenAI tool_calls."""
    out = []
    for name, args, _ in parse_tool_calls(text):
        out.append({
            "id": f"call_{uuid.uuid4().hex[:24]}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        })
    return out


def account_exception(exc: AccountError) -> HTTPException:
    if exc.status == 429:
        return HTTPException(status_code=429, detail=str(exc))
    return HTTPException(status_code=401, detail=str(exc))


# ------------------------------------------------------------------- model -----

class Message(BaseModel):
    model_config = {"extra": "allow"}
    role: str = "user"
    content: Optional[Union[str, List[dict]]] = None


class ChatCompletionRequest(BaseModel):
    model: str = "sonnet"
    messages: List[Message]
    stream: Optional[bool] = False
    temperature: Optional[float] = 1.0
    max_tokens: Optional[int] = 4000
    tools: Optional[List[dict]] = None


def admin_token() -> str:
    return os.environ.get("CLAUDE_REV_ADMIN_TOKEN", "")


def require_admin(request: Request) -> None:
    token = admin_token()
    if not token:
        return
    auth = request.headers.get("Authorization", "")
    if auth != f"Bearer {token}":
        raise HTTPException(status_code=401, detail="invalid or missing admin token")


def pick_account():
    path = _pool.next()
    try:
        cookies = _pool.load(path)
    except Exception as e:
        _pool.mark_unhealthy(path)
        raise HTTPException(status_code=500, detail=f"bad cookie jar {path}: {e}")
    org = org_from_jar(path) or cookies.get("lastActiveOrg", "")
    return path, cookies, org


class _CaptureWriter:
    def __init__(self):
        self.buf = []

    def write(self, t):
        self.buf.append(t)

    def flush(self):
        pass

    def text(self):
        return "".join(self.buf)


def send_with_rotation(prompt, model, chat_id, parent, is_new_chat, writer,
                       stream=True):
    """Send through the pool with automatic account rotation on 403/429."""
    last_err = None
    for _ in range(max(1, len(_pool.status()))):
        path, cookies, org = pick_account()
        try:
            r = send_prompt(
                cookies=cookies, org=org, chat_id=chat_id, prompt=prompt,
                model=model, stream=stream, auto_refresh=False,
                cookies_path=path, parent_message_uuid=parent,
                is_new_chat=is_new_chat, writer=writer, rate_sleep=False)
            _pool.mark_healthy(path)
            return r, path, org
        except AccountError as e:
            _pool.mark_unhealthy(path)
            last_err = e
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))
    raise account_exception(last_err)


def run_with_tools(prompt, model, chat_id, parent, is_new, tools):
    """Send once; if the model refuses the TOOL protocol, nudge it once and
    re-send on the same claude.ai thread. Returns
    (r_final, path_final, org_final, full_text)."""
    w1 = _CaptureWriter()
    r, path, org = send_with_rotation(
        prompt, model, chat_id, parent, is_new, w1)
    full = w1.text() or r.get("text", "")
    if tools and not to_tool_calls(full) and REFUSAL_RE.search(full):
        w2 = _CaptureWriter()
        nudge = (strip_tool_lines(full) + "\n\n" + TOOL_NUDGE).strip()
        r, path, org = send_with_rotation(
            nudge, model, r["chat_id"], r["assistant_uuid"], False, w2)
        full = w2.text() or r.get("text", "")
    return r, path, org, full


# -------------------------------------------------------------- endpoints -----

@app.get("/v1/models")
async def list_models():
    return {
        "object": "list",
        "data": [
            {"id": "sonnet", "object": "model", "owned_by": "anthropic"},
            {"id": "haiku", "object": "model", "owned_by": "anthropic"},
            {"id": "opus", "object": "model", "owned_by": "anthropic"},
            {"id": "claude-sonnet-4-6", "object": "model", "owned_by": "anthropic"},
            {"id": "claude-haiku-4-5", "object": "model", "owned_by": "anthropic"},
            {"id": "claude-opus-4-7", "object": "model", "owned_by": "anthropic"},
        ],
    }


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatCompletionRequest, request: Request):
    model = resolve_model(req.model)
    messages = [m.model_dump() for m in req.messages]
    tools = req.tools or []

    session, key, delta = resolve_session(messages, tools)
    is_new = session is None
    chat_id = None if is_new else session.chat_id
    parent = None if is_new else session.parent_uuid
    force_contract = (not is_new and session.tool_hash != _tool_hash(tools))
    prompt = build_prompt(delta, tools, is_new, force_contract)

    if not req.stream:
        return await _complete_non_stream(
            req, model, prompt, chat_id, parent, is_new, messages, tools, key)

    if tools:
        return await _stream_buffered(
            req, model, prompt, chat_id, parent, is_new, messages, tools, key)

    return await _stream_live(
        req, model, prompt, chat_id, parent, is_new, messages, tools, key)


def _finish(r):
    reason = r.get("stop")
    return {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length",
            "tool_use": "tool_calls"}.get(reason, "stop")


def _choice(req, completion_id, content, tool_calls, finish_reason):
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": req.model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content,
                        "tool_calls": tool_calls or None},
            "finish_reason": finish_reason,
        }],
        "usage": {},
    }


async def _complete_non_stream(req, model, prompt, chat_id, parent, is_new,
                               messages, tools, key):
    r, path, org, full = await asyncio.get_event_loop().run_in_executor(
        None, run_with_tools, prompt, model, chat_id, parent, is_new, tools)
    save_session(key, r, path, org, messages, tools)
    calls = to_tool_calls(full)
    content = strip_tool_lines(full) if calls else full
    return _choice(req, f"chatcmpl-{uuid.uuid4()}",
                   content or (None if calls else ""),
                   calls, "tool_calls" if calls else _finish(r))


async def _stream_buffered(req, model, prompt, chat_id, parent, is_new,
                           messages, tools, key):
    """Streaming with tools: buffer the response, then emit tool_calls if any."""
    loop = asyncio.get_event_loop()
    completion_id = f"chatcmpl-{uuid.uuid4()}"

    def background():
        r, path, org, full = run_with_tools(
            prompt, model, chat_id, parent, is_new, tools)
        return r, path, org, full

    async def generator():
        def chunk(extra, finish=None):
            d = {"role": "assistant", "content": ""}
            d.update(extra)
            payload = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": req.model,
                "choices": [{"index": 0, "delta": d, "finish_reason": finish}],
            }
            return "data: " + json.dumps(payload) + "\n\n"

        try:
            r, path, org, full = await loop.run_in_executor(None, background)
        except Exception as e:
            yield chunk({"content": f"[claude-rev error] {e}"})
            yield chunk({}, "stop")
            yield "data: [DONE]\n\n"
            return
        save_session(key, r, path, org, messages, tools)
        calls = to_tool_calls(full)
        content = strip_tool_lines(full) if calls else full

        yield chunk({"content": ""})
        if content:
            yield chunk({"content": content})
        if calls:
            yield chunk({"tool_calls": calls})
        yield chunk({}, "tool_calls" if calls else _finish(r))
        yield "data: [DONE]\n\n"

    return StreamingResponse(generator(), media_type="text/event-stream")


async def _stream_live(req, model, prompt, chat_id, parent, is_new,
                       messages, tools, key):
    """Live SSE streaming for plain chat (no tools)."""
    loop = asyncio.get_event_loop()
    queue = asyncio.Queue()
    completion_id = f"chatcmpl-{uuid.uuid4()}"
    box = {}

    class Writer:
        def write(self, t):
            loop.call_soon_threadsafe(queue.put_nowait, t)

        def flush(self):
            pass

    def background():
        try:
            r, path, org = send_with_rotation(
                prompt, model, chat_id, parent, is_new, Writer())
            box.update(r=r, path=path, org=org)
        except Exception as e:
            loop.call_soon_threadsafe(queue.put_nowait, e)
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    asyncio.get_running_loop().run_in_executor(None, background)

    def chunk(extra, finish=None):
        d = {"role": "assistant", "content": ""}
        d.update(extra)
        payload = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": req.model,
            "choices": [{"index": 0, "delta": d, "finish_reason": finish}],
        }
        return "data: " + json.dumps(payload) + "\n\n"

    async def generator():
        first = await queue.get()
        if isinstance(first, Exception):
            yield chunk({"content": f"[claude-rev error] {first}"})
            yield "data: [DONE]\n\n"
            return

        yield chunk({"content": ""})
        if first:
            yield chunk({"content": first})

        while True:
            item = await queue.get()
            if item is None:
                break
            if isinstance(item, Exception):
                raise item
            yield chunk({"content": item})

        if box.get("r"):
            save_session(key, box["r"], box["path"], box["org"], messages, tools)
        yield chunk({}, "stop")
        yield "data: [DONE]\n\n"

    return StreamingResponse(generator(), media_type="text/event-stream")


# ---------------------------------------------------------------- admin ------

@app.post("/admin/update-jar")
async def update_jar(request: Request):
    require_admin(request)
    try:
        jar = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    if not isinstance(jar, dict):
        raise HTTPException(status_code=400, detail="jar must be a JSON object")

    jar_dir = os.environ.get("CLAUDE_REV_JAR_DIR", JAR_DIR)
    os.makedirs(jar_dir, exist_ok=True)
    name = request.headers.get("X-Jar-Name", "")
    if not name:
        single = os.environ.get("CLAUDE_REV_JAR", "/tmp/claude-rev-cookies.json")
        if single and os.path.dirname(single) == jar_dir:
            name = os.path.basename(single)
        else:
            name = "cookies.json"
    if "/" in name or "\\" in name or name in ("", ".", ".."):
        raise HTTPException(status_code=400, detail="invalid X-Jar-Name")
    if not name.endswith(".json"):
        name += ".json"

    target = os.path.join(jar_dir, name)
    fd, tmp = tempfile.mkstemp(dir=jar_dir, prefix=".upload-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(jar, f, indent=2)
        os.replace(tmp, target)
    except Exception as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise HTTPException(status_code=500, detail=f"write failed: {e}")
    _pool.mark_healthy(target)
    return {"ok": True, "jar": target, "cookies": len(jar)}


@app.get("/admin/health")
async def health(request: Request):
    require_admin(request)
    with _session_lock:
        n_sessions = len(_sessions)
    return {"jars": _pool.status(), "sessions": n_sessions}


if __name__ == "__main__":
    port = int(os.environ.get("CLAUDE_REV_PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)