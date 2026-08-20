from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer

from .backtest import (
    run_backtest,
    summaries_markdown,
    update_live_results_md,
    update_results_md,
    write_reports,
)
from .config import (
    DEFAULT_BANKROLL,
    DEFAULT_KELLY_MULT,
    DEFAULT_MAX_FRACTION,
    DEFAULT_MAX_STAKE_USD,
    DEFAULT_MIN_SHARES,
    DEFAULT_MIN_STAKE_USD,
    STRATEGY,
)
from .db import connect, init_db, set_bankroll
from .ingest import ingest_closed
from .monitor import (
    MonitorConfig,
    SizingLimits,
    bankroll_summary,
    clear_live_bets,
    format_scan_summary,
    live_summary,
    scan_once,
)
from .realtime import run_realtime_loop
from .sports import DEFAULT_LEAGUES
from .trading import make_trader

app = typer.Typer(add_completion=False, no_args_is_help=True, help="Polymarket sports threshold research")


def _parse_floats(value: str) -> list[float]:
    return [float(x.strip()) for x in value.split(",") if x.strip()]


def _parse_leagues(value: Optional[str]) -> list[str] | None:
    if value is None or value.strip().lower() in {"", "all", "*"}:
        return None
    return [x.strip().lower() for x in value.split(",") if x.strip()]


def _parse_strategy_pairs(value: Optional[str]) -> dict:
    """Parse 'epl:0.96,mlb:0.94' into LeagueStrategy overrides using default q when possible."""
    from .config import LeagueStrategy

    if not value:
        return dict(STRATEGY)
    out = {}
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        league, thr = part.split(":")
        league = league.strip().lower()
        threshold = float(thr)
        base = STRATEGY.get(league)
        q = base.q if base else threshold
        out[league] = LeagueStrategy(league, threshold=threshold, q=q)
    return out


@app.command()
def ingest(
    db: Path = typer.Option(Path("data/steamroller.db"), help="SQLite path"),
    leagues: Optional[str] = typer.Option(
        ",".join(DEFAULT_LEAGUES),
        help="Comma-separated league sport codes, or 'all'",
    ),
    limit_per_league: int = typer.Option(50, help="Max closed events per league"),
    fidelity: int = typer.Option(5, help="Price history fidelity in minutes"),
    min_volume: float = typer.Option(0.0, help="Skip markets below this volume"),
) -> None:
    """Ingest closed sports markets and CLOB price history."""
    conn = connect(db)
    init_db(conn)
    stats = ingest_closed(
        conn,
        leagues=_parse_leagues(leagues),
        limit_per_league=limit_per_league,
        fidelity=fidelity,
        min_volume=min_volume,
    )
    conn.close()
    typer.echo(
        f"Ingested leagues={stats.leagues} events={stats.events} "
        f"skipped_old={stats.events_skipped_old} markets={stats.markets} "
        f"with_history={stats.markets_with_history} price_points={stats.price_points} "
        f"empty_history={stats.history_empty} skipped_unresolved={stats.skipped_unresolved}"
    )


@app.command()
def backtest(
    db: Path = typer.Option(Path("data/steamroller.db"), help="SQLite path"),
    thresholds: str = typer.Option("0.85,0.90,0.92,0.95"),
    report_dir: Path = typer.Option(Path("data/reports")),
    update_plans: bool = typer.Option(True, help="Rewrite plans/03-results.md summary table"),
) -> None:
    """Run multi-threshold backtest on ingested closed markets."""
    conn = connect(db)
    init_db(conn)
    thr = _parse_floats(thresholds)
    detail, summaries, by_league = run_backtest(conn, thr)
    n_markets = conn.execute("SELECT COUNT(*) AS n FROM markets WHERE resolved = 1").fetchone()["n"]
    conn.close()

    detail_path, summary_path, league_path = write_reports(
        detail, summaries, report_dir, by_league=by_league
    )
    if summaries:
        typer.echo("Overall:")
        typer.echo(summaries_markdown(summaries))
        if by_league:
            typer.echo("\nBy league:")
            typer.echo(summaries_markdown(by_league, include_league=True))
    else:
        typer.echo("No triggers found.")
    typer.echo(f"Wrote {detail_path} and {summary_path}" + (f" and {league_path}" if league_path else ""))

    if update_plans and summaries:
        update_results_md(
            Path("plans/03-results.md"),
            summaries,
            dataset_note=f"Dataset: {n_markets} resolved markets in `{db}` ({len(detail)} trigger rows)",
            by_league=by_league,
        )
        typer.echo("Updated plans/03-results.md")


@app.command()
def monitor(
    db: Path = typer.Option(Path("data/steamroller.db"), help="SQLite path"),
    strategies: Optional[str] = typer.Option(
        None,
        help="league:threshold pairs (default EPL 96 / MLB 94 / NFL 95)",
    ),
    kelly_mult: float = typer.Option(DEFAULT_KELLY_MULT, help="Kelly multiplier (0.25=quarter)"),
    bankroll: float = typer.Option(DEFAULT_BANKROLL, help="Starting bankroll per league if unset"),
    max_fraction: float = typer.Option(DEFAULT_MAX_FRACTION),
    max_stake: float = typer.Option(DEFAULT_MAX_STAKE_USD, help="Max USD stake per bet"),
    min_stake: float = typer.Option(DEFAULT_MIN_STAKE_USD),
    min_shares: float = typer.Option(DEFAULT_MIN_SHARES),
    interval: int = typer.Option(60, help="Seconds between market rediscovery"),
    limit_per_league: int = typer.Option(40),
    once: bool = typer.Option(False, help="Run a single scan then exit"),
    live: bool = typer.Option(False, help="Place real CLOB orders (requires env credentials)"),
    reset_bankrolls: bool = typer.Option(False, help="Reset tracked bankrolls to --bankroll"),
    plain: bool = typer.Option(False, help="Plain text loop instead of TUI"),
) -> None:
    """Live/paper monitor with quarter-Kelly auto-betting (TUI by default)."""
    conn = connect(db)
    init_db(conn)
    strat = _parse_strategy_pairs(strategies)
    if reset_bankrolls:
        for league in strat:
            set_bankroll(conn, league, bankroll)
        conn.commit()
        typer.echo(f"Reset bankrolls to {bankroll} for {list(strat)}")

    cfg = MonitorConfig(
        live=live,
        limits=SizingLimits(
            kelly_mult=kelly_mult,
            max_fraction=max_fraction,
            min_stake_usd=min_stake,
            max_stake_usd=max_stake,
            min_shares=min_shares,
            starting_bankroll=bankroll,
        ),
        strategies=strat,
        limit_per_league=limit_per_league,
    )

    if live:
        make_trader(live=True)
        typer.echo("WARNING: --live will place real orders on Polymarket.")

    if once:
        result = scan_once(conn, cfg)
        rows = live_summary(conn, strategies=strat)
        update_live_results_md(Path("plans/03-results.md"), rows)
        rolls = bankroll_summary(conn, strat.keys())
        typer.echo(format_scan_summary(result.stats, rows, rolls))
        conn.close()
        return

    if not plain:
        from .tui import run_tui

        conn.close()
        run_tui(db, cfg, interval_sec=interval)
        return

    try:
        run_realtime_loop(db, cfg, interval_sec=interval)
    except KeyboardInterrupt:
        rows = live_summary(conn, strategies=strat)
        update_live_results_md(Path("plans/03-results.md"), rows)
        typer.echo("\nStopped.")
    finally:
        conn.close()


@app.command("clear-paper")
def clear_paper_cmd(
    db: Path = typer.Option(Path("data/steamroller.db")),
    open_only: bool = typer.Option(False, help="Only delete open paper bets"),
) -> None:
    """Clear paper (non-live) bets left over from earlier monitor sessions."""
    conn = connect(db)
    n = clear_live_bets(conn, only_paper=True, only_open=open_only)
    conn.close()
    typer.echo(f"Deleted {n} paper bet(s).")


@app.command()
def kelly(
    detail_csv: Path = typer.Option(Path("data/reports/backtest_detail.csv")),
    report_dir: Path = typer.Option(Path("data/reports")),
    bankroll: float = typer.Option(1000.0, help="Starting bankroll per league"),
    kelly_mult: float = typer.Option(1.0, help="1.0 = full Kelly, 0.5 = half Kelly"),
    leagues: str = typer.Option(
        "epl:0.96,mlb:0.94,nfl:0.95",
        help="league:threshold pairs",
    ),
    update_plans: bool = typer.Option(True),
) -> None:
    """Simulate Kelly-sized bets over historical triggers (independent bankroll per league)."""
    import pandas as pd

    from .kelly import run_portfolio_kelly, summaries_markdown, write_kelly_reports

    pairs: dict[str, float] = {}
    for part in leagues.split(","):
        part = part.strip()
        if not part:
            continue
        league, thr = part.split(":")
        pairs[league.strip().lower()] = float(thr)

    detail = pd.read_csv(detail_csv)
    results = run_portfolio_kelly(
        detail,
        pairs,
        starting_bankroll=bankroll,
        kelly_mult=kelly_mult,
    )
    summary_path, equity_path, chart_path = write_kelly_reports(results, report_dir)
    typer.echo(summaries_markdown(results))
    typer.echo(f"Wrote {summary_path}, {equity_path}, {chart_path}")

    if update_plans:
        section = f"""## Kelly simulation

Independent bankroll of ${bankroll:.0f} per league. Full Kelly uses in-sample win rate `q` for that league/threshold:
`f* = (q - p) / (1 - p)` (stake = `f * bankroll`). Kelly multiplier = {kelly_mult}.

{summaries_markdown(results)}

Chart: `{chart_path}`
"""
        path = Path("plans/03-results.md")
        text = path.read_text() if path.exists() else "# Results\n"
        marker = "## Kelly simulation"
        if marker in text:
            before, after = text.split(marker, 1)
            live_idx = after.find("\n## Live")
            if live_idx >= 0:
                rest = after[live_idx + 1 :]
                text = before.rstrip() + "\n\n" + section + "\n" + rest
            else:
                text = before.rstrip() + "\n\n" + section
        else:
            live_marker = "## Live paper monitor"
            if live_marker in text:
                head, tail = text.split(live_marker, 1)
                text = head.rstrip() + "\n\n" + section + "\n" + live_marker + tail
            else:
                text = text.rstrip() + "\n\n" + section
        path.write_text(text)
        typer.echo("Updated plans/03-results.md")


@app.command("live-summary")
def live_summary_cmd(
    db: Path = typer.Option(Path("data/steamroller.db")),
    all_thresholds: bool = typer.Option(
        False, help="Include old thresholds from earlier research scans"
    ),
) -> None:
    """Print live bet + bankroll summary."""
    conn = connect(db)
    init_db(conn)
    strat = None if all_thresholds else dict(STRATEGY)
    rows = live_summary(conn, strategies=strat)
    rolls = bankroll_summary(conn)
    conn.close()
    if not rows:
        typer.echo("No live bets for current strategy." if strat else "No live bets yet.")
    for r in rows:
        typer.echo(
            f"{r['league'].upper()} @ {r['threshold']:.0%} [{r.get('mode','?')}] "
            f"open={r['open_bets']} settled={r['settled']} wins={r['wins']} "
            f"skipped={r.get('skipped', 0)} pnl=${r['total_pnl']:.2f}"
        )
    for r in rolls:
        typer.echo(f"bankroll {r['league'].upper()}: ${r['bankroll']:.2f}")


@app.command("set-bankroll")
def set_bankroll_cmd(
    league: str = typer.Argument(..., help="League sport code, e.g. mlb"),
    amount: float = typer.Argument(..., help="Bankroll USD"),
    db: Path = typer.Option(Path("data/steamroller.db")),
) -> None:
    """Set tracked strategy bankroll for a league."""
    conn = connect(db)
    init_db(conn)
    set_bankroll(conn, league.lower(), amount)
    conn.commit()
    conn.close()
    typer.echo(f"Set {league.lower()} bankroll to ${amount:.2f}")


if __name__ == "__main__":
    app()
