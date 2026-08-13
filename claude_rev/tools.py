"""Local tool execution: run TOOL: calls from the model's replies on this machine.

execute_tool  — the actual local operations (read/write/list/run/web_fetch).
approve_tool  — approval gate: allowlist auto-approves, writes/shell always ask.
send_with_tools — prompt + tool loop: send, detect TOOL: lines, execute, re-send.
"""
import os
import subprocess
import sys

from .api import send_prompt
from .config import (LOCAL_TOOL_NAMES, MAX_TOOL_ITERS, REFUSAL_RE, TOOL_CONTRACT,
                     TOOL_HINT, TOOL_NUDGE, UA, domain_allowed, load_allowlist,
                     path_allowed, safe_json, parse_tool_calls, save_allowlist,
                     strip_tool_lines)


def execute_tool(name, args):
    """Execute a tool call locally. Returns (ok, text_result)."""
    try:
        if name == "read_file":
            p = os.path.expanduser(args["path"])
            with open(p, "rb") as f:
                data = f.read(256 * 1024 + 1)
            text = data.decode("utf-8", "replace")
            if len(data) > 256 * 1024:
                text = "(truncated to 256KB)\n" + text[:256 * 1024]
            numbered = "\n".join(f"{i + 1:6d}| {ln}" for i, ln in enumerate(text.split("\n")))
            return True, numbered
        if name == "list_dir":
            p = os.path.expanduser(args["path"])
            entries = sorted(os.listdir(p))
            return True, "\n".join(entries[:500]) if entries else "(empty)"
        if name == "write_file":
            p = os.path.expanduser(args["path"])
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            with open(p, "w") as f:
                f.write(args.get("content", ""))
            return True, f"wrote {len(args.get('content', ''))} bytes to {p}"
        if name == "edit_lines":
            p = os.path.expanduser(args["path"])
            start = int(args.get("start", 1))
            delete = int(args.get("delete", 0))
            if start < 1:
                return False, "start must be >= 1 (1-based line number)"
            with open(p, encoding="utf-8", errors="replace") as f:
                lines = f.read().split("\n")
            before = len(lines)
            begin = min(start - 1, len(lines))
            end = min(begin + delete, len(lines))
            content = args.get("content", "")
            del lines[begin:end]
            lines[begin:begin] = content.split("\n")
            with open(p, "w", encoding="utf-8") as f:
                f.write("\n".join(lines))
            return True, (f"edited {p}: replaced {end - begin} line(s) at line {start} "
                          f"with {len(content.split(chr(10)))} new line(s) "
                          f"({before} -> {len(lines)} lines total)")
        if name == "run_command":
            cmd = args.get("cmd") or args.get("command")
            r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=30)
            out = (r.stdout or "") + (("\n[stderr] " + r.stderr) if r.stderr else "")
            return r.returncode == 0, (out[:50000] or "(no output)") + f" [exit {r.returncode}]"
        if name == "web_fetch":
            from urllib.parse import urlparse
            import urllib.request
            u = urlparse(args["url"])
            if u.scheme not in ("http", "https"):
                return False, "only http/https allowed"
            req = urllib.request.Request(args["url"], headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = resp.read(5 * 1024 * 1024 + 1)
            text = data.decode("utf-8", "replace")
            if len(data) > 5 * 1024 * 1024:
                text = text[:5 * 1024 * 1024] + "\n(truncated to 5MB)"
            return True, text[:30000]
        return False, f"unknown tool: {name}"
    except Exception as e:
        return False, f"ERROR: {e}"


def approve_tool(name, args):
    """Approval gate: allowlist auto-approves reads/edits/web; writes/shell always ask."""
    from urllib.parse import urlparse

    al = load_allowlist()
    if name in ("read_file", "list_dir", "edit_lines") and path_allowed(args.get("path", ""), al):
        return True
    if name == "web_fetch" and domain_allowed(args.get("url", ""), al):
        return True
    while True:
        try:
            a = input(f"  approve {name}({safe_json(args)[:160]})? [y/N/a=always] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        if a in ("y", "yes"):
            return True
        if a in ("a", "always"):
            if name in ("read_file", "list_dir") and args.get("path"):
                al["paths"].append(os.path.abspath(os.path.expanduser(args["path"])))
            elif name == "web_fetch" and args.get("url"):
                host = urlparse(args["url"]).hostname
                if host:
                    al["domains"].append(host)
            save_allowlist(al)
            return True
        if a in ("n", "no", ""):
            return False


def build_contract(mcp=None):
    """TOOL_CONTRACT plus the MCP tool appendix, when a manager is connected."""
    block = TOOL_CONTRACT
    if mcp is not None:
        appendix = mcp.contract_block()
        if appendix.strip():
            block += "\n" + appendix
    return block


def approve_mcp(server_name, name, args):
    """Approval for MCP tools: server allowlist auto-approves, else ask."""
    al = load_allowlist()
    if server_name in al.get("servers", []):
        return True
    while True:
        try:
            a = input(f"  approve {server_name}:{name}({safe_json(args)[:160]})? "
                      f"[y/N/a=always] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        if a in ("y", "yes"):
            return True
        if a in ("a", "always"):
            al.setdefault("servers", [])
            if server_name not in al["servers"]:
                al["servers"].append(server_name)
            save_allowlist(al)
            return True
        if a in ("n", "no", ""):
            return False


def dispatch_tool(name, args, mcp=None):
    """Route a TOOL: call to a local executor or an MCP server. (ok, text)."""
    if name in LOCAL_TOOL_NAMES:
        return execute_tool(name, args)
    if mcp is not None and name in mcp.registry:
        return mcp.call_tool(name, args)
    return False, f"unknown tool: {name}"


def send_with_tools(cookies, org, chat_id, model, last_au, input_text,
                    auto_refresh, cookies_path, usage_total, last_limit, fmt_usage,
                    writer=None, mcp=None):
    """Prompt + tool loop: send, detect TOOL: lines, execute locally, re-send."""
    transcript = [("human", input_text)]
    nudged = False
    for it in range(MAX_TOOL_ITERS):
        msg = transcript[-1][1]
        if it == 0:
            msg = build_contract(mcp) + "\n\nUser: " + msg
        msg = msg + TOOL_HINT
        r = send_prompt(cookies, org, chat_id, msg, model,
                        parent_message_uuid=last_au, is_new_chat=chat_id is None,
                        auto_refresh=auto_refresh, cookies_path=cookies_path,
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
        calls = parse_tool_calls(r["text"])
        if not calls:
            transcript.append(("assistant", r["text"]))
            if not nudged and REFUSAL_RE.search(r["text"]):
                print("[*] model declined tools — nudging once", file=sys.stderr)
                transcript.append(("human", TOOL_NUDGE))
                nudged = True
                continue
            return r, last_au, chat_id
        transcript.append(("assistant", strip_tool_lines(r["text"])))
        results = []
        for name, args, line in calls:
            print(f"\n[tool] {name}({safe_json(args)[:200]})", file=sys.stderr)
            srv = mcp.server_of(name) if mcp is not None else None
            if srv:
                approved = approve_mcp(srv, name, args)
            else:
                approved = approve_tool(name, args)
            if not approved:
                print("[tool] declined by user", file=sys.stderr)
                results.append(f"[Tool result for {name}]: DECLINED by user - answer without it.")
                continue
            ok, result = dispatch_tool(name, args, mcp=mcp)
            preview = result[:400].replace("\n", " | ")
            print(f"[tool result] {'OK' if ok else 'ERR'}: {preview}", file=sys.stderr)
            results.append(f"[Tool result for {name}]:\n{result}")
        transcript.append(("human", "\n\n".join(results)))
    transcript.append(("human", "Maximum tool iterations reached - give your final answer now."))
    r = send_prompt(cookies, org, chat_id, transcript[-1][1], model,
                    parent_message_uuid=last_au,
                    auto_refresh=auto_refresh, cookies_path=cookies_path,
                    writer=writer)
    return r, r["assistant_uuid"], chat_id