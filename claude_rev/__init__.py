"""claude-rev — reverse-engineered claude.ai web API client.

Package split of the original claude_client.py monolith:

  cli      argument parsing + dispatch
  ui       interactive REPL loop
  api      HTTP/SSE transport (+ conversation helpers)
  tools    TOOL: contract, parsing, allowlist, executors, tool loop
  config   constants and configuration (single source of truth)
  pricing  token / cost estimation

Entry points:
  python3 -m claude_rev            (same as python3 claude_client.py)
"""

__version__ = "0.2.0"