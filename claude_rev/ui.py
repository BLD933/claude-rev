"""claude-rev UI — interactive REPL, markdown rendering, and slash commands.

Ported from claude_client.py repl() and supporting display functions.
"""

import os
import re
import sys
import time

from .config import (
    MODEL_ALIASES,
    resolve_model,
    load_allowlist,
    save_allowlist,
    MAX_TOOL_ITERS,
)
from .api import (
    load_cookies,
    refresh_jar,
    send_prompt,
    get_thread_tail,
    delete_chat,
    generate_title,
)
from .pricing import (
    fmt_cost,
    ms_to_hhmm,
)
from .tools import (
    send_with_tools,
)
from .mcp import (
    load_mcp_config,
    MCPManager,
)

HIST_FILE = os.path.expanduser("~/.claude-rev-history")
SLASH_COMMANDS = ["allow", "export", "help", "history", "jar", "mcp", "md",
                  "model", "models", "new", "pretty", "refresh", "status",
                  "stealth", "title", "tools", "usage"]
ANSI = {
    "reset": "\x1b[0m", "bold": "\x1b[1m", "dim": "\x1b[2m", "underline": "\x1b[4m",
    "green": "\x1b[32m", "yellow": "\x1b[33m", "blue": "\x1b[34m", "cyan": "\x1b[36m",
}


def print_help():
    print("""
  Commands:
    /model <name>     switch model (haiku|sonnet|opus|sonnet-4-5|...)
    /models           list available models
    /new              start a fresh conversation
    /stealth on|off   toggle cleanup of conversation on exit (default: on)
    /tools on|off     enable local tools (files/shell/web)
    /tools list       show tools state + allowlist
    /allow <path|url> allowlist a path or domain (auto-approves reads)
    /refresh          run fetch_cookies.sh now
    /jar              show cookie jar stats
    /usage            show session usage + rate limits
    /export [file]    write transcript to markdown (default claude-export-<ts>.md)
    /history [n]      show last n exchanges
    /title [text]     auto-title the chat via claude.ai (or set a local one)
    /pretty on|off    toggle colored markdown rendering (default: on, tty)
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


class MDPrinter:
    """Streaming markdown-lite ANSI renderer — fence-aware across chunk boundaries.
    Falls back to raw passthrough when stdout is not a tty."""

    def __init__(self, enabled=True):
        self.enabled = enabled and sys.stdout.isatty()
        self._buf = ""
        self._in_code = False

    def write(self, chunk):
        if not self.enabled:
            sys.stdout.write(chunk)
            sys.stdout.flush()
            return
        self._buf += chunk
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            print(self._render(line))
        sys.stdout.flush()

    def finish(self):
        if self._buf:
            print(self._render(self._buf))
            self._buf = ""
        sys.stdout.flush()

    def _render(self, line):
        fence = line.strip()
        if not self._in_code and fence.startswith(("```", "~~~")):
            self._in_code = True
            return f"{ANSI['dim']}── {fence[3:].strip() or 'code'} ──{ANSI['reset']}"
        if self._in_code and fence.startswith(("```", "~~~")):
            self._in_code = False
            return f"{ANSI['dim']}{'─' * 12}{ANSI['reset']}"
        if self._in_code:
            return f"{ANSI['cyan']}{line}{ANSI['reset']}"
        if fence.startswith(">"):
            return f"{ANSI['dim']}{line}{ANSI['reset']}"
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            return f"{ANSI['bold']}{ANSI['underline']}{m.group(2)}{ANSI['reset']}"
        line = re.sub(r"^\s*[-*+]\s+", f"{ANSI['green']}•{ANSI['reset']} ", line, count=1)
        line = re.sub(r"\*\*(.+?)\*\*", f"{ANSI['bold']}\\1{ANSI['reset']}", line)
        line = re.sub(r"`([^`]+)`", f"{ANSI['yellow']}\\1{ANSI['reset']}", line)
        return line


def setup_readline():
    """Persistent input history + /command tab-completion (tty only)."""
    if not sys.stdin.isatty():
        return
    try:
        import readline
    except ImportError:
        return
    try:
        if os.path.exists(HIST_FILE):
            readline.read_history_file(HIST_FILE)
        readline.set_history_length(1000)
    except Exception:
        pass

    def completer(text, state):
        if not text.startswith("/"):
            return None
        opts = [f"/{c}" for c in SLASH_COMMANDS if c.startswith(text[1:])]
        return opts[state] if state < len(opts) else None

    try:
        readline.set_completer(completer)
        readline.parse_and_bind("tab: complete")
    except Exception:
        pass


def save_history():
    try:
        import readline
        readline.write_history_file(HIST_FILE)
    except Exception:
        pass


def run_repl(cookies_path, org, start_chat, start_new, start_model, auto_refresh,
             mcp_enabled=True):
    """Run the interactive REPL loop."""
    model = resolve_model(start_model)
    stealth = True
    tools_on = False
    chat_id = start_chat
    last_au = None
    created = False
    cookies = load_cookies(cookies_path)

    if not cookies:
        print("[!] no cookies found — run --refresh first or check your cookie jar",
              file=sys.stderr)
        return

    if not org:
        org = cookies.get("lastActiveOrg", "")

    if chat_id:
        try:
            last_au, _ = get_thread_tail(cookies, org, chat_id)
            print(f"[*] resuming chat {chat_id} (parent {last_au})", file=sys.stderr)
        except Exception as e:
            last_au = None
            print(f"[!] could not load chat tail: {e}", file=sys.stderr)

    print()
    print("  ╔════════════════════════════════════════════════════╗")
    print("  ║  claude-rev interactive client                     ║")
    print("  ╚════════════════════════════════════════════════════╝")
    print(f"[*] model:   {model}")
    print(f"[*] org:     {org}")
    print(f"[*] cookies: {cookies_path}")
    print(f"[*] jar:     {len(cookies)} cookies "
          f"(sessionKey={'yes' if 'sessionKey' in cookies else 'NO'})")
    print(f"[*] auto-refresh on 403: {'on' if auto_refresh else 'off'}")
    print("[*] Type /help for commands\n")

    mcp = None
    if mcp_enabled and load_mcp_config():
        print("[*] connecting MCP servers ...", file=sys.stderr)
        mcp = MCPManager()
        try:
            mcp.start()
            for s in mcp.status_lines():
                print(f"[mcp] {s.strip()}", file=sys.stderr)
        except Exception as e:
            print(f"[!] MCP connect failed: {e}", file=sys.stderr)
            mcp = None
    elif mcp_enabled:
        print("[*] no MCP servers configured (~/.mcp.json) — /mcp to reload", file=sys.stderr)
    print()

    usage_total = {"n": 0, "tin": 0, "tout": 0, "cost": 0.0}
    last_limit = {"v": None}
    transcript = []
    pretty = True
    md = MDPrinter(pretty)
    setup_readline()

    def fmt_usage(ut):
        s = f"[usage {ut['in']} in / {ut['out']} out | cost {fmt_cost(ut.get('cost'))}"
        lim = ut.get("limit")
        if lim:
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
        if last_limit["v"]:
            print(f"  plan 5h: {last_limit['v'].get('percent')}% used, "
                  f"resets {ms_to_hhmm(last_limit['v'].get('resets_at'))}")

    def show_tools():
        al = load_allowlist()
        print(f"  tools: {'ON' if tools_on else 'off'}  (max {MAX_TOOL_ITERS} iters per prompt)")
        print(f"  allowlist paths:   {', '.join(al['paths']) or '(none)'}")
        print(f"  allowlist domains: {', '.join(al['domains']) or '(none)'}")
        print(f"  allowlist servers: {', '.join(al.get('servers', [])) or '(none)'}")
        if mcp is not None:
            print(f"  mcp tools: {mcp.tool_count()} available across "
                  f"{mcp.connected_count()} connected server(s)")

    def mcp_cmd(arg):
        nonlocal mcp
        parts = arg.split(None, 1)
        sub = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        if sub in ("", "status"):
            if mcp is not None:
                print("\n".join(mcp.status_lines()) or "  (no servers)")
            else:
                print("  MCP disabled (--no-mcp or no config)")
        elif sub == "connect":
            if mcp is None:
                mcp = MCPManager()
            for name in (rest.split() or list(mcp.config)):
                print(f"  [*] connecting {name} ...")
            mcp.start(names=(rest.split() or None))
            for s in mcp.status_lines():
                print(f"  {s.strip()}")
        elif sub == "disconnect":
            if not rest:
                print("  Usage: /mcp disconnect <server>")
            elif mcp is not None:
                for name in rest.split():
                    srv = mcp.servers.pop(name, None)
                    if srv:
                        srv.stop()
                mcp._build_registry()
                print(f"  [+] disconnected {rest}")
            else:
                print("  MCP disabled")
        elif sub == "reload":
            try:
                mcp = MCPManager()
                mcp.start()
                for s in mcp.status_lines():
                    print(f"  {s.strip()}")
                print("  [+] MCP config reloaded")
            except Exception as e:
                print(f"  [!] reload failed: {e}")
        elif sub == "allow":
            if not rest:
                print("  Usage: /mcp allow <server>")
            else:
                al = load_allowlist()
                al.setdefault("servers", [])
                for name in rest.split():
                    if name not in al["servers"]:
                        al["servers"].append(name)
                save_allowlist(al)
                print(f"  [+] auto-approve for: {rest}")
        elif sub == "deny":
            if not rest:
                print("  Usage: /mcp deny <server>")
            else:
                al = load_allowlist()
                for name in rest.split():
                    al["servers"] = [s for s in al.get("servers", []) if s != name]
                save_allowlist(al)
                print(f"  [-] auto-approve removed for: {rest}")
        elif sub == "tools":
            names = mcp.tool_names(rest or None) if mcp is not None else []
            print(f"  {len(names)} MCP tool(s):")
            for n in names:
                print(f"    {n}")
        else:
            print("  Usage: /mcp [status]|connect <s>|disconnect <s>|reload|"
                  "allow <s>|deny <s>|tools [s]")

    while True:
        try:
            lines = []
            while True:
                line = input("  ...> " if lines else "  You> ")
                if line.endswith("\\") and not line.endswith("\\\\"):
                    lines.append(line[:-1])
                    continue
                lines.append(line)
                break
            inp = "\n".join(lines).strip()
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
                        last_au = None
                        model = new
                        print(f"  [+] Model -> {model} (fresh conversation, memory reset)")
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
            elif cmd == "/tools":
                if arg.lower() in ("on", "1", "true"):
                    tools_on = True
                    print("  [+] Tools ON (model may call read_file/list_dir/write_file/run_command/web_fetch)")
                elif arg.lower() in ("off", "0", "false"):
                    tools_on = False
                    print("  [+] Tools OFF")
                elif arg.lower() in ("list", ""):
                    show_tools()
                else:
                    print("  Usage: /tools on|off|list")
            elif cmd == "/mcp":
                mcp_cmd(arg)
            elif cmd == "/allow":
                if not arg:
                    al = load_allowlist()
                    print(f"  allowlist paths:   {', '.join(al['paths']) or '(none)'}")
                    print(f"  allowlist domains: {', '.join(al['domains']) or '(none)'}")
                    print("  Usage: /allow <path>|http(s)://domain")
                elif arg.startswith(("http://", "https://")):
                    from urllib.parse import urlparse
                    al = load_allowlist()
                    host = urlparse(arg).hostname
                    if host and host not in al["domains"]:
                        al["domains"].append(host)
                        save_allowlist(al)
                    print(f"  [+] domain allowlisted: {host}")
                else:
                    al = load_allowlist()
                    p = os.path.abspath(os.path.expanduser(arg))
                    if p not in al["paths"]:
                        al["paths"].append(p)
                        save_allowlist(al)
                    print(f"  [+] path allowlisted: {p}")
            elif cmd == "/new":
                cleanup()
                chat_id = None
                last_au = None
                print("  [+] Fresh conversation (memory reset)")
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
                print(f"  stealth: {'ON' if stealth else 'OFF'}  tools: {'ON' if tools_on else 'off'}")
            elif cmd == "/usage":
                show_session_usage()
            elif cmd == "/export":
                if not transcript:
                    print("  (nothing to export yet)")
                else:
                    path = arg or f"claude-export-{time.strftime('%Y%m%d-%H%M%S')}.md"
                    with open(path, "w") as f:
                        f.write("# claude-rev export\n\n")
                        f.write(f"- model: {model}\n"
                                f"- chat: {chat_id or '(none)'}\n"
                                f"- exported: {time.strftime('%Y-%m-%d %H:%M')}\n\n")
                        for m in transcript:
                            who = "You" if m["role"] == "user" else "Claude"
                            f.write(f"## {who}\n\n{m['text']}\n\n")
                    print(f"  [+] exported {len(transcript)} messages -> {path}")
            elif cmd == "/history":
                n = int(arg) if arg.isdigit() else 10
                for m in transcript[-2 * n:]:
                    who = "You" if m["role"] == "user" else "Claude"
                    t = m["text"].replace("\n", " ")
                    print(f"  {who}: {t[:300]}{'...' if len(t) > 300 else ''}")
            elif cmd == "/title":
                if arg:
                    print(f"  [+] local title: {arg}")
                elif not chat_id or not transcript:
                    print("  [!] need messages in this chat first")
                else:
                    last_user = next(
                        (m["text"] for m in reversed(transcript) if m["role"] == "user"), ""
                    )
                    try:
                        title = generate_title(cookies, org, chat_id, last_user)
                        print(f"  [+] auto title: {title}")
                    except Exception as e:
                        print(f"  [!] title failed: {e}")
            elif cmd == "/pretty":
                if arg in ("on", "1", "true"):
                    pretty = True
                    md.enabled = pretty and sys.stdout.isatty()
                    print("  [+] pretty output ON")
                elif arg in ("off", "0", "false"):
                    pretty = False
                    md.enabled = False
                    print("  [+] pretty output OFF (raw)")
                else:
                    print(f"  pretty output: {'ON' if md.enabled else 'off'}")
            elif cmd == "/md":
                print(f"  Markdown rendering: {'ON' if md.enabled else 'off'}")
            else:
                print(f"  Unknown command: {cmd}  (/help)")
            continue

        try:
            if not chat_id:
                created = True
            parent = last_au
            writer = md if pretty else None
            if tools_on:
                r, last_au, chat_id = send_with_tools(
                    cookies, org, chat_id, model, last_au, inp,
                    auto_refresh, cookies_path, usage_total, last_limit, fmt_usage,
                    writer=writer, mcp=mcp)
            else:
                r = send_prompt(
                    cookies, org, chat_id, inp, model,
                    parent_message_uuid=parent,
                    is_new_chat=chat_id is None,
                    auto_refresh=auto_refresh,
                    cookies_path=cookies_path,
                    writer=writer)
                chat_id = r["chat_id"]
                last_au = r["assistant_uuid"]
                ut = r.get("usage")
                if ut:
                    if ut.get("limit"):
                        last_limit["v"] = ut["limit"]
                    usage_total["n"] += 1
                    usage_total["tin"] += ut.get("in", 0)
                    usage_total["tout"] += ut.get("out", 0)
                    c = ut.get("cost")
                    if c:
                        usage_total["cost"] += c
                    print(fmt_usage(ut), file=sys.stderr)
            if r.get("text"):
                transcript.append({"role": "user", "text": inp})
                transcript.append({"role": "assistant", "text": r["text"]})
            if pretty:
                md.finish()
            print()
        except RuntimeError as e:
            print(f"[!] {e}", file=sys.stderr)
        except KeyboardInterrupt:
            print("\n[!] interrupted", file=sys.stderr)

    print(f"[session] {usage_total['n']} prompts, {usage_total['tin']} in / "
          f"{usage_total['tout']} out tokens, "
          f"est cost {fmt_cost(usage_total['cost'])}", file=sys.stderr)
    save_history()
    if mcp is not None:
        mcp.stop()
        print("[*] closed MCP connections", file=sys.stderr)
    cleanup()