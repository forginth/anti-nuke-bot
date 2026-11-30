"""Time helpers — humanised deltas, Discord timestamps, duration parsing."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

MAX_TIMEOUT = timedelta(days=28)  # Discord's hard cap on member timeouts


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def from_ts(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def format_dt(dt: datetime, style: str = "R") -> str:
    """Discord dynamic timestamp markup."""
    return f"<t:{int(dt.timestamp())}:{style}>"


def humanize(td: timedelta, parts: int = 3) -> str:
    seconds = int(td.total_seconds())
    if seconds <= 0:
        return "0s"
    out: list[str] = []
    for div, unit in ((86400, "d"), (3600, "h"), (60, "m"), (1, "s")):
        value, seconds = divmod(seconds, div)
        if value:
            out.append(f"{value}{unit}")
    return " ".join(out[:parts])


_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_TOKEN = re.compile(r"(\d+)\s*([smhdw])", re.IGNORECASE)
_FULL = re.compile(r"^\s*(?:\d+\s*[smhdw]\s*)+$", re.IGNORECASE)


def parse_duration(text: str | None) -> timedelta | None:
    """Parse compact durations: ``30s``, ``10m``, ``6h``, ``3d``, ``1w`` — and
    compounds such as ``1h30m`` or ``2d 12h``. Returns ``None`` if unparsable or zero."""
    if not text or not _FULL.match(text):
        return None
    total = sum(int(n) * _UNIT[u.lower()] for n, u in _TOKEN.findall(text))
    if total <= 0:
        return None
    # Guard against absurd values overflowing datetime arithmetic (≈ 100 years max).
    return timedelta(seconds=min(total, 100 * 365 * 86400))


def clamp_timeout(td: timedelta, max_days: float = 28.0) -> timedelta:
    """Discord timeouts cap at 28 days."""
    cap = timedelta(days=max_days)
    return td if td <= cap else cap
