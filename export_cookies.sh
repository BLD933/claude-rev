#!/usr/bin/env bash
# export_cookies.sh — refresh the claude.ai cookie jar used by claude_client.py
#
# Usage:
#   1. (chrome-mcp) in the claude.ai tab run a same-origin fetch with a unique marker:
#        chrome_javascript: fetch('/api/organizations/{ORG}?x=cookexp_<timestamp>',
#                                 {credentials:'include', headers:{Accept:'application/json'}})
#      (document.cookie alone is NOT enough: sessionKey is HttpOnly and the bridge redacts it)
#   2. (burp-mcp) regex-search history for the marker, copy the request's "Cookie: ..." line.
#   3. Paste that Cookie header value into this script's stdin:
#        echo '<full Cookie header value>' | ./export_cookies.sh > cookies.json
#
# Output: flat JSON dict {name: value} for claude_client.py --cookies.

set -euo pipefail

cookie_header="$(cat)"
python3 - "$cookie_header" <<'PY'
import json, re, sys
header = sys.argv[1]
jar = {k.strip(): v.strip() for k, v in re.findall(r"([^=;]+)=([^;]*)", header)}
priority = ["sessionKey", "sessionKeyV3", "routingHint", "cf_clearance", "lastActiveOrg",
            "activitySessionId", "anthropic-device-id", "__cf_bm", "_cfuvid"]
ordered = {}
for k in priority:
    if k in jar:
        ordered[k] = jar.pop(k)
ordered.update(jar)
print(json.dumps(ordered))
PY