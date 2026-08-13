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

ORG="${2:-${CLAUDE_ORG:-}}"
JAR="${CLAUDE_JAR:-/tmp/claude-rev-cookies.json}"
MCP="http://127.0.0.1:9876"
WATCH="${WATCH:-0}"
if [ "${1:-}" = "--watch" ]; then WATCH="${2:-60}"; fi

# Derive ORG from the existing jar's lastActiveOrg cookie if not given on the
# CLI or via CLAUDE_ORG — the org uuid lives in the jar, so it must not be
# hardcoded. Priority: positional arg > CLAUDE_ORG > jar lastActiveOrg.
if [ -z "$ORG" ] && [ -f "$JAR" ]; then
  ORG=$(python3 - "$JAR" <<'PY'
import json, sys
try:
    print(json.load(open(sys.argv[1])).get("lastActiveOrg", ""))
except Exception:
    print("")
PY
)
fi
# Marker request needs no org (client-health echoes fresh __cf_bm Set-Cookie).
MARKER_URL="https://claude.ai/edge-api/client-health/check?platform=web&bundle=1786484189"
if [ -n "$ORG" ]; then
  MARKER_URL="https://claude.ai/api/organizations/$ORG?x="
fi

direct_marker() {
  # direct marker GET (no proxy) with Chrome TLS impersonation; merges fresh __cf_bm
  MARKER="$1" MARKER_URL="$MARKER_URL" python3 - <<'PY'
import json, os
from curl_cffi import requests as cr
marker, url = os.environ["MARKER"], os.environ["MARKER_URL"]
cookies = {}
if os.path.exists(os.environ.get("JAR_PATH", "/nonexistent")):
    try:
        cookies = json.load(open(os.environ["JAR_PATH"]))
    except Exception:
        pass
try:
    r = cr.get(url + marker, impersonate="chrome", cookies=cookies, timeout=20)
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

browser_jar() {
  # read claude.ai cookies straight from the local browser cookie DBs
  # (Chrome all profiles, Brave, Chromium, Firefox) — decryption via
  # browser_cookie3 (keyring). Primary source; no Burp, no MITM.
  # Prefers the most-recently-used profile that still holds a sessionKey;
  # merges the marker response (fresh __cf_bm) and writes the final jar.
  # Exit: 0 written, 1 no usable sessionKey found (caller falls back to Burp).
  MARKER_RESP="/tmp/fc_resp_cookies.json" JAR_PATH="$JAR" python3 - <<'PY'
import json, os, glob, sys

def prof_jar(path):
    import browser_cookie3
    try:
        cj = browser_cookie3.chrome(cookie_file=path)
    except Exception:
        return {}
    out = {}
    for c in cj:
        if c.domain.endswith("claude.ai"):
            out[c.name] = c.value
    return out

def firefox_jar():
    import browser_cookie3
    try:
        cj = browser_cookie3.firefox(domain_name=".claude.ai")
    except Exception:
        return {}
    return {c.name: c.value for c in cj}

best, best_key = {}, (-1, -1.0)
for base in (os.path.expanduser("~/.config/google-chrome"),
             os.path.expanduser("~/.config/BraveSoftware/Brave-Browser"),
             os.path.expanduser("~/.config/chromium")):
    if not os.path.isdir(base):
        continue
    profiles = sorted(glob.glob(os.path.join(base, "Profile *"))) + [os.path.join(base, "Default")]
    for prof in profiles:
        for db in (os.path.join(prof, "Cookies"), os.path.join(prof, "Network", "Cookies")):
            if not os.path.isfile(db):
                continue
            try:
                mtime = os.path.getmtime(db)
            except OSError:
                mtime = 0.0
            jar = prof_jar(db)
            if not jar.get("sessionKey"):
                continue
            key = (1 if "lastActiveOrg" in jar else 0, mtime)
            if key > best_key:
                best_key, best = key, jar

if not best.get("sessionKey"):
    best = firefox_jar()
if not best.get("sessionKey"):
    sys.exit(1)

try:
    best.update(json.load(open(os.environ["MARKER_RESP"])))
except OSError:
    pass

priority = ["sessionKey", "sessionKeyV3", "routingHint", "cf_clearance", "lastActiveOrg",
            "activitySessionId", "anthropic-device-id", "__cf_bm", "_cfuvid"]
ordered = {}
for k in priority:
    if k in best:
        ordered[k] = best.pop(k)
ordered.update(best)
jar_path = os.environ["JAR_PATH"]
with open(jar_path, "w") as f:
    json.dump(ordered, f, indent=2)
print(f"OK: {len(ordered)} cookies -> {jar_path} "
      f"(browser DB, sessionKey={'present' if 'sessionKey' in ordered else 'MISSING'}, "
      f"cf_clearance={'present' if 'cf_clearance' in ordered else 'MISSING'}, "
      f"__cf_bm={('set' if '__cf_bm' in ordered else 'MISSING')})")
PY
}

fetch_once() {
  local marker="auto_$(date +%s%N | cut -c1-13)"
  local status
  # no stale marker response from a previous run may leak into the merge
  rm -f /tmp/fc_resp_cookies.json

  # 1. primary: read the browser's own cookie DB (all Chrome profiles +
  #    Brave/Chromium/Firefox). No Burp, no MITM, always current.
  if browser_jar; then
    # 2. validate with the FRESH browser cookies (this was the bug: the old
    #    flow marked with a stale jar, fell back to stale history on 403, and
    #    retried with a dead sessionKey -> account_session_invalid)
    JAR_PATH="$JAR" status=$(direct_marker "$marker")
    if [ "$status" = "000" ]; then
      echo "FAIL: marker request failed (curl_cffi missing?) — $(cat /tmp/fc_err.txt 2>/dev/null)" >&2
      return 2
    fi
    if [ "$status" = "200" ]; then
      echo "DIRECT OK: browser-session marker 200 (cf_clearance live)" >&2
    fi
    # 3. merge the fresh __cf_bm the marker response just minted
    JAR_PATH="$JAR" MARKER_RESP="/tmp/fc_resp_cookies.json" python3 - <<'PY'
import json, os, sys
resp = os.environ["MARKER_RESP"]
if os.path.exists(resp):
    try:
        fresh = json.load(open(resp))
    except Exception:
        fresh = {}
    if fresh:
        jar_path = os.environ["JAR_PATH"]
        jar = json.load(open(jar_path))
        jar.update({k: v for k, v in fresh.items() if k in
                    ("__cf_bm", "cf_clearance", "_cfuvid")})
        json.dump(jar, open(jar_path, "w"), indent=2)
        print(f"    merged {len(fresh)} fresh response cookies (__cf_bm={'set' if '__cf_bm' in fresh else 'n/a'})", file=sys.stderr)
PY
    return 0
  fi
  echo "NOTE: no sessionKey in browser cookie DBs — falling back to Burp history" >&2

  # 4. fallback: direct marker (old jar), then the NEWEST browser request to
  #    claude.ai from Burp history
  JAR_PATH="$JAR" status=$(direct_marker "$marker")
  if [ "$status" = "000" ]; then
    echo "FAIL: marker request failed (curl_cffi missing?) — $(cat /tmp/fc_err.txt 2>/dev/null)" >&2
    return 2
  fi
  if [ "$status" = "403" ]; then
    echo "NOTE: direct marker challenged (403) — continuing to extraction" >&2
  fi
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
    -d "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/call\",\"params\":{\"name\":\"$tool\",\"arguments\":{\"regex\":\"Host: claude\\\\.ai\",\"count\":1000,\"offset\":0}}}" \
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