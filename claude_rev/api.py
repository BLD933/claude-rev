"""HTTP/SSE transport for the claude.ai completion API + conversation helpers.

No UI / no tools here — this is the reversible API surface: cookies, headers,
streaming completion, SSE event parsing, usage normalization, chat lifecycle
(create/fetch tail/delete/title) and cookie-jar refresh.
"""
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

from .config import (BASE, CREATE_CONVERSATION_PARAMS, DEFAULT_MODEL, FETCH_SCRIPT,
                     MODEL_ALIASES, MODEL_BODY_EXTRAS, TIMEZONE, UA)
from .pricing import est_tokens, estimate_cost


class AccountError(RuntimeError):
    """Account-level failure: 403 (auth/tier) or 429 (rate limit).

    Retryable with a different cookie jar when a pool is in use. `.status`
    carries the HTTP status that triggered it.
    """

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def uuid7():
    """RFC 9562 UUIDv7 (the web uses v7 for turn message uuids)."""
    ms = int(time.time() * 1000)
    rnd = uuid.uuid4().int & ((1 << 62) - 1)
    return str(uuid.UUID(int=((ms & 0xFFFFFFFFFFFF) << 80) | (0x7 << 76) | (0x8000 << 62) | rnd))


def load_cookies(path):
    with open(path) as f:
        return json.load(f)


def org_from_jar(path):
    """Read org uuid from the jar's lastActiveOrg cookie."""
    try:
        with open(path) as f:
            return json.load(f).get("lastActiveOrg", "")
    except Exception:
        return ""


def cookie_header(cookies):
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def headers_for(cookies, chat_id, is_new_chat=False):
    ref = "https://claude.ai/new" if is_new_chat else f"https://claude.ai/chat/{chat_id}"
    return {
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "Anthropic-Client-Platform": "web_claude_ai",
        "Anthropic-Device-Id": cookies.get("anthropic-device-id", ""),
        "Origin": "https://claude.ai",
        "Referer": ref,
        "User-Agent": UA,
        "Cookie": cookie_header(cookies),
    }


def delete_chat(cookies, org, chat_id):
    """Delete a conversation (stealth cleanup). Best-effort."""
    try:
        req = urllib.request.Request(
            f"{BASE}/api/organizations/{org}/chat_conversations/{chat_id}",
            headers={k: v for k, v in headers_for(cookies, chat_id).items() if k != "Accept"},
            method="DELETE",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status
    except Exception:
        return None


def get_thread_tail(cookies, org, chat_id):
    """Fetch chat detail; return (leaf_message_uuid|None, is_last_assistant).
    Server-side thread: the last ASSISTANT message uuid is the
    parent_message_uuid for the next turn."""
    req = urllib.request.Request(
        f"{BASE}/api/organizations/{org}/chat_conversations/{chat_id}"
        "?tree=True&rendering_mode=messages&render_all_tools=true&consistency=eventual",
        headers={k: v for k, v in headers_for(cookies, chat_id).items() if k != "Accept"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read())
    msgs = data.get("chat_messages") or []
    leaf_uuid = None
    is_assistant = False
    fallback = None
    for m in msgs:
        if m.get("temporary"):
            continue
        fallback = fallback or m.get("uuid")
        if m.get("sender") == "assistant":
            leaf_uuid = m.get("uuid")
            is_assistant = True
        elif m.get("sender") == "human":
            leaf_uuid = m.get("uuid")
            is_assistant = False
    return (leaf_uuid or fallback), is_assistant


def refresh_jar(cookies_path):
    """Run fetch_cookies.sh to refresh the jar; reload and return cookies."""
    print("[*] running fetch_cookies.sh ...")
    try:
        r = subprocess.run([FETCH_SCRIPT], capture_output=True, text=True, timeout=90)
        print(r.stdout, end="")
        if r.stderr.strip():
            print(r.stderr, end="", file=sys.stderr)
        if r.returncode != 0:
            return None
        return load_cookies(cookies_path)
    except Exception as e:
        print(f"[!] refresh failed: {e}", file=sys.stderr)
        return None


def stream_completion(cookies, org, chat_id, prompt, model=DEFAULT_MODEL,
                      parent_message_uuid=None, is_new_chat=False,
                      timezone=TIMEZONE, locale="en-US"):
    """POST a completion, yield (event_name, data_json) for each SSE event.

    chat_id is always set: for a new chat it is a client-generated UUIDv4
    that the server accepts and creates (verified live)."""
    body = {
        "prompt": prompt,
        "timezone": timezone,
        "locale": locale,
        "model": model,
    }
    extras = MODEL_BODY_EXTRAS.get(model) or {}
    body.update(extras)
    body["thinking_mode"] = "off"
    body["tools"] = []
    body["turn_message_uuids"] = {
        "human_message_uuid": uuid7(),
        "assistant_message_uuid": uuid7(),
    }
    body["attachments"] = []
    body["files"] = []
    body["sync_sources"] = []
    body["rendering_mode"] = "messages"
    if parent_message_uuid:
        body["parent_message_uuid"] = parent_message_uuid
    if is_new_chat:
        body["create_conversation_params"] = dict(CREATE_CONVERSATION_PARAMS, model=model)

    raw_body = json.dumps(body).encode()
    req = urllib.request.Request(
        f"{BASE}/api/organizations/{org}/chat_conversations/{chat_id}/completion",
        data=raw_body,
        headers=headers_for(cookies, chat_id, is_new_chat=is_new_chat),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        event = None
        data = ""
        for raw in resp:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line == "":
                if data:
                    yield (event, data)
                event, data = None, ""
            elif line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip() if not data else data + "\n" + line[5:].strip()
        if data:
            yield (event, data)


def parse_completion_event(event, data):
    """Return (text_chunk, is_final, meta) for a raw SSE event."""
    try:
        obj = json.loads(data)
    except json.JSONDecodeError:
        return None, False, {"event": event, "raw": data[:200]}
    t = obj.get("type")
    if t == "content_block_delta":
        d = obj.get("delta") or {}
        if d.get("type") == "text_delta":
            return d.get("text", ""), False, obj
        return None, False, obj
    if t == "message_start":
        return None, False, obj
    if t == "message_delta":
        stop = (obj.get("delta") or {}).get("stop_reason")
        return None, stop is not None, obj
    if t in ("conversation_ready", "message_stop", "message_limit"):
        return None, False, obj
    if t in ("error", "server_error"):
        return None, False, {"error": obj, "event": event}
    return None, False, obj


def norm_limit(ml):
    """Normalize the message_limit payload for the usage display."""
    r = ml.get("resolved") or {}
    lim = r.get("limit") or {}
    w = ml.get("windows") or {}

    def pct(d):
        return d.get("percent") if isinstance(d, dict) else None

    resets = lim.get("resets_at")
    epoch_ms = None
    if isinstance(resets, (int, float)):
        epoch_ms = int(resets * 1000) if resets < 10**13 else int(resets)
    elif isinstance(resets, str):
        try:
            from datetime import datetime
            epoch_ms = int(datetime.fromisoformat(resets.replace("Z", "+00:00")).timestamp() * 1000)
        except Exception:
            epoch_ms = None
    return {
        "percent": lim.get("percent"),
        "resets_at": epoch_ms,
        "5h": {"percent": pct(w.get("5h"))},
        "7d": {"percent": pct(w.get("7d"))},
    }


def send_prompt(cookies, org, chat_id, prompt, model, stream=True, auto_refresh=True,
                cookies_path=None, parent_message_uuid=None, is_new_chat=False,
                writer=None, rate_sleep=True):
    """Send one prompt; stream text. Returns dict(status, text, stop, chat_id,
    assistant_uuid, usage). On 403 with auto_refresh: refresh jar once and retry.
    On 429 with rate_sleep=False (server/pool mode): raise AccountError(429)
    immediately so the caller can rotate to another account."""
    last_err = None
    in_tokens = est_tokens(prompt)
    if chat_id is None:
        chat_id = str(uuid.uuid4())
        is_new_chat = True
    for attempt in (1, 2):
        try:
            parts = []
            stop = None
            limit = None
            assistant_uuid = None
            for event, data in stream_completion(
                    cookies, org, chat_id, prompt, model,
                    parent_message_uuid=parent_message_uuid,
                    is_new_chat=is_new_chat):
                if not stream:
                    print(f"--- {event} ---\n{data[:4000]}")
                    continue
                text, is_final, meta = parse_completion_event(event, data)
                if text is not None:
                    parts.append(text)
                    if writer is not None:
                        writer.write(text)
                    else:
                        sys.stdout.write(text)
                        sys.stdout.flush()
                    if is_final:
                        stop = meta.get("delta", {}).get("stop_reason") or meta.get("stop_reason")
                        print(f"\n[final: {stop}]", file=sys.stderr)
                    continue
                if meta.get("type") == "message_start":
                    assistant_uuid = (meta.get("message") or {}).get("uuid")
                elif meta.get("type") == "message_delta":
                    stop = (meta.get("delta") or {}).get("stop_reason")
                elif meta.get("type") == "message_limit":
                    limit = norm_limit(meta.get("message_limit") or meta)
                elif meta.get("type") in ("error", "server_error") and meta.get("error"):
                    raise RuntimeError(f"server error: {str(meta['error'])[:500]}")
            out_tokens = est_tokens("".join(parts))
            return {
                "status": 200,
                "text": "".join(parts),
                "stop": stop,
                "chat_id": chat_id,
                "assistant_uuid": assistant_uuid,
                "usage": {
                    "in": in_tokens,
                    "out": out_tokens,
                    "cost": estimate_cost(model, in_tokens, out_tokens),
                    "limit": limit,
                },
            }
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read(2000).decode("utf-8", "replace")
            except Exception:
                pass
            last_err = e
            if e.code == 429:
                if not rate_sleep:
                    raise AccountError(
                        429, "rate limited on this account (429) — rotating")
                retry = 30
                try:
                    ra = e.headers.get("Retry-After", "")
                    if ra.isdigit():
                        retry = int(ra)
                except Exception:
                    pass
                retry = min(max(retry, 5), 300)
                if model != MODEL_BODY_EXTRAS and False:
                    pass
                if model != MODEL_ALIASES["haiku"]:
                    print(f"[!] rate limited (retry-after {retry}s) — falling back to haiku",
                          file=sys.stderr)
                    model = MODEL_ALIASES["haiku"]
                    in_tokens = est_tokens(prompt)
                    continue
                print(f"[!] rate limited — waiting {retry}s", file=sys.stderr)
                time.sleep(retry)
                continue
            if e.code == 403:
                low = body.lower()
                session_invalid = ("account_session_invalid" in low or
                                   '"type":"permission_error"' in low or
                                   "invalid authorization" in low)
                cf_challenge = (
                    bool(e.headers.get("cf-mitigated"))
                    or "just a moment" in low
                    or body.lstrip().lower().startswith("<!doctype html")
                    or body.lstrip().lower().startswith("<html")
                )
                if session_invalid:
                    raise AccountError(
                        403,
                        "HTTP 403: sessionKey invalid/expired (account_session_invalid) — "
                        "reload claude.ai in the browser and re-login, then fetch_cookies.sh "
                        "will pick up a live session"
                    )
                if cf_challenge and attempt == 1 and auto_refresh:
                    print("[403] Cloudflare challenge — refreshing cookies and retrying...",
                          file=sys.stderr)
                    fresh = refresh_jar(cookies_path) if cookies_path else None
                    if fresh:
                        cookies = fresh
                        org = fresh.get("lastActiveOrg") or org
                        continue
                if cf_challenge and not auto_refresh:
                    raise AccountError(
                        403, "HTTP 403: Cloudflare challenge on this session — rotating")
                if "model" in low or "tier" in low:
                    raise AccountError(
                        403,
                        f"HTTP 403: model '{model}' not available on this account tier")
                raise AccountError(403, f"HTTP 403: {body[:200]}")
            raise RuntimeError(f"HTTP {e.code}: {body[:200]}")
        except urllib.error.URLError as e:
            raise RuntimeError(f"network error: {e.reason}")
    if last_err is not None and last_err.code in (403, 429):
        raise AccountError(last_err.code, f"HTTP {last_err.code}: {last_err.read(2000).decode('utf-8','replace')[:200]}")
    raise RuntimeError(f"HTTP {last_err.code}: {last_err.read(2000).decode('utf-8','replace')[:200]}")


def generate_title(cookies, org, chat_id, message_content):
    """POST /chat_conversations/{chat}/title — let claude.ai title the chat."""
    url = f"{BASE}/api/organizations/{org}/chat_conversations/{chat_id}/title"
    body = json.dumps({"message_content": message_content, "recent_titles": []}).encode()
    req = urllib.request.Request(
        url, data=body,
        headers={k: v for k, v in headers_for(cookies, chat_id).items() if k != "Accept"},
        method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read())
    if isinstance(data, dict):
        return data.get("title") or "(no title)"
    return str(data)