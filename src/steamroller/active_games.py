from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from .timeutil import parse_ts

# Include games that are live, or about to start / recently started.
DEFAULT_PREGAME_HOURS = 12.0
DEFAULT_IN_PLAY_HOURS = 8.0  # fallback window after start if `live` flag is missing
DEFAULT_LIVE_FLAG_MAX_AHEAD_HOURS = 12.0  # ignore bogus live=true far before tip


def event_game_start(event: dict[str, Any]) -> datetime | None:
    """Best-effort scheduled start from event / nested moneyline market."""
    ts = parse_ts(event.get("startTime"))
    if ts:
        return ts
    for market in event.get("markets") or []:
        ts = parse_ts(market.get("gameStartTime"))
        if ts:
            return ts
    # date-only fallback
    event_date = event.get("eventDate")
    if event_date and "T" not in str(event_date):
        return parse_ts(f"{event_date}T00:00:00Z")
    return parse_ts(event_date)


def is_currently_active_game(
    event: dict[str, Any],
    *,
    now: datetime | None = None,
    pregame_hours: float = DEFAULT_PREGAME_HOURS,
    in_play_hours: float = DEFAULT_IN_PLAY_HOURS,
    live_flag_max_ahead_hours: float = DEFAULT_LIVE_FLAG_MAX_AHEAD_HOURS,
) -> bool:
    """True for in-progress (or imminent) games — not far-future or finished leftovers."""
    now = now or datetime.now(timezone.utc)
    if event.get("ended") is True:
        return False
    if event.get("closed") is True:
        return False

    start = event_game_start(event)
    live = event.get("live") is True
    if live and start and start > now + timedelta(hours=live_flag_max_ahead_hours):
        live = False  # bad/stale live flag

    if live:
        return True

    if start is None:
        return False

    # Imminent pregame
    if now < start <= now + timedelta(hours=pregame_hours):
        return True

    # Started recently but live flag not set / lagging
    if start <= now < start + timedelta(hours=in_play_hours):
        return True

    return False
