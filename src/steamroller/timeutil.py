from __future__ import annotations

import datetime as dt
import os
from datetime import timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import DEFAULT_UI_TIMEZONE


def parse_ts(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    s = value.strip()
    # Gamma closedTime often looks like "2025-10-04 06:38:01+00"
    if " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    if s.endswith("+00"):
        s = s + ":00"
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def to_unix(value: dt.datetime) -> int:
    return int(value.timestamp())


def ui_timezone_name() -> str:
    raw = os.environ.get("STEAMROLLER_UI_TIMEZONE", DEFAULT_UI_TIMEZONE)
    return (raw or DEFAULT_UI_TIMEZONE).strip() or DEFAULT_UI_TIMEZONE


@lru_cache(maxsize=16)
def _zoneinfo(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return ZoneInfo(DEFAULT_UI_TIMEZONE)


def ui_zone(name: str | None = None) -> ZoneInfo:
    """Resolve display timezone; invalid names fall back to UTC."""
    return _zoneinfo(name or ui_timezone_name())


def to_ui(value: str | int | float | dt.datetime | None) -> dt.datetime | None:
    """Convert a UTC instant (ISO string, unix seconds, or datetime) to UI local time."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        parsed = dt.datetime.fromtimestamp(float(value), tz=timezone.utc)
    elif isinstance(value, dt.datetime):
        parsed = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        parsed = parsed.astimezone(timezone.utc)
    else:
        parsed = parse_ts(str(value))
    if parsed is None:
        return None
    return parsed.astimezone(ui_zone())


def format_ui(
    value: str | int | float | dt.datetime | None,
    *,
    fmt: str = "%m-%d %H:%M",
    empty: str = "—",
) -> str:
    local = to_ui(value)
    if local is None:
        return empty
    return local.strftime(fmt)
