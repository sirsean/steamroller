from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .active_games import is_currently_active_game
from .clob import AskLevel, executable_ask_usd, fetch_asks
from .config import (
    ACTIVE_GAMES_ONLY,
    DEFAULT_BANKROLL,
    DEFAULT_KELLY_MULT,
    DEFAULT_MAX_FRACTION,
    DEFAULT_MAX_STAKE_USD,
    DEFAULT_MIN_SHARES,
    DEFAULT_MIN_STAKE_USD,
    IN_PLAY_HOURS,
    MAX_EVENTS_SCANNED_PER_LEAGUE,
    MONEYLINE_ONLY,
    PREGAME_HOURS,
    STRATEGY,
    STRATEGY_LEAGUES,
    LeagueStrategy,
)
from .db import (
    available_bankroll,
    get_bankroll,
    init_db,
    insert_bet,
    insert_signal,
    set_bankroll,
    upsert_league,
    upsert_market,
)
from .gamma import GammaClient, normalize_market
from .http import HttpError, PolymarketClient
from .kelly import kelly_fraction
from .sports import filter_leagues, list_leagues
from .strategy import outcome_won
from .trading import Trader, dump_order, make_trader

BookFetcher = Callable[[str], list[AskLevel]]


NEAR_THRESHOLD_BAND = 0.05  # highlight when within 5¢ of threshold


@dataclass
class MonitorStats:
    scans: int = 0
    open_markets_seen: int = 0
    new_signals: int = 0
    bets_placed: int = 0
    bets_skipped: int = 0
    bets_failed: int = 0
    settled: int = 0


@dataclass
class MarketSnapshot:
    league: str
    market_id: str
    question: str
    event_title: str
    outcomes: list[str]
    prices: list[float]
    token_ids: list[str]
    threshold: float
    best_idx: int
    best_price: float
    best_label: str
    gap: float  # threshold - best_price (<=0 means at/above)
    zone: str  # triggered | near | watch
    ask_usd: float | None = None  # inside-ask USD at current Px
    ask_usd_at_target: float | None = None  # ask USD sitting at threshold T only
    ask_token_id: str = ""
    live: bool = False
    period: str = ""
    score: str = ""
    game_start: str = ""
    condition_id: str = ""
    slug: str = ""


@dataclass
class LogEvent:
    kind: str
    message: str
    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class ScanResult:
    stats: MonitorStats
    markets: list[MarketSnapshot] = field(default_factory=list)
    events: list[LogEvent] = field(default_factory=list)


@dataclass
class SizingLimits:
    kelly_mult: float = DEFAULT_KELLY_MULT
    max_fraction: float = DEFAULT_MAX_FRACTION
    min_stake_usd: float = DEFAULT_MIN_STAKE_USD
    max_stake_usd: float = DEFAULT_MAX_STAKE_USD
    min_shares: float = DEFAULT_MIN_SHARES
    starting_bankroll: float = DEFAULT_BANKROLL


@dataclass
class MonitorConfig:
    live: bool = False
    limits: SizingLimits = field(default_factory=SizingLimits)
    strategies: dict[str, LeagueStrategy] = field(default_factory=lambda: dict(STRATEGY))
    limit_per_league: int = 40
    moneyline_only: bool = MONEYLINE_ONLY
    active_games_only: bool = ACTIVE_GAMES_ONLY
    pregame_hours: float = PREGAME_HOURS
    in_play_hours: float = IN_PLAY_HOURS
    max_events_scanned_per_league: int = MAX_EVENTS_SCANNED_PER_LEAGUE


def _current_prices(market: dict) -> list[float]:
    prices = market.get("outcome_prices") or []
    return [float(p) for p in prices]


def size_bet(
    *,
    bankroll: float,
    price: float,
    q: float,
    limits: SizingLimits,
    executable_usd: float | None = None,
) -> tuple[float, float, str | None]:
    """Return (fraction, stake_usd, skip_reason).

    `executable_usd` is ask depth at or below the price we want. When set, stake
    is min(Kelly, that depth) and never raised above it (including min-share bump).
    """
    raw = kelly_fraction(q, price) * limits.kelly_mult
    frac = max(0.0, min(raw, limits.max_fraction))
    if frac <= 0:
        return 0.0, 0.0, "no_edge"
    stake = min(bankroll * frac, limits.max_stake_usd, bankroll)
    book_capped = False
    if executable_usd is not None:
        cap = max(0.0, float(executable_usd))
        if cap < stake:
            stake = cap
            book_capped = True
            frac = stake / bankroll if bankroll else 0.0
    if stake < limits.min_stake_usd:
        return frac, stake, "thin_book" if book_capped else "below_min_stake"
    shares = stake / price if price > 0 else 0.0
    if shares < limits.min_shares:
        # Bump to exchange minimum if bankroll (and book) allow
        need = limits.min_shares * price
        room = min(bankroll, limits.max_stake_usd)
        if executable_usd is not None:
            room = min(room, max(0.0, float(executable_usd)))
        if need <= room and need >= limits.min_stake_usd:
            stake = need
            frac = stake / bankroll if bankroll else 0.0
            return frac, stake, None
        if executable_usd is not None and float(executable_usd) < need:
            return frac, stake, "thin_book"
        return frac, stake, "below_min_shares"
    return frac, stake, None


def _best_outcome(prices: list[float], outcomes: list[str]) -> tuple[int, float, str]:
    best_idx = max(range(len(prices)), key=lambda i: prices[i])
    return best_idx, prices[best_idx], outcomes[best_idx]


def _zone(best_price: float, threshold: float, near_band: float = NEAR_THRESHOLD_BAND) -> str:
    if best_price >= threshold:
        return "triggered"
    if best_price >= threshold - near_band:
        return "near"
    return "watch"


def refresh_snapshot_prices(snap: MarketSnapshot) -> MarketSnapshot:
    """Recompute best/gap/zone after prices mutate in place."""
    prev_idx = snap.best_idx
    best_idx, best_price, best_label = _best_outcome(snap.prices, snap.outcomes)
    snap.best_idx = best_idx
    snap.best_price = best_price
    snap.best_label = best_label
    snap.gap = snap.threshold - best_price
    snap.zone = _zone(best_price, snap.threshold)
    if best_idx != prev_idx:
        snap.ask_usd = None
        snap.ask_usd_at_target = None
        snap.ask_token_id = ""
    return snap


def sort_snapshots(markets: list[MarketSnapshot]) -> list[MarketSnapshot]:
    markets.sort(
        key=lambda m: (
            {"triggered": 0, "near": 1, "watch": 2}.get(m.zone, 9),
            m.gap,
            m.league,
            m.question,
        )
    )
    return markets


def discover_markets(
    conn: sqlite3.Connection,
    cfg: MonitorConfig,
) -> list[MarketSnapshot]:
    """Discover active moneylines and upsert market rows (no betting)."""
    init_db(conn)
    markets: list[MarketSnapshot] = []
    leagues = tuple(cfg.strategies.keys()) or STRATEGY_LEAGUES

    with PolymarketClient() as http:
        gamma = GammaClient(http)
        selected = filter_leagues(list_leagues(gamma), leagues)
        for league_meta in selected:
            sport = league_meta["sport"]
            strat = cfg.strategies.get(sport)
            if strat is None:
                continue
            upsert_league(
                conn,
                league_meta["sport"],
                league_meta["name"],
                league_meta["series_id"],
                league_meta["primary_tag_id"],
            )

            active_events_kept = 0
            for event in gamma.iter_events(
                series_id=league_meta["series_id"],
                active=True,
                closed=False,
                page_size=50,
                max_events=cfg.max_events_scanned_per_league,
            ):
                if cfg.active_games_only and not is_currently_active_game(
                    event,
                    pregame_hours=cfg.pregame_hours,
                    in_play_hours=cfg.in_play_hours,
                ):
                    continue

                active_events_kept += 1
                if active_events_kept > cfg.limit_per_league:
                    break

                event_live = event.get("live") is True
                event_period = str(event.get("period") or "")
                event_score = str(event.get("score") or "")
                game_start = event.get("startTime") or event.get("eventDate") or ""

                for raw in event.get("markets") or []:
                    market = normalize_market(raw)
                    if not market["token_ids"] or not market["outcomes"]:
                        continue
                    if cfg.moneyline_only and market.get("sports_market_type") != "moneyline":
                        continue
                    prices = _current_prices(market)
                    if len(prices) != len(market["outcomes"]):
                        continue

                    best_idx, best_price, best_label = _best_outcome(
                        prices, market["outcomes"]
                    )
                    zone = _zone(best_price, strat.threshold)
                    snap = MarketSnapshot(
                        league=sport,
                        market_id=market["id"],
                        question=market["question"] or "",
                        event_title=event.get("title") or "",
                        outcomes=list(market["outcomes"]),
                        prices=list(prices),
                        token_ids=[str(t) for t in market["token_ids"]],
                        threshold=strat.threshold,
                        best_idx=best_idx,
                        best_price=best_price,
                        best_label=best_label,
                        gap=strat.threshold - best_price,
                        zone=zone,
                        live=event_live,
                        period=event_period,
                        score=event_score,
                        game_start=str(game_start),
                        condition_id=str(market.get("condition_id") or ""),
                        slug=str(market.get("slug") or ""),
                    )
                    markets.append(snap)

                    upsert_market(
                        conn,
                        {
                            "market_id": market["id"],
                            "condition_id": market["condition_id"],
                            "event_id": str(event.get("id")),
                            "event_slug": event.get("slug"),
                            "event_title": event.get("title"),
                            "league": sport,
                            "question": market["question"],
                            "slug": market["slug"],
                            "outcomes_json": json.dumps(market["outcomes"]),
                            "token_ids_json": json.dumps(market["token_ids"]),
                            "resolution_json": None,
                            "volume": market["volume"],
                            "start_date": market["start_date"],
                            "end_date": market["end_date"],
                            "closed_time": market["closed_time"],
                            "closed": 0,
                            "resolved": 0,
                        },
                    )
    conn.commit()
    return sort_snapshots(markets)


def _load_asks(token_id: str, book_fetcher: BookFetcher | None) -> list[AskLevel] | None:
    """Return asks, empty list if the book is missing, or None to retry later."""
    fetcher = book_fetcher or fetch_asks
    try:
        return fetcher(token_id)
    except HttpError as exc:
        if exc.status in (400, 404):
            return []
        return None
    except Exception:
        return None


def attempt_trigger_bet(
    conn: sqlite3.Connection,
    cfg: MonitorConfig,
    snap: MarketSnapshot,
    trader: Trader,
    *,
    now_ts: int | None = None,
    book_fetcher: BookFetcher | None = None,
) -> tuple[MonitorStats, list[LogEvent]]:
    """If snapshot is at/above threshold, create signal and place bet once."""
    stats = MonitorStats()
    events: list[LogEvent] = []
    if snap.zone != "triggered":
        return stats, events

    strat = cfg.strategies.get(snap.league)
    if strat is None:
        return stats, events

    now_ts = now_ts or int(time.time())
    mode = "live" if cfg.live else "paper"
    bankroll, available = available_bankroll(
        conn, snap.league, cfg.limits.starting_bankroll
    )

    token_id = snap.token_ids[snap.best_idx]
    executable: float | None = None
    if kelly_fraction(strat.q, snap.best_price) > 0:
        asks = _load_asks(token_id, book_fetcher)
        if asks is None:
            events.append(
                LogEvent(
                    kind="fail",
                    message=(
                        f"BOOK {snap.league.upper()} fetch failed; will retry · "
                        f"{snap.question[:40]}"
                    ),
                )
            )
            return stats, events
        executable = executable_ask_usd(asks, snap.best_price)

    frac, stake, skip_reason = size_bet(
        bankroll=available,
        price=snap.best_price,
        q=strat.q,
        limits=cfg.limits,
        executable_usd=executable,
    )

    signal_id = insert_signal(
        conn,
        market_id=snap.market_id,
        threshold=strat.threshold,
        outcome_index=snap.best_idx,
        outcome_label=snap.best_label,
        trigger_ts=now_ts,
        entry_price=snap.best_price,
        source="live",
    )
    if signal_id is None:
        return stats, events

    stats.new_signals = 1
    live_tag = f" [{snap.period} {snap.score}]" if snap.live else ""
    events.append(
        LogEvent(
            kind="signal",
            message=(
                f"SIGNAL {snap.league.upper()} {snap.best_label} @ {snap.best_price:.0%} "
                f"(T={strat.threshold:.0%}){live_tag} · {snap.question[:50]}"
            ),
        )
    )
    if skip_reason:
        insert_bet(
            conn,
            signal_id=signal_id,
            status="skipped",
            stake=stake,
            fraction=frac,
            token_id=token_id,
            mode=mode,
            bankroll_before=bankroll,
            bankroll_after=bankroll,
            skip_reason=skip_reason,
        )
        stats.bets_skipped = 1
        depth = f" depth=${executable:.2f}" if executable is not None else ""
        events.append(
            LogEvent(
                kind="skip",
                message=(
                    f"SKIP {snap.league.upper()} p={snap.best_price:.3f} "
                    f"reason={skip_reason}{depth} · {snap.question[:40]}"
                ),
            )
        )
        conn.commit()
        return stats, events

    order = trader.buy_market(token_id, stake, price_hint=snap.best_price)
    if not order.ok:
        insert_bet(
            conn,
            signal_id=signal_id,
            status="failed",
            stake=stake,
            fraction=frac,
            shares=order.shares,
            token_id=token_id,
            mode=mode,
            bankroll_before=bankroll,
            bankroll_after=bankroll,
            skip_reason=order.error or "order_failed",
        )
        stats.bets_failed = 1
        events.append(
            LogEvent(kind="fail", message=f"FAIL order · {order.error or dump_order(order)}")
        )
        conn.commit()
        return stats, events

    insert_bet(
        conn,
        signal_id=signal_id,
        status="open",
        stake=stake,
        fraction=frac,
        shares=order.shares,
        token_id=token_id,
        order_id=order.order_id,
        mode=mode,
        bankroll_before=bankroll,
    )
    stats.bets_placed = 1
    tag = "LIVE" if cfg.live else "PAPER"
    depth = f" depth=${executable:.2f}" if executable is not None else ""
    events.append(
        LogEvent(
            kind="bet",
            message=(
                f"{tag} BET {snap.league.upper()} {snap.best_label} @ {snap.best_price:.0%} "
                f"stake=${stake:.2f} (f={frac:.1%}{depth}) · {snap.question[:40]}"
            ),
        )
    )
    conn.commit()
    return stats, events


def scan_once(
    conn: sqlite3.Connection,
    cfg: MonitorConfig,
    trader: Trader | None = None,
    *,
    quiet: bool = False,
) -> ScanResult:
    init_db(conn)
    stats = MonitorStats(scans=1)
    events: list[LogEvent] = []
    trader = trader or make_trader(live=cfg.live)
    now_ts = int(time.time())

    markets = discover_markets(conn, cfg)
    stats.open_markets_seen = len(markets)

    for snap in markets:
        if snap.zone != "triggered":
            continue
        bet_stats, bet_events = attempt_trigger_bet(
            conn, cfg, snap, trader, now_ts=now_ts
        )
        stats.new_signals += bet_stats.new_signals
        stats.bets_placed += bet_stats.bets_placed
        stats.bets_skipped += bet_stats.bets_skipped
        stats.bets_failed += bet_stats.bets_failed
        events.extend(bet_events)
        if not quiet:
            for ev in bet_events:
                print(f"  {ev.message}")

    with PolymarketClient() as http:
        gamma = GammaClient(http)
        settled_n, settle_events = settle_open_bets(
            conn, gamma, cfg.limits.starting_bankroll, quiet=True
        )
        stats.settled += settled_n
        events.extend(settle_events)
        if not quiet:
            for ev in settle_events:
                print(f"  {ev.message}")
        conn.commit()

    events.insert(
        0,
        LogEvent(
            kind="scan",
            message=(
                f"SCAN done · {stats.open_markets_seen} moneylines · "
                f"{stats.new_signals} signals · {stats.bets_placed} bets · "
                f"{stats.bets_skipped} skipped · {stats.settled} settled"
            ),
        ),
    )
    return ScanResult(stats=stats, markets=markets, events=events)


def settle_open_bets(
    conn: sqlite3.Connection,
    gamma: GammaClient,
    default_bankroll: float,
    *,
    quiet: bool = False,
) -> tuple[int, list[LogEvent]]:
    open_bets = conn.execute(
        """
        SELECT pb.id AS bet_id, s.id AS signal_id, s.market_id, s.outcome_index,
               s.entry_price, s.threshold, m.slug, m.league, m.question,
               pb.stake, pb.shares, pb.bankroll_before
        FROM paper_bets pb
        JOIN signals s ON s.id = pb.signal_id
        JOIN markets m ON m.market_id = s.market_id
        WHERE pb.status = 'open' AND s.source = 'live'
        """
    ).fetchall()
    settled = 0
    events: list[LogEvent] = []
    for bet in open_bets:
        raw = gamma.fetch_market(market_id=str(bet["market_id"]), slug=bet["slug"])
        if not raw:
            continue
        market = normalize_market(raw)
        resolved = (
            market["closed"]
            or market.get("uma_resolution_status") == "resolved"
            or (
                market["outcome_prices"]
                and max(market["outcome_prices"]) >= 0.99
                and min(market["outcome_prices"]) <= 0.01
            )
        )
        if not resolved:
            continue
        resolution = market["outcome_prices"]
        if not resolution:
            continue
        won = outcome_won(resolution, int(bet["outcome_index"]))
        entry = float(bet["entry_price"])
        stake = float(bet["stake"] or 0.0)
        shares = float(bet["shares"] or (stake / entry if entry else 0.0))
        pnl_share = (1.0 - entry) if won else -entry
        if stake > 0:
            pnl_usd = (shares * 1.0 - stake) if won else -stake
        else:
            pnl_usd = pnl_share

        league = bet["league"]
        current = get_bankroll(conn, league, default_bankroll)
        after = current + pnl_usd
        set_bankroll(conn, league, after)

        conn.execute(
            """
            UPDATE paper_bets
            SET status = ?, pnl = ?, pnl_usd = ?, settled_at = ?, bankroll_after = ?
            WHERE id = ?
            """,
            (
                "won" if won else "lost",
                pnl_share,
                pnl_usd,
                datetime.now(timezone.utc).isoformat(),
                after,
                bet["bet_id"],
            ),
        )
        conn.execute(
            """
            UPDATE markets
            SET closed = 1, resolved = 1, resolution_json = ?, closed_time = ?
            WHERE market_id = ?
            """,
            (json.dumps(resolution), market["closed_time"], bet["market_id"]),
        )
        settled += 1
        msg = (
            f"SETTLE {league.upper()} {'WIN' if won else 'LOSS'} "
            f"pnl=${pnl_usd:+.2f} → bankroll ${after:.2f} · "
            f"{(bet['question'] or '')[:40]}"
        )
        events.append(LogEvent(kind="settle", message=msg))
        if not quiet:
            print(f"  {msg}")
    return settled, events


def live_bets_detail(
    conn: sqlite3.Connection,
    *,
    strategies: dict[str, LeagueStrategy] | None = None,
    statuses: tuple[str, ...] | None = None,
    limit: int | None = None,
) -> list[dict]:
    """Live-source bets, newest activity first (settle time, else trigger time)."""
    clauses = ["s.source = 'live'"]
    params: list = []
    if statuses:
        placeholders = ",".join("?" * len(statuses))
        clauses.append(f"pb.status IN ({placeholders})")
        params.extend(statuses)
    where = " AND ".join(clauses)
    rows = conn.execute(
        f"""
        SELECT pb.id, m.league, s.threshold, s.outcome_label, s.entry_price,
               pb.stake, pb.shares, pb.fraction, pb.mode, pb.status, pb.pnl, pb.pnl_usd,
               pb.skip_reason, pb.settled_at, s.trigger_ts,
               datetime(s.trigger_ts, 'unixepoch') AS opened_at,
               m.question
        FROM paper_bets pb
        JOIN signals s ON s.id = pb.signal_id
        JOIN markets m ON m.market_id = s.market_id
        WHERE {where}
        ORDER BY s.trigger_ts DESC, pb.id DESC
        """,
        params,
    ).fetchall()
    out = []
    for r in rows:
        league = r["league"]
        threshold = float(r["threshold"])
        if strategies is not None:
            strat = strategies.get(league)
            if strat is None or abs(strat.threshold - threshold) > 1e-9:
                continue
        pnl_usd = r["pnl_usd"]
        if pnl_usd is None and r["pnl"] is not None:
            pnl_usd = float(r["pnl"])
        elif pnl_usd is not None:
            pnl_usd = float(pnl_usd)
        out.append(
            {
                "id": r["id"],
                "league": league,
                "threshold": threshold,
                "outcome": r["outcome_label"],
                "entry_price": float(r["entry_price"]),
                "stake": float(r["stake"] or 0.0),
                "shares": float(r["shares"]) if r["shares"] is not None else None,
                "fraction": float(r["fraction"] or 0.0),
                "mode": r["mode"] or "paper",
                "status": r["status"],
                "pnl": float(r["pnl"]) if r["pnl"] is not None else None,
                "pnl_usd": pnl_usd,
                "skip_reason": r["skip_reason"],
                "settled_at": r["settled_at"],
                "opened_at": r["opened_at"],
                "trigger_ts": int(r["trigger_ts"]),
                "question": r["question"] or "",
            }
        )
    if limit is not None:
        return out[:limit]
    return out


def potential_win_usd(
    *,
    stake: float,
    entry_price: float,
    shares: float | None = None,
) -> float:
    """Profit if the bought outcome pays $1 (stake is returned plus this)."""
    if shares is not None and shares > 0:
        return max(0.0, shares - stake)
    if stake <= 0 or entry_price <= 0 or entry_price >= 1:
        return 0.0
    return stake * (1.0 - entry_price) / entry_price


def open_bets_detail(
    conn: sqlite3.Connection,
    *,
    strategies: dict[str, LeagueStrategy] | None = None,
) -> list[dict]:
    return live_bets_detail(conn, strategies=strategies, statuses=("open",))


def bets_history(
    conn: sqlite3.Connection,
    *,
    strategies: dict[str, LeagueStrategy] | None = None,
    limit: int = 200,
) -> list[dict]:
    """Placed, settled, skipped, and failed live bets for the history view."""
    return live_bets_detail(
        conn,
        strategies=strategies,
        statuses=("open", "won", "lost", "skipped", "failed"),
        limit=limit,
    )


def strategy_pnl_summary(
    conn: sqlite3.Connection,
    strategies: dict[str, LeagueStrategy],
    starting_bankroll: float,
) -> list[dict]:
    out = []
    for league, strat in strategies.items():
        bankroll = get_bankroll(conn, league, starting_bankroll)
        _, available = available_bankroll(conn, league, starting_bankroll)
        row = conn.execute(
            """
            SELECT
              COALESCE(SUM(CASE WHEN pb.status IN ('won','lost')
                THEN COALESCE(pb.pnl_usd, 0) ELSE 0 END), 0) AS realized_pnl,
              COALESCE(SUM(CASE WHEN pb.status = 'open'
                THEN COALESCE(pb.stake, 0) ELSE 0 END), 0) AS open_stake,
              SUM(CASE WHEN pb.status = 'open' THEN 1 ELSE 0 END) AS open_n,
              SUM(CASE WHEN pb.status = 'won' THEN 1 ELSE 0 END) AS wins,
              SUM(CASE WHEN pb.status = 'lost' THEN 1 ELSE 0 END) AS losses
            FROM paper_bets pb
            JOIN signals s ON s.id = pb.signal_id
            JOIN markets m ON m.market_id = s.market_id
            WHERE s.source = 'live' AND m.league = ?
              AND ABS(s.threshold - ?) < 1e-9
            """,
            (league, strat.threshold),
        ).fetchone()
        open_stake = float(row["open_stake"] or 0.0)
        out.append(
            {
                "league": league,
                "threshold": strat.threshold,
                "bankroll": bankroll,
                "available": available,
                "open_stake": open_stake,
                "pnl": bankroll - starting_bankroll,
                "realized_pnl": float(row["realized_pnl"] or 0.0),
                "open_n": int(row["open_n"] or 0),
                "wins": int(row["wins"] or 0),
                "losses": int(row["losses"] or 0),
            }
        )
    return out


def live_summary(
    conn: sqlite3.Connection,
    *,
    strategies: dict[str, LeagueStrategy] | None = None,
    statuses: tuple[str, ...] = ("open", "won", "lost", "skipped"),
) -> list[dict]:
    rows = conn.execute(
        """
        SELECT m.league, s.threshold, pb.mode,
               SUM(CASE WHEN pb.status = 'open' THEN 1 ELSE 0 END) AS open_bets,
               SUM(CASE WHEN pb.status IN ('won','lost') THEN 1 ELSE 0 END) AS settled,
               SUM(CASE WHEN pb.status = 'won' THEN 1 ELSE 0 END) AS wins,
               SUM(CASE WHEN pb.status IN ('won','lost') THEN COALESCE(pb.pnl_usd, pb.pnl, 0) ELSE 0 END) AS total_pnl,
               SUM(CASE WHEN pb.status = 'skipped' THEN 1 ELSE 0 END) AS skipped
        FROM paper_bets pb
        JOIN signals s ON s.id = pb.signal_id
        JOIN markets m ON m.market_id = s.market_id
        WHERE s.source = 'live'
        GROUP BY m.league, s.threshold, pb.mode
        ORDER BY m.league, s.threshold, pb.mode
        """
    ).fetchall()
    out = []
    for r in rows:
        league = r["league"]
        threshold = float(r["threshold"])
        if strategies is not None:
            strat = strategies.get(league)
            if strat is None or abs(strat.threshold - threshold) > 1e-9:
                continue
        settled = int(r["settled"] or 0)
        wins = int(r["wins"] or 0)
        out.append(
            {
                "league": league,
                "threshold": threshold,
                "mode": r["mode"] or "paper",
                "open_bets": int(r["open_bets"] or 0),
                "settled": settled,
                "wins": wins,
                "win_rate": (wins / settled) if settled else 0.0,
                "total_pnl": float(r["total_pnl"] or 0.0),
                "skipped": int(r["skipped"] or 0),
            }
        )
    return out


def format_scan_summary(
    stats: MonitorStats,
    summary: list[dict],
    rolls: list[dict],
) -> str:
    lines = [
        f"scan: watched {stats.open_markets_seen} moneylines | "
        f"new signals {stats.new_signals} | "
        f"placed {stats.bets_placed} | skipped {stats.bets_skipped} | "
        f"failed {stats.bets_failed} | settled {stats.settled}"
    ]
    if rolls:
        parts = [f"{r['league'].upper()} ${r['bankroll']:.0f}" for r in rolls]
        lines.append("bankrolls: " + " · ".join(parts))
    if summary:
        lines.append("open positions (current strategy only):")
        for r in summary:
            if r["open_bets"] == 0 and r["settled"] == 0 and r["skipped"] == 0:
                continue
            lines.append(
                f"  {r['league'].upper()} @ {r['threshold']:.0%} [{r['mode']}] "
                f"open={r['open_bets']} settled={r['settled']} "
                f"wins={r['wins']} skipped={r['skipped']} pnl=${r['total_pnl']:.2f}"
            )
    else:
        lines.append("open positions: none for current strategy")
    return "\n".join(lines)


def clear_live_bets(
    conn: sqlite3.Connection,
    *,
    only_paper: bool = True,
    only_open: bool = False,
) -> int:
    """Delete live-source bets (and their signals). Returns deleted bet count."""
    init_db(conn)
    clauses = ["s.source = 'live'"]
    params: list = []
    if only_paper:
        clauses.append("(pb.mode IS NULL OR pb.mode = 'paper')")
    if only_open:
        clauses.append("pb.status = 'open'")
    where = " AND ".join(clauses)
    ids = conn.execute(
        f"""
        SELECT pb.id AS bet_id, s.id AS signal_id
        FROM paper_bets pb
        JOIN signals s ON s.id = pb.signal_id
        WHERE {where}
        """,
        params,
    ).fetchall()
    if not ids:
        return 0
    bet_ids = [r["bet_id"] for r in ids]
    signal_ids = [r["signal_id"] for r in ids]
    conn.executemany("DELETE FROM paper_bets WHERE id = ?", [(i,) for i in bet_ids])
    conn.executemany("DELETE FROM signals WHERE id = ?", [(i,) for i in signal_ids])
    conn.commit()
    return len(bet_ids)


def bankroll_summary(conn: sqlite3.Connection, leagues: Iterable[str] | None = None) -> list[dict]:
    init_db(conn)
    leagues = list(leagues or STRATEGY_LEAGUES)
    out = []
    for league in leagues:
        row = conn.execute(
            "SELECT bankroll, updated_at FROM bankrolls WHERE league = ?",
            (league,),
        ).fetchone()
        out.append(
            {
                "league": league,
                "bankroll": float(row["bankroll"]) if row else DEFAULT_BANKROLL,
                "updated_at": row["updated_at"] if row else None,
            }
        )
    return out


def run_monitor_loop(
    conn: sqlite3.Connection,
    cfg: MonitorConfig,
    *,
    interval_sec: int = 60,
) -> None:
    trader = make_trader(live=cfg.live)
    mode = "LIVE" if cfg.live else "PAPER"
    strat_desc = ", ".join(
        f"{s.league}:{s.threshold:.0%}(q={s.q:.3f})" for s in cfg.strategies.values()
    )
    print(
        f"{mode} monitor · quarter-Kelly×{cfg.limits.kelly_mult} · "
        f"{strat_desc} · every {interval_sec}s (Ctrl+C to stop)"
    )
    bal = trader.collateral_balance()
    if bal is not None:
        print(f"CLOB collateral ≈ ${bal:.2f}")
    while True:
        result = scan_once(conn, cfg, trader=trader)
        summary = live_summary(conn, strategies=cfg.strategies)
        rolls = bankroll_summary(conn, cfg.strategies.keys())
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
        print(f"\n[{stamp}]")
        print(format_scan_summary(result.stats, summary, rolls))
        time.sleep(interval_sec)
