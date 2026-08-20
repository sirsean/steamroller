from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from unittest.mock import patch

from steamroller.config import STRATEGY
from steamroller.db import init_db, insert_bet, insert_signal, upsert_market
from steamroller.monitor import MonitorConfig, bets_history, live_bets_detail, open_bets_detail
from steamroller.tui import MonitorTUI, _pnl_cell, _status_cell


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def _add_market(conn: sqlite3.Connection, market_id: str, league: str = "mlb") -> None:
    upsert_market(
        conn,
        {
            "market_id": market_id,
            "condition_id": f"c-{market_id}",
            "event_id": f"e-{market_id}",
            "event_slug": f"slug-{market_id}",
            "event_title": f"title-{market_id}",
            "league": league,
            "question": f"Will {market_id} win?",
            "slug": f"q-{market_id}",
            "outcomes_json": '["Yes","No"]',
            "token_ids_json": '["t1","t2"]',
            "resolution_json": None,
            "volume": 0,
            "start_date": None,
            "end_date": None,
            "closed_time": None,
            "closed": 0,
            "resolved": 0,
        },
    )


def _add_bet(
    conn: sqlite3.Connection,
    *,
    market_id: str,
    league: str = "mlb",
    threshold: float = 0.94,
    status: str = "open",
    source: str = "live",
    trigger_ts: int = 1_700_000_000,
    stake: float = 25.0,
    pnl_usd: float | None = None,
    skip_reason: str | None = None,
    settled_at: str | None = None,
    outcome: str = "Yankees",
) -> int:
    _add_market(conn, market_id, league)
    signal_id = insert_signal(
        conn,
        market_id=market_id,
        threshold=threshold,
        outcome_index=0,
        outcome_label=outcome,
        trigger_ts=trigger_ts,
        entry_price=0.95,
        source=source,
    )
    assert signal_id is not None
    bet_id = insert_bet(
        conn,
        signal_id=signal_id,
        status=status,
        stake=stake,
        fraction=0.05,
        mode="paper",
        skip_reason=skip_reason,
        pnl_usd=pnl_usd,
    )
    if settled_at is not None:
        conn.execute(
            "UPDATE paper_bets SET settled_at = ? WHERE id = ?",
            (settled_at, bet_id),
        )
    conn.commit()
    return bet_id


def test_empty_history():
    conn = _conn()
    assert bets_history(conn) == []
    assert open_bets_detail(conn) == []


def test_history_includes_placed_and_settled():
    conn = _conn()
    _add_bet(conn, market_id="m-open", status="open", trigger_ts=100)
    _add_bet(
        conn,
        market_id="m-won",
        status="won",
        trigger_ts=200,
        pnl_usd=1.32,
        settled_at="2026-08-14T18:00:00+00:00",
    )
    _add_bet(
        conn,
        market_id="m-lost",
        status="lost",
        trigger_ts=150,
        pnl_usd=-25.0,
        settled_at="2026-08-14T17:00:00+00:00",
    )
    _add_bet(
        conn,
        market_id="m-skip",
        status="skipped",
        trigger_ts=250,
        stake=0.0,
        skip_reason="no_edge",
    )

    rows = bets_history(conn, strategies=STRATEGY)
    assert [r["status"] for r in rows] == ["skipped", "won", "lost", "open"]
    assert rows[1]["pnl_usd"] == 1.32
    assert rows[2]["pnl_usd"] == -25.0
    assert rows[0]["skip_reason"] == "no_edge"

    open_only = open_bets_detail(conn, strategies=STRATEGY)
    assert len(open_only) == 1
    assert open_only[0]["status"] == "open"


def test_potential_win_usd():
    from steamroller.monitor import potential_win_usd

    # $25 at 95¢ → 26.3158 shares → profit $1.32
    assert abs(potential_win_usd(stake=25.0, entry_price=0.95) - 25.0 * 0.05 / 0.95) < 1e-9
    assert abs(potential_win_usd(stake=18.8, entry_price=0.94, shares=20.0) - 1.2) < 1e-9
    assert potential_win_usd(stake=0.0, entry_price=0.94) == 0.0


def test_history_filters_strategy_and_source():
    conn = _conn()
    _add_bet(conn, market_id="m-mlb", league="mlb", threshold=0.94, trigger_ts=10)
    _add_bet(conn, market_id="m-old-t", league="mlb", threshold=0.91, trigger_ts=20)
    _add_bet(conn, market_id="m-nba", league="nba", threshold=0.94, trigger_ts=30)
    _add_bet(
        conn,
        market_id="m-bt",
        league="mlb",
        threshold=0.94,
        source="backtest",
        trigger_ts=40,
    )

    rows = bets_history(conn, strategies=STRATEGY)
    assert [r["question"] for r in rows] == ["Will m-mlb win?"]


def test_history_limit():
    conn = _conn()
    for i in range(5):
        _add_bet(conn, market_id=f"m{i}", trigger_ts=100 + i)
    rows = live_bets_detail(conn, limit=2)
    assert len(rows) == 2
    assert rows[0]["trigger_ts"] == 104


def test_status_and_pnl_cells():
    assert str(_status_cell("won")) == "WON"
    assert str(_status_cell("lost")) == "LOST"
    open_cell = _pnl_cell({"status": "open"})
    assert str(open_cell) == "—"
    skip_cell = _pnl_cell({"status": "skipped", "skip_reason": "no_edge"})
    assert str(skip_cell) == "no_edge"
    win_cell = _pnl_cell({"status": "won", "pnl_usd": 2.5})
    assert str(win_cell) == "+$2.50"
    loss_cell = _pnl_cell({"status": "lost", "pnl_usd": -10})
    assert str(loss_cell) == "-$10.00"


def test_market_cell_highlights_side():
    from steamroller.tui import _market_cell

    cell = _market_cell("Will the Yankees beat the Red Sox?", "Yankees", width=60)
    assert str(cell) == "Will the Yankees beat the Red Sox?"
    assert "cyan" in cell.markup

    missing = _market_cell("Spread market title", "Yankees", width=40)
    assert str(missing) == "Spread market title · Yankees"
    assert "cyan" in missing.markup

    truncated = _market_cell(
        "Will the Los Angeles Dodgers win the World Series tonight against everyone?",
        "Dodgers",
        width=28,
    )
    assert "Dodgers" in str(truncated)
    assert "cyan" in truncated.markup


def test_tui_column_layout(tmp_path: Path) -> None:
    from textual.widgets import DataTable

    app = MonitorTUI(tmp_path / "t.db", MonitorConfig())

    async def _run() -> None:
        with (
            patch.object(app.monitor, "start_background"),
            patch.object(app.monitor, "stop"),
        ):
            async with app.run_test():
                markets = app.query_one("#markets", DataTable)
                mcols = [str(c.label) for c in markets.columns.values()]
                assert mcols == ["Zone", "League", "Live", "T", "Px", "Gap", "Ask$", "T$", "Market"]
                bets = app.query_one("#bets", DataTable)
                assert [str(c.label) for c in bets.columns.values()] == [
                    "League",
                    "Entry",
                    "Stake",
                    "Win",
                    "Mode",
                    "Market",
                ]
                history = app.query_one("#history", DataTable)
                hcols = [str(c.label) for c in history.columns.values()]
                assert hcols == ["When", "Lg", "Status", "Entry", "Stake", "PnL", "Market"]

    asyncio.run(_run())


def test_tui_toggles_history_tab(tmp_path: Path) -> None:
    app = MonitorTUI(tmp_path / "t.db", MonitorConfig())

    async def _run() -> None:
        with (
            patch.object(app.monitor, "start_background"),
            patch.object(app.monitor, "stop"),
        ):
            async with app.run_test() as pilot:
                tabs = app.query_one("#main-tabs")
                assert tabs.active == "tab-markets"
                await pilot.press("h")
                assert tabs.active == "tab-history"
                await pilot.press("h")
                assert tabs.active == "tab-markets"

    asyncio.run(_run())
