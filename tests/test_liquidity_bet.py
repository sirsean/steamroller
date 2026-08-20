from __future__ import annotations

import sqlite3

from steamroller.config import STRATEGY
from steamroller.db import init_db, upsert_market
from steamroller.http import HttpError
from steamroller.monitor import (
    MarketSnapshot,
    MonitorConfig,
    SizingLimits,
    attempt_trigger_bet,
)
from steamroller.trading import DryRunTrader, OrderResult


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def _add_market(conn: sqlite3.Connection) -> None:
    upsert_market(
        conn,
        {
            "market_id": "m1",
            "condition_id": "c1",
            "event_id": "e1",
            "event_slug": "slug",
            "event_title": "Yankees vs Red Sox",
            "league": "mlb",
            "question": "Will Yankees win?",
            "slug": "q1",
            "outcomes_json": '["Yankees","Red Sox"]',
            "token_ids_json": '["tok_a","tok_b"]',
            "resolution_json": None,
            "volume": 0,
            "start_date": None,
            "end_date": None,
            "closed_time": None,
            "closed": 0,
            "resolved": 0,
        },
    )


def _snap() -> MarketSnapshot:
    return MarketSnapshot(
        league="mlb",
        market_id="m1",
        question="Will Yankees win?",
        event_title="Yankees vs Red Sox",
        outcomes=["Yankees", "Red Sox"],
        prices=[0.94, 0.06],
        token_ids=["tok_a", "tok_b"],
        threshold=0.94,
        best_idx=0,
        best_price=0.94,
        best_label="Yankees",
        gap=0.0,
        zone="triggered",
    )


def _cfg() -> MonitorConfig:
    return MonitorConfig(
        live=False,
        limits=SizingLimits(kelly_mult=0.25, max_fraction=0.25, max_stake_usd=250),
        strategies=dict(STRATEGY),
    )


def test_attempt_sizes_down_to_ask_depth_at_trigger_price():
    conn = _conn()
    _add_market(conn)
    trader = DryRunTrader()
    asks = [(0.94, 20.0), (0.99, 5000.0)]  # $18.80 at 94¢; ignore 99¢
    stats, events = attempt_trigger_bet(
        conn,
        _cfg(),
        _snap(),
        trader,
        now_ts=1_700_000_000,
        book_fetcher=lambda token_id: asks,
    )
    assert stats.bets_placed == 1
    assert stats.bets_skipped == 0
    assert len(trader.orders) == 1
    assert abs(trader.orders[0].amount_usd - 18.8) < 1e-9
    assert trader.orders[0].price == 0.94
    assert any("depth=$18.80" in e.message for e in events)


def test_attempt_skips_thin_book():
    conn = _conn()
    _add_market(conn)
    trader = DryRunTrader()
    stats, events = attempt_trigger_bet(
        conn,
        _cfg(),
        _snap(),
        trader,
        now_ts=1_700_000_000,
        book_fetcher=lambda token_id: [(0.94, 2.0)],  # $1.88, below 5 shares
    )
    assert stats.bets_skipped == 1
    assert stats.bets_placed == 0
    assert trader.orders == []
    row = conn.execute("SELECT status, skip_reason, stake FROM paper_bets").fetchone()
    assert row["status"] == "skipped"
    assert row["skip_reason"] == "thin_book"
    assert any("thin_book" in e.message for e in events)


def test_book_fetch_error_retries_without_consuming_signal():
    conn = _conn()
    _add_market(conn)
    trader = DryRunTrader()
    snap = _snap()
    cfg = _cfg()

    def boom(_token_id: str):
        raise RuntimeError("clob down")

    stats, events = attempt_trigger_bet(
        conn, cfg, snap, trader, now_ts=1, book_fetcher=boom
    )
    assert stats.new_signals == 0
    assert stats.bets_placed == 0
    assert conn.execute("SELECT COUNT(*) AS n FROM signals").fetchone()["n"] == 0
    assert any("will retry" in e.message for e in events)

    stats2, _ = attempt_trigger_bet(
        conn,
        cfg,
        snap,
        trader,
        now_ts=2,
        book_fetcher=lambda token_id: [(0.94, 100.0)],
    )
    assert stats2.bets_placed == 1
    assert len(trader.orders) == 1


def test_missing_book_is_thin_not_retry():
    conn = _conn()
    _add_market(conn)
    trader = DryRunTrader()

    def missing(_token_id: str):
        raise HttpError(404, "https://clob.polymarket.com/book", "no book")

    stats, _ = attempt_trigger_bet(
        conn, _cfg(), _snap(), trader, now_ts=1, book_fetcher=missing
    )
    assert stats.bets_skipped == 1
    row = conn.execute("SELECT skip_reason FROM paper_bets").fetchone()
    assert row["skip_reason"] == "thin_book"


class _FakeLiveTrader:
    def __init__(self) -> None:
        self.calls: list[tuple[str, float, float]] = []

    def buy_market(self, token_id: str, amount_usd: float, *, price_hint: float) -> OrderResult:
        self.calls.append((token_id, amount_usd, price_hint))
        return OrderResult(
            ok=True,
            dry_run=False,
            order_id="ord-1",
            token_id=token_id,
            amount_usd=amount_usd,
            price=price_hint,
            shares=amount_usd / price_hint,
        )

    def collateral_balance(self) -> float | None:
        return None


def test_order_uses_trigger_price_as_hint():
    conn = _conn()
    _add_market(conn)
    trader = _FakeLiveTrader()
    attempt_trigger_bet(
        conn,
        _cfg(),
        _snap(),
        trader,
        now_ts=1,
        book_fetcher=lambda token_id: [(0.94, 50.0)],
    )
    assert trader.calls[0][0] == "tok_a"
    assert trader.calls[0][2] == 0.94
