"""Shared constants and configuration for claude-rev."""
import json
import os

BASE = "https://claude.ai"
JAR_DEFAULT = os.path.expanduser("~/.config/claude-rev/cookies.json")
ORG_DEFAULT = os.environ.get("CLAUDE_ORG", "")
FETCH_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fetch_cookies.sh")
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/150.0.0.0 Safari/537.36"
)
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
TIMEZONE = "Africa/Casablanca"
LOCALE = "en-US"

PRICING_PER_MT = {
    "claude-haiku-4-5":          (1.0,  5.0),
    "claude-haiku-4-5-20251001": (1.0,  5.0),
    "claude-sonnet-4-5":         (3.0,  15.0),
    "claude-sonnet-4-5-20250929":(3.0,  15.0),
    "claude-sonnet-4-6":         (3.0,  15.0),
    "claude-opus-4-7":           (15.0, 75.0),
    "claude-3-opus-20240229":    (15.0, 75.0),
}

CREATE_CONVERSATION_PARAMS = {
    "name": "",
    "include_conversation_preferences": True,
    "paprika_mode": None,
    "compass_mode": None,
    "tool_search_mode": "auto",
    "is_temporary": False,
    "enabled_imagine": True,
}

# Per-model extra body fields (effort, thinking_mode, etc.)
MODEL_BODY_EXTRAS = {
    "claude-sonnet-4-6": {"effort": "low", "thinking_mode": "off"},
}


def resolve_model(name: str) -> str:
    return MODEL_ALIASES.get(name.strip().lower(), name.strip())


def org_from_jar(path):
    """Read org uuid from the jar's lastActiveOrg cookie."""
    try:
        with open(path) as f:
            return json.load(f).get("lastActiveOrg", "")
    except Exception:
        return ""
