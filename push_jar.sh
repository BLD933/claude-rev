#!/usr/bin/env bash
# push_jar.sh — offline session keeper for a hosted claude-rev server.
#
# fetch_cookies.sh must run where a logged-in claude.ai browser exists (it
# reads Chrome/Firefox cookie DBs), which is usually NOT the server. So run
# this script on your workstation; it refreshes the jar locally and pushes
# the result to the server's /admin/update-jar endpoint.
#
# Usage:
#   CLAUDE_REV_SERVER=http://your-host:8000 \
#   CLAUDE_REV_ADMIN_TOKEN=secret \
#   CLAUDE_REV_JAR=/tmp/claude-rev-cookies.json \
#   CLAUDE_REV_WATCH=3600 \
#   ./push_jar.sh
#
#   CLAUDE_REV_WATCH=0  -> run once (default)
#   CLAUDE_REV_WATCH=N  -> refresh + push every N seconds
#   CLAUDE_REV_JAR_NAME -> X-Jar-Name header for the pool slot (optional)
set -uo pipefail

SERVER="${CLAUDE_REV_SERVER:-http://localhost:8000}"
JAR="${CLAUDE_REV_JAR:-/tmp/claude-rev-cookies.json}"
TOKEN="${CLAUDE_REV_ADMIN_TOKEN:-}"
JAR_NAME="${CLAUDE_REV_JAR_NAME:-}"
WATCH="${CLAUDE_REV_WATCH:-0}"

push_once() {
  echo "[*] refreshing jar via fetch_cookies.sh ..."
  CLAUDE_JAR="$JAR" ./fetch_cookies.sh
  rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "[!] fetch_cookies.sh failed (exit $rc) — not pushing" >&2
    return "$rc"
  fi
  [ -f "$JAR" ] || { echo "[!] jar missing after refresh" >&2; return 1; }

  local args=(-fsS -X POST "$SERVER/admin/update-jar"
    -H "Content-Type: application/json"
    --data-binary @"$JAR")
  [ -n "$TOKEN" ] && args+=(-H "Authorization: Bearer $TOKEN")
  [ -n "$JAR_NAME" ] && args+=(-H "X-Jar-Name: $JAR_NAME")
  curl "${args[@]}" || { echo "[!] push to $SERVER failed" >&2; return 1; }
  echo
  echo "[+] pushed $(wc -c < "$JAR") bytes -> $SERVER/admin/update-jar"
}

if [ "$WATCH" -gt 0 ]; then
  while :; do
    push_once || true
    echo "[*] next refresh+push in ${WATCH}s ..."
    sleep "$WATCH"
  done
else
  push_once
  exit $?
fi