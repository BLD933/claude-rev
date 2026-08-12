#!/usr/bin/env python3
"""claude.ai web API client with interactive REPL + automated cookie integration.

Usage:
  python3 claude_client.py                             # interactive REPL (auto cookies)
  python3 claude_client.py --prompt "hello" --chat {CHAT}
  python3 claude_client.py --new --prompt "first message" --model sonnet
  python3 claude_client.py --chat {CHAT} --prompt "hi" --no-stream
  python3 claude_client.py --refresh                  # refresh the cookie jar, exit

The cookie jar defaults to /tmp/claude-rev-cookies.json, maintained by
fetch_cookies.sh. On a Cloudflare 403 the client automatically runs
fetch_cookies.sh and retries once (disable with --no-auto-refresh).

REPL commands: /help /models /model <alias> /new /stealth on|off
               /refresh /jar /status  exit|quit|q
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

BASE = "https://claude.ai"
JAR_DEFAULT = "/tmp/claude-rev-cookies.json"
ORG_DEFAULT = "1fd0b23a-f28f-45d8-aac4-81101a721a49"
FETCH_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fetch_cookies.sh")
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/150.0.0.0 Safari/537.36")
DEFAULT_MODEL = "claude-sonnet-4-6"
MODEL_ALIASES = {
    "haiku":       "claude-haiku-4-5",
    "haiku-snap":  "claude-haiku-4-5-20251001",
    "sonnet":      "claude-sonnet-4-6",
    "sonnet-4-5":  "claude-sonnet-4-5",
    "sonnet-snap": "claude-sonnet-4-5-20250929",
    "opus":        "claude-opus-4-7",
    "opus-3":      "claude-3-opus-20240229",
}


def resolve_model(name):
    return MODEL_ALIASES.get(name.strip().lower(), name.strip())


PRICING_PER_MT = {
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-haiku-4-5-20251001": (1.0, 5.0),
    "claude-sonnet-4-5": (3.0, 15.0),
    "claude-sonnet-4-5-20250929": (3.0, 15.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-opus-4-7": (15.0, 75.0),
    "claude-3-opus-20240229": (15.0, 75.0),
}


def est_tokens(chars):
    """Rough token estimate (~4 chars/token)."""
    return max(1, int(len(chars) / 4))


def estimate_cost(model, tin, tout):
    p = PRICING_PER_MT.get(model)
    if not p:
        return None
    return (tin * p[0] + tout * p[1]) / 1_000_000


def fmt_cost(c):
    return "$%.5f" % c if c is not None else "n/a"


def ms_to_hhmm(ms):
    from datetime import datetime, timezone
    if not ms:
        return "?"
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%H:%MZ")


def load_cookies(path):
    with open(path) as f:
        return json.load(f)


def cookie_header(cookies):
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def headers_for(cookies, chat_id):
    return {
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "Anthropic-Client-Platform": "web_claude_ai",
        "Anthropic-Device-Id": cookies.get("anthropic-device-id", ""),
        "Origin": "https://claude.ai",
        "Referer": f"https://claude.ai/chat/{chat_id}" if chat_id else "https://claude.ai/new",
        "User-Agent": UA,
        "Cookie": cookie_header(cookies),
    }


def create_chat(cookies, org, name="New chat"):
    """Create a new conversation; returns its uuid. `name` is required."""
    req = urllib.request.Request(
        f"{BASE}/api/organizations/{org}/chat_conversations",
        data=json.dumps({"name": name}).encode(),
        headers={k: v for k, v in headers_for(cookies, None).items() if k != "Accept"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())["uuid"]


def delete_chat(cookies, org, chat_id):
    """Delete a conversation (stealth cleanup). Best-effort."""
    try:
        req = urllib.request.Request(
            f"{BASE}/api/organizations/{org}/chat_conversations/{chat_id}",
            headers={k: v for k, v in headers_for(cookies, None).items() if k != "Accept"},
            method="DELETE",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status
    except Exception:
        return None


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
                      timezone="Africa/Casablanca", locale="en-US"):
    body = json.dumps({
        "prompt": prompt,
        "timezone": timezone,
        "locale": locale,
        "model": model,
        "thinking_mode": "off",
    }).encode()
    req = urllib.request.Request(
        f"{BASE}/api/organizations/{org}/chat_conversations/{chat_id}/completion",
        data=body,
        headers=headers_for(cookies, chat_id),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        content_type = resp.headers.get("Content-Type", "")
        if "event-stream" not in content_type:
            payload = resp.read().decode("utf-8", "replace")
            yield ("http", payload[:2000])
            return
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
    if obj.get("type") == "completion":
        stop_reason = obj.get("stop_reason")
        text = obj.get("completion") or ""
        return text, stop_reason is not None, obj
    return None, False, obj


def send_prompt(cookies, org, chat_id, prompt, model, stream=True, auto_refresh=True, cookies_path=None):
    """Send one prompt; stream text. Returns dict(status, text, meta).
    On 403 with auto_refresh: refresh jar once and retry."""
    last_err = None
    in_tokens = est_tokens(prompt)
    for attempt in (1, 2):
        try:
            parts = []
            stop = None
            limit = None
            for event, data in stream_completion(cookies, org, chat_id, prompt, model):
                if not stream:
                    print(f"--- {event} ---\n{data[:4000]}")
                    continue
                text, is_final, meta = parse_completion_event(event, data)
                if text is not None:
                    parts.append(text)
                    sys.stdout.write(text)
                    sys.stdout.flush()
                    if is_final:
                        stop = meta.get("stop_reason")
                        limit = meta.get("messageLimit")
                        print(f"\n[final: {stop}]", file=sys.stderr)
                elif "error" in meta and meta.get("event"):
                    print(f"\n[ERROR] {meta['error']}", file=sys.stderr)
            out_tokens = est_tokens("".join(parts))
            return {
                "status": 200,
                "text": "".join(parts),
                "stop": stop,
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
            if e.code == 403 and attempt == 1 and auto_refresh:
                print(f"\n[403] Cloudflare challenge — refreshing cookies and retrying...", file=sys.stderr)
                fresh = refresh_jar(cookies_path) if cookies_path else None
                if fresh:
                    cookies = fresh
                    continue
            raise RuntimeError(f"HTTP {e.code}: {body[:200]}")
        except urllib.error.URLError as e:
            raise RuntimeError(f"network error: {e.reason}")
    raise RuntimeError(f"HTTP {last_err.code}: {last_err.read(2000).decode('utf-8','replace')[:200]}")


def print_help():
    print("""
  Commands:
    /model <name>     switch model (haiku|sonnet|opus|sonnet-4-5|...)
    /models           list available models
    /new              start a fresh conversation
    /stealth on|off   toggle cleanup of conversation on exit (default: on)
    /refresh          run fetch_cookies.sh now
    /jar              show cookie jar stats
    /usage            show session usage + rate limits
    /status           show model + conversation + stealth state
    /help             show this help
    exit|quit|q       quit (auto-cleans conversation if stealth)
""")


def print_models(current):
    print("\n  Available models:")
    for alias, full in MODEL_ALIASES.items():
        marker = " <--" if full == current else ""
        print(f"    {alias:14s} {full:36s}{marker}")
    print()


def repl(cookies_path, org, start_chat, start_new, start_model, auto_refresh):
    model = start_model
    stealth = True
    chat_id = start_chat
    created = False
    cookies = load_cookies(cookies_path)

    print()
    print("  ╔════════════════════════════════════════════════════╗")
    print("  ║  claude-rev interactive client                     ║")
    print("  ╚════════════════════════════════════════════════════╝")
    print(f"[*] model:   {model}")
    print(f"[*] cookies: {cookies_path}")
    print(f"[*] jar:     {len(cookies)} cookies "
          f"(sessionKey={'yes' if 'sessionKey' in cookies else 'NO'})")
    print(f"[*] auto-refresh on 403: {'on' if auto_refresh else 'off'}")
    print("[*] Type /help for commands\n")

    def ensure_chat():
        nonlocal chat_id, created
        if chat_id is None:
            chat_id = create_chat(cookies, org)
            created = True
            print(f"[created chat {chat_id}]", file=sys.stderr)

    usage_total = {"n": 0, "tin": 0, "tout": 0, "cost": 0.0}
    last_limit = None

    def fmt_usage(ut):
        s = f"[usage {ut['in']} in / {ut['out']} out | cost {fmt_cost(ut['cost'])}"
        lim = ut.get("limit")
        if lim:
            last_limit = lim
            p5 = lim.get("percent")
            p7 = lim.get("7d", {}).get("percent") if isinstance(lim.get("7d"), dict) else None
            s += f" | plan 5h: {p5}% (resets {ms_to_hhmm(lim.get('resets_at'))})"
            if p7 is not None:
                s += f", 7d: {p7}%"
        return s + "]"

    def cleanup():
        nonlocal chat_id, created
        if stealth and created and chat_id:
            print("[*] cleaning up session conversation...")
            st = delete_chat(cookies, org, chat_id)
            print(f"[+] deleted (HTTP {st})" if st else "[!] delete failed")
            chat_id = None
            created = False

    def show_session_usage():
        print(f"  prompts: {usage_total['n']}")
        print(f"  tokens:  {usage_total['tin']} in / {usage_total['tout']} out (estimated)")
        print(f"  cost:    {fmt_cost(usage_total['cost'])} (est. at list prices)")
        if last_limit:
            print(f"  plan 5h: {last_limit.get('percent')}% used, resets {ms_to_hhmm(last_limit.get('resets_at'))}")

    while True:
        try:
            inp = input("  You> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not inp:
            continue
        if inp.lower() in ("exit", "quit", "q"):
            break

        if inp.startswith("/"):
            parts = inp.split(None, 1)
            cmd = parts[0].lower()
            arg = parts[1].strip() if len(parts) > 1 else ""
            if cmd == "/help":
                print_help()
            elif cmd == "/models":
                print_models(model)
            elif cmd == "/model":
                if not arg:
                    print(f"  Current: {model}\n  Usage: /model haiku|sonnet|opus|sonnet-4-5")
                else:
                    new = resolve_model(arg)
                    if new != model:
                        cleanup()
                        chat_id = None
                        model = new
                        print(f"  [+] Model -> {model} (next prompt starts fresh chat)")
                    else:
                        print(f"  [+] Already on {model}")
            elif cmd == "/stealth":
                if arg.lower() in ("on", "1", "true"):
                    stealth = True
                    print("  [+] Stealth ON (conversation deleted on exit)")
                elif arg.lower() in ("off", "0", "false"):
                    stealth = False
                    print("  [+] Stealth OFF (conversation kept)")
                else:
                    print(f"  Stealth: {'ON' if stealth else 'OFF'}\n  Usage: /stealth on|off")
            elif cmd == "/new":
                cleanup()
                chat_id = None
                print("  [+] Fresh conversation (next prompt starts new)")
            elif cmd == "/refresh":
                fresh = refresh_jar(cookies_path)
                if fresh:
                    cookies = fresh
                    print(f"  [+] jar now {len(cookies)} cookies")
            elif cmd == "/jar":
                keys = sorted(cookies)
                print(f"  {len(keys)} cookies: {', '.join(keys)}")
            elif cmd == "/status":
                print(f"  model: {model}")
                print(f"  chat:  {chat_id or '(none — created on first prompt)'}")
                print(f"  stealth: {'ON' if stealth else 'OFF'}")
            elif cmd == "/usage":
                show_session_usage()
            else:
                print(f"  Unknown command: {cmd}  (/help)")
            continue

        try:
            ensure_chat()
            print()
            r = send_prompt(cookies, org, chat_id, inp, model,
                            auto_refresh=auto_refresh, cookies_path=cookies_path)
            if r["text"] is None and not r["text"]:
                print("[no text in response]", file=sys.stderr)
            ut = r.get("usage")
            if ut:
                if ut.get("limit"):
                    last_limit = ut["limit"]
                usage_total["n"] += 1
                usage_total["tin"] += ut.get("in", 0)
                usage_total["tout"] += ut.get("out", 0)
                c = ut.get("cost")
                if c:
                    usage_total["cost"] += c
                print(fmt_usage(ut), file=sys.stderr)
            print()
        except RuntimeError as e:
            print(f"[!] {e}", file=sys.stderr)

    print(f"[session] {usage_total['n']} prompts, {usage_total['tin']} in / {usage_total['tout']} out tokens, "
          f"est cost {fmt_cost(usage_total['cost'])}", file=sys.stderr)
    cleanup()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cookies", default=JAR_DEFAULT,
                    help=f"cookie jar JSON (default {JAR_DEFAULT})")
    ap.add_argument("--org", default=ORG_DEFAULT,
                    help=f"organization uuid (default {ORG_DEFAULT})")
    ap.add_argument("--chat", help="existing conversation uuid")
    ap.add_argument("--new", action="store_true", help="create a new chat instead")
    ap.add_argument("--prompt", help="single prompt (omit to enter interactive REPL)")
    ap.add_argument("--model", default=DEFAULT_MODEL, help="model name or alias (default sonnet)")
    ap.add_argument("--no-stream", action="store_true")
    ap.add_argument("--no-auto-refresh", action="store_true",
                    help="do not auto-run fetch_cookies.sh on 403")
    ap.add_argument("--refresh", action="store_true", help="refresh cookie jar and exit")
    args = ap.parse_args()

    if args.refresh:
        cookies = refresh_jar(args.cookies)
        if cookies is None:
            sys.exit(1)
        print(f"OK: {len(cookies)} cookies in {args.cookies}")
        return

    model = resolve_model(args.model)
    auto_refresh = not args.no_auto_refresh

    if args.prompt:
        chat_id = args.chat
        if args.new:
            chat_id = create_chat(load_cookies(args.cookies), args.org)
            print(f"[created chat {chat_id}]", file=sys.stderr)
        r = send_prompt(load_cookies(args.cookies), args.org, chat_id, args.prompt, model,
                        stream=not args.no_stream, auto_refresh=auto_refresh,
                        cookies_path=args.cookies)
        print()
        return

    repl(args.cookies, args.org, args.chat, args.new, model, auto_refresh)


if __name__ == "__main__":
    main()
