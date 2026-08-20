from __future__ import annotations

from typing import Any, Iterable

from .gamma import GammaClient


def list_leagues(gamma: GammaClient) -> list[dict[str, Any]]:
    leagues: list[dict[str, Any]] = []
    for row in gamma.sports():
        series = row.get("series")
        if not series:
            continue
        leagues.append(
            {
                "sport": str(row.get("sport") or "").lower(),
                "name": row.get("name") or row.get("sport"),
                "series_id": str(series),
                "primary_tag_id": str(row.get("primaryTagId") or ""),
            }
        )
    return leagues


def filter_leagues(
    leagues: Iterable[dict[str, Any]],
    wanted: Iterable[str] | None,
) -> list[dict[str, Any]]:
    items = list(leagues)
    if not wanted:
        return items
    wanted_set = {w.strip().lower() for w in wanted if w.strip()}
    return [L for L in items if L["sport"] in wanted_set]


# Sensible default for first research runs (in/near season + liquid)
DEFAULT_LEAGUES = ("mlb", "nba", "nfl", "nhl", "epl", "mls", "mma", "ufc")
