#!/usr/bin/env python3
"""claude-rev CLI — argument parsing and dispatch.

Ported from claude_client.py main()/cli logic. All constants come from .config.
"""

import argparse
import sys

from .config import (
    DEFAULT_MODEL,
    JAR_DEFAULT,
    ORG_DEFAULT,
    resolve_model,
    org_from_jar,
)
from .api import (
    load_cookies,
    refresh_jar,
    send_prompt,
    get_thread_tail,
)
from .mcp import MCPManager, load_mcp_config
from .tools import send_with_tools


def build_parser():
    ap = argparse.ArgumentParser(
        prog="claude-rev",
        description="Reverse-engineered claude.ai web API client",
    )
    ap.add_argument(
        "--cookies", default=JAR_DEFAULT,
        help=f"cookie jar JSON (default {JAR_DEFAULT})",
    )
    ap.add_argument(
        "--org", default=ORG_DEFAULT,
        help="organization uuid (default: jar lastActiveOrg cookie)",
    )
    ap.add_argument(
        "--chat", help="existing conversation uuid to resume",
    )
    ap.add_argument(
        "--new", action="store_true",
        help="start a brand-new chat",
    )
    ap.add_argument(
        "--prompt", help="single prompt (omit to enter interactive REPL)",
    )
    ap.add_argument(
        "--model", default=DEFAULT_MODEL,
        help="model name or alias (default sonnet)",
    )
    ap.add_argument(
        "--no-stream", action="store_true",
        help="disable streaming output",
    )
    ap.add_argument(
        "--no-auto-refresh", action="store_true",
        help="do not auto-refresh cookie jar on 403",
    )
    ap.add_argument(
        "--refresh", action="store_true",
        help="refresh cookie jar and exit",
    )
    mcp_group = ap.add_mutually_exclusive_group()
    mcp_group.add_argument(
        "--mcp", action="store_true",
        help="enable MCP servers (default if a config exists)",
    )
    mcp_group.add_argument(
        "--no-mcp", action="store_true",
        help="disable MCP servers",
    )
    return ap


def mcp_enabled(args):
    """Auto-default: on if --mcp, off if --no-mcp, else auto when config exists."""
    if args.mcp:
        return True
    if args.no_mcp:
        return False
    return bool(load_mcp_config())


def connect_mcp():
    mcp = MCPManager()
    mcp.start()
    return mcp


def cmd_refresh(args):
    """Handle --refresh flag: refresh jar and exit."""
    cookies = refresh_jar(args.cookies)
    if cookies is None:
        print("[!] refresh failed", file=sys.stderr)
        sys.exit(1)
    org = args.org or cookies.get("lastActiveOrg", "")
    print(f"OK: {len(cookies)} cookies in {args.cookies} (org {org or 'UNKNOWN'})")
    return


def cmd_prompt(args):
    """Handle --prompt: send a single prompt and exit."""
    cookies = load_cookies(args.cookies)
    org = args.org or org_from_jar(args.cookies)
    if not org:
        print("[!] unable to resolve org uuid", file=sys.stderr)
        sys.exit(1)

    model = resolve_model(args.model)
    auto_refresh = not args.no_auto_refresh

    chat_id = None
    parent = None
    if args.chat:
        chat_id = args.chat
        parent, _ = get_thread_tail(cookies, org, chat_id)
    elif not args.new:
        print("[!] either --chat {uuid} or --new is required with --prompt", file=sys.stderr)
        sys.exit(1)

    mcp = None
    if mcp_enabled(args):
        mcp = connect_mcp()
        for line in mcp.status_lines():
            print(f"[mcp] {line.strip()}", file=sys.stderr)

    if mcp is not None:
        usage_total = {"n": 0, "tin": 0, "tout": 0, "cost": 0.0}
        last_limit = {"v": None}
        r, last_au, chat_id = send_with_tools(
            cookies, org, chat_id, model, parent, args.prompt,
            auto_refresh, args.cookies, usage_total, last_limit,
            lambda ut: f"[usage {ut['in']} in / {ut['out']} out | "
                       f"cost {ut.get('cost')}]",
            mcp=mcp)
    else:
        r = send_prompt(
            cookies, org, chat_id, args.prompt, model,
            stream=not args.no_stream,
            auto_refresh=auto_refresh,
            cookies_path=args.cookies,
            parent_message_uuid=parent,
        )
    if mcp is not None:
        mcp.stop()
    print()
    if args.new and r.get("chat_id"):
        chat_id = r["chat_id"]
    print(f"[chat {r['chat_id']}]", file=sys.stderr)
    return


def cmd_repl(args):
    """Enter the interactive REPL loop."""
    from .ui import run_repl

    run_repl(
        cookies_path=args.cookies,
        org=args.org or "",
        start_chat=args.chat,
        start_new=args.new,
        start_model=args.model,
        auto_refresh=not args.no_auto_refresh,
        mcp_enabled=mcp_enabled(args),
    )


def main(argv=None):
    args = build_parser().parse_args(argv)

    if args.refresh:
        cmd_refresh(args)
        return

    if args.prompt:
        cmd_prompt(args)
        return

    cmd_repl(args)


if __name__ == "__main__":
    main()