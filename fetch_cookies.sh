#!/usr/bin/env bash
# fetch_cookies.sh — fully-automated claude.ai cookie jar refresh.
# No Chrome MCP / no agent needed:
#   1. direct marker request with curl_cffi (Chrome TLS impersonation) to
#      refresh __cf_bm from the response Set-Cookie
#      (through the Burp proxy CF challenges us — Burp's Java TLS stack is
#      not a browser fingerprint; direct connections are fine)
#   2. read the NEWEST browser request to claude.ai from Burp's history via
#      its MCP endpoint (streamable HTTP JSON-RPC on 127.0.0.1:9876) and
#      extract its full Cookie header (sessionKey/routingHint/cf_clearance...)
#   3. merge the two into the client jar
#
# Usage:  ./fetch_cookies.sh [--watch N] [ORG_UUID]
#   --watch N   re-run every N seconds (default: run once)
#   ORG_UUID    org uuid (default: the known one)
#
# Output:  $CLAUDE_JAR (default /tmp/claude-rev-cookies.json)
# Exit:    0 success, 1 Cloudflare challenge (reload browser, rerun),
#          2 Burp/MCP unreachable or missing curl_cffi.
set -uo pipefail

ORG="${2:-1fd0b23a-f28f-45d8-aac4-81101a721a49}"
JAR="${CLAUDE_JAR:-/tmp/claude-rev-cookies.json}"
MCP="http://127.0.0.1:9876"
WATCH="${WATCH:-0}"
if [ "${1:-}" = "--watch" ]; then WATCH="${2:-60}"; fi

direct_marker() {
  # direct marker GET (no proxy) with Chrome TLS impersonation; merges fresh __cf_bm
  MARKER="$1" ORG="$ORG" python3 - <<'PY'
import json, os
from curl_cffi import requests as cr
marker, org = os.environ["MARKER"], os.environ["ORG"]
cookies = {}
if os.path.exists(os.environ.get("JAR_PATH", "/nonexistent")):
    try:
        cookies = json.load(open(os.environ["JAR_PATH"]))
    except Exception:
        pass
try:
    r = cr.get(f"https://claude.ai/api/organizations/{org}?x={marker}",
               impersonate="chrome", cookies=cookies, timeout=20)
    with open("/tmp/fc_status.txt", "w") as f:
        f.write(str(r.status_code))
    with open("/tmp/fc_resp_cookies.json", "w") as f:
        json.dump(dict(r.cookies), f)
except Exception as e:
    with open("/tmp/fc_status.txt", "w") as f:
        f.write("000")
    with open("/tmp/fc_err.txt", "w") as f:
        f.write(repr(e))
PY
  cat /tmp/fc_status.txt 2>/dev/null || echo "000"
}

fetch_once() {
  # 1. direct marker: refresh __cf_bm, prove the session is alive
  local marker="auto_$(date +%s%N | cut -c1-13)"
  local status
  JAR_PATH="$JAR" status=$(direct_marker "$marker")

  if [ "$status" = "000" ]; then
    echo "FAIL: marker request failed (curl_cffi missing?) — $(cat /tmp/fc_err.txt 2>/dev/null)" >&2
    return 2
  fi
  if [ "$status" = "403" ]; then
    echo "NOTE: direct marker challenged (403) — browser cookies are the source of truth; continuing to extraction" >&2
  fi

  # 2. pull the NEWEST browser request to claude.ai from Burp history
  local sid tool
  curl -sN --max-time 30 "$MCP/" > /tmp/fc_sse.txt &
  local reader=$!
  sleep 1.5
  sid=$(grep -oE 'sessionId=[a-f0-9-]+' /tmp/fc_sse.txt | head -1)
  if [ -z "$sid" ]; then
    echo "FAIL: Burp MCP endpoint unreachable ($MCP)" >&2
    return 2
  fi

  curl -s --max-time 5 -X POST "$MCP/?$sid" \
    -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"claude-rev","version":"1"}}}' \
    -o /tmp/fc_post1.txt
  sleep 0.8
  curl -s --max-time 5 -X POST "$MCP/?$sid" \
    -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":3,"method":"tools/list","params":{}}' \
    -o /tmp/fc_tools.txt
  sleep 3
  tool=$( { cat /tmp/fc_sse.txt /tmp/fc_tools.txt 2>/dev/null; } | grep -oE '"name":"[^"]*history_regex"' | head -1 | cut -d'"' -f4)
  [ -z "$tool" ] && tool="get_proxy_http_history_regex"
  curl -sN --max-time 10 -X POST "$MCP/?$sid" \
    -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/call\",\"params\":{\"name\":\"$tool\",\"arguments\":{\"regex\":\"Host: claude\\\\.ai\",\"count\":100,\"offset\":0}}}" \
    -o /tmp/fc_post2.txt
  sleep 2.5
  wait "$reader" 2>/dev/null || true

  # 3. extract the newest Cookie header from the MCP result; merge __cf_bm
  MARKER="$marker" python3 - "$JAR" <<'PY'
import json, os, re, sys
jar_path = sys.argv[1]

def candidates():
    for path in ("/tmp/fc_sse.txt", "/tmp/fc_post1.txt", "/tmp/fc_post2.txt"):
        try:
            yield path, open(path, "rb").read().decode("utf-8", "replace").replace("\r\n", "\n")
        except OSError:
            pass

def jsonrpc_objects(text):
    """Yield JSON-RPC messages from raw transport text: SSE event blocks,
    bare JSON bodies, or JSON embedded in a larger stream (balanced braces)."""
    for block in text.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        if block.startswith("event: "):
            data = "\n".join(l[6:] for l in block.split("\n") if l.startswith("data: "))
            block = data.strip()
        if not block:
            continue
        try:
            yield json.loads(block)
            continue
        except Exception:
            pass
        for m in re.finditer(r"\{", block):
            depth = 0
            for i in range(m.start(), len(block)):
                if block[i] == "{":
                    depth += 1
                elif block[i] == "}":
                    depth -= 1
                    if depth == 0:
                        try:
                            yield json.loads(block[m.start():i + 1])
                        except Exception:
                            pass
                        break

found = None
for path, text in candidates():
    for r in jsonrpc_objects(text):
        if isinstance(r, dict) and r.get("id") == 2 and "result" in r:
            found = r
            break
    if found:
        break

if found is None:
    sys.exit(1)

content = found["result"]["content"]
if isinstance(content, str):
    payload = content
else:
    payload = content[0]["text"] if content and isinstance(content[0], dict) else str(content)

# Tolerate both formats: an old-style JSON array or the new JSONL blob
# (one item per line; items may be truncated mid-JSON but the leading
# "request" field is always complete since it carries the Cookie header).
jar, newest = {}, None
raw_candidates = []
if isinstance(payload, str):
    text_candidates = [payload]
else:
    text_candidates = []
    for it in payload:
        if isinstance(it, dict) and isinstance(it.get("text"), str):
            text_candidates.append(it["text"])
        else:
            raw_candidates.append(it)

items = []
for it in raw_candidates:
    if isinstance(it, dict):
        items.append(it)
for text_blob in text_candidates:
    for line in text_blob.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                items.append(obj)
            continue
        except Exception:
            pass
        m = re.match(r'\{"request":"((?:\\.|[^"\\])*)"', line)
        if m:
            try:
                req = json.loads('"' + m.group(1) + '"')
            except Exception:
                req = m.group(1)
            items.append({"request": req})

for item in items:
    if isinstance(item, dict):
        req = item.get("request") or item.get("requestBody") or ""
        if "Host: claude.ai" in req and "Cookie:" in req:
            newest = req  # history is oldest-first; last one wins
if newest is None:
    sys.exit(1)

hm = re.search(r"Cookie: (.*?)(\r?\n|$)", newest)
if not hm:
    sys.exit(1)
jar = {k.strip(): v.strip() for k, v in re.findall(r"([^=;]+)=([^;]*)", hm.group(1))}
try:
    jar.update(json.load(open("/tmp/fc_resp_cookies.json")))
except OSError:
    pass

priority = ["sessionKey", "sessionKeyV3", "routingHint", "cf_clearance", "lastActiveOrg",
            "activitySessionId", "anthropic-device-id", "__cf_bm", "_cfuvid"]
ordered = {}
for k in priority:
    if k in jar:
        ordered[k] = jar.pop(k)
ordered.update(jar)
with open(jar_path, "w") as f:
    json.dump(ordered, f, indent=2)
print(f"OK: {len(ordered)} cookies -> {jar_path} "
      f"(sessionKey={'present' if 'sessionKey' in ordered else 'MISSING'}, "
      f"cf_clearance={'present' if 'cf_clearance' in ordered else 'MISSING'}, "
      f"__cf_bm={('set' if '__cf_bm' in ordered else 'MISSING')})")
PY
  if [ $? -eq 0 ]; then return 0; fi
  if [ "$status" = "403" ]; then
    echo "FAIL: no browser traffic to claude.ai in Burp history — reload claude.ai in the browser, then rerun" >&2
    return 1
  fi
  return 2
}

rc=0
if [ "$WATCH" -gt 0 ]; then
  while :; do
    fetch_once || rc=$?
    echo "next fetch in ${WATCH}s..."
    sleep "$WATCH"
  done
else
  fetch_once
  rc=$?
fi
exit $rc