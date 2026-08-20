from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class LeagueStrategy:
    league: str
    threshold: float
    q: float  # estimated win probability for Kelly


# Best positive-ROI thresholds from fine grid; q = in-sample win rates.
STRATEGY: dict[str, LeagueStrategy] = {
    "epl": LeagueStrategy("epl", threshold=0.96, q=0.9889),
    "mlb": LeagueStrategy("mlb", threshold=0.94, q=0.9833),
    "nfl": LeagueStrategy("nfl", threshold=0.95, q=0.9959),
}

DEFAULT_KELLY_MULT = 0.25
DEFAULT_BANKROLL = 1000.0
DEFAULT_MAX_FRACTION = 0.25  # hard cap even if Kelly wants more
DEFAULT_MIN_STAKE_USD = 1.0
DEFAULT_MAX_STAKE_USD = 250.0
DEFAULT_MIN_SHARES = 5.0  # Polymarket typical minimum
MONEYLINE_ONLY = True
ACTIVE_GAMES_ONLY = True
PREGAME_HOURS = 12.0  # include today's upcoming slate, not week-ahead futures
IN_PLAY_HOURS = 8.0
# Scan deeper through Gamma pages to find live games (lists are often future-first)
MAX_EVENTS_SCANNED_PER_LEAGUE = 400
# Display-only IANA timezone for TUI timestamps (storage stays UTC).
DEFAULT_UI_TIMEZONE = "UTC"
UI_TIMEZONE = os.environ.get("STEAMROLLER_UI_TIMEZONE", DEFAULT_UI_TIMEZONE).strip() or DEFAULT_UI_TIMEZONE

STRATEGY_LEAGUES = tuple(STRATEGY.keys())
