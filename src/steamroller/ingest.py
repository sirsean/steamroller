from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from .clob import ClobClient
from .db import init_db, insert_prices, upsert_league, upsert_market
from .gamma import GammaClient, normalize_market
from .http import PolymarketClient
from .sports import DEFAULT_LEAGUES, filter_leagues, list_leagues
from .timeutil import parse_ts, to_unix

# Gamma often returns closed series oldest-first; skip pre-CLOB-retention junk by default.
DEFAULT_MIN_END_DATE = datetime(2025, 1, 1, tzinfo=timezone.utc)


@dataclass
class IngestStats:
    leagues: int = 0
    events: int = 0
    events_skipped_old: int = 0
    markets: int = 0
    markets_with_history: int = 0
    price_points: int = 0
    skipped_no_tokens: int = 0
    skipped_unresolved: int = 0
    history_empty: int = 0


def _history_window(market: dict) -> tuple[int, int] | None:
    start = parse_ts(market.get("start_date"))
    end = parse_ts(market.get("closed_time")) or parse_ts(market.get("end_date"))
    if start is None or end is None:
        return None
    start = start - timedelta(days=1)
    end = end + timedelta(hours=6)
    return to_unix(start), to_unix(end)


def _find_recent_offset(
    gamma: GammaClient,
    series_id: str,
    min_end_date: datetime,
    *,
    page_size: int = 50,
    max_offset: int = 20000,
) -> int:
    """Gamma closed series lists are often oldest-first. Probe for first page with recent ends."""
    # Quick check: first page already recent?
    first = gamma.events(series_id=series_id, closed=True, limit=page_size, offset=0)
    if not first:
        return 0
    first_ends = [parse_ts(e.get("endDate")) for e in first]
    if any(ed and ed >= min_end_date for ed in first_ends):
        return 0

    lo, hi = 0, page_size
    # Expand hi until we see a recent event or run out
    while hi <= max_offset:
        batch = gamma.events(series_id=series_id, closed=True, limit=page_size, offset=hi)
        if not batch:
            break
        ends = [parse_ts(e.get("endDate")) for e in batch]
        if any(ed and ed >= min_end_date for ed in ends):
            break
        lo = hi
        hi *= 2
    else:
        return lo

    # Binary search between lo and hi for earliest recent page
    best = hi
    left, right = lo, hi
    while left <= right:
        mid = ((left + right) // 2) // page_size * page_size
        batch = gamma.events(series_id=series_id, closed=True, limit=page_size, offset=mid)
        if not batch:
            right = mid - page_size
            continue
        ends = [parse_ts(e.get("endDate")) for e in batch]
        if any(ed and ed >= min_end_date for ed in ends):
            best = mid
            right = mid - page_size
        else:
            left = mid + page_size
    return max(0, best)


def ingest_closed(
    conn: sqlite3.Connection,
    *,
    leagues: Iterable[str] | None = DEFAULT_LEAGUES,
    limit_per_league: int = 50,
    fidelity: int = 5,
    min_volume: float = 0.0,
    min_end_date: datetime | None = DEFAULT_MIN_END_DATE,
    max_events_scanned: int = 5000,
) -> IngestStats:
    """Ingest closed sports markets.

    `limit_per_league` counts markets that successfully get price history.
    Events older than `min_end_date` are skipped (Gamma series lists are often oldest-first).
    """
    init_db(conn)
    stats = IngestStats()

    with PolymarketClient() as http:
        gamma = GammaClient(http)
        clob = ClobClient(http)

        all_leagues = list_leagues(gamma)
        selected = filter_leagues(all_leagues, leagues)
        stats.leagues = len(selected)

        for league in selected:
            upsert_league(
                conn,
                league["sport"],
                league["name"],
                league["series_id"],
                league["primary_tag_id"],
            )
            start_offset = 0
            if min_end_date is not None:
                start_offset = _find_recent_offset(
                    gamma, league["series_id"], min_end_date
                )
                print(
                    f"  {league['sport']}: starting offset={start_offset}",
                    flush=True,
                )

            usable = 0
            scanned = 0
            for event in gamma.iter_events(
                series_id=league["series_id"],
                closed=True,
                page_size=50,
                max_events=max_events_scanned,
                start_offset=start_offset,
            ):
                scanned += 1
                stats.events += 1
                end = parse_ts(event.get("endDate"))
                if min_end_date is not None and (end is None or end < min_end_date):
                    stats.events_skipped_old += 1
                    continue

                event_id = str(event.get("id"))
                for raw in event.get("markets") or []:
                    if usable >= limit_per_league:
                        break
                    market = normalize_market(raw)
                    if not market["token_ids"]:
                        stats.skipped_no_tokens += 1
                        continue
                    if market["volume"] < min_volume:
                        continue
                    resolution = market["outcome_prices"]
                    resolved = (
                        market["uma_resolution_status"] == "resolved"
                        or (resolution and max(resolution) > 0.5 and min(resolution) < 0.5)
                        or (resolution and any(p >= 0.99 for p in resolution))
                    )
                    if not resolved or not resolution:
                        stats.skipped_unresolved += 1
                        continue

                    upsert_market(
                        conn,
                        {
                            "market_id": market["id"],
                            "condition_id": market["condition_id"],
                            "event_id": event_id,
                            "event_slug": event.get("slug"),
                            "event_title": event.get("title"),
                            "league": league["sport"],
                            "question": market["question"],
                            "slug": market["slug"],
                            "outcomes_json": json.dumps(market["outcomes"]),
                            "token_ids_json": json.dumps(market["token_ids"]),
                            "resolution_json": json.dumps(resolution),
                            "volume": market["volume"],
                            "start_date": market["start_date"],
                            "end_date": market["end_date"],
                            "closed_time": market["closed_time"],
                            "closed": 1,
                            "resolved": 1,
                        },
                    )
                    stats.markets += 1

                    window = _history_window(market)
                    if window is None:
                        stats.history_empty += 1
                        continue
                    start_ts, end_ts = window
                    any_points = False
                    for token_id in market["token_ids"]:
                        points = clob.prices_history_range(
                            token_id,
                            start_ts,
                            end_ts,
                            fidelity=fidelity,
                        )
                        n = insert_prices(conn, token_id, points)
                        stats.price_points += n
                        if n:
                            any_points = True
                    if not any_points:
                        stats.history_empty += 1
                        continue

                    stats.markets_with_history += 1
                    usable += 1
                conn.commit()
                if usable >= limit_per_league:
                    break
            print(
                f"  {league['sport']}: usable_with_history={usable} "
                f"events_scanned={scanned}",
                flush=True,
            )

    return stats


def default_db_path() -> Path:
    return Path("data/steamroller.db")
