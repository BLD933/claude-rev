"""Token / cost estimation helpers."""
from datetime import datetime, timezone

from .config import PRICING_PER_MT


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
    if not ms:
        return "?"
    try:
        ts = int(ms)
    except (TypeError, ValueError):
        ts = 0
    if ts == 0:
        return "?"
    return datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%H:%MZ")