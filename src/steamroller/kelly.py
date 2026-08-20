from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import matplotlib.pyplot as plt
import pandas as pd


# Selected strategy: best positive-ROI threshold per league from fine grid.
DEFAULT_LEAGUE_THRESHOLDS: dict[str, float] = {
    "epl": 0.96,
    "mlb": 0.94,
    "nfl": 0.95,
}


@dataclass(frozen=True)
class KellySimResult:
    league: str
    threshold: float
    q: float
    starting_bankroll: float
    ending_bankroll: float
    total_return: float
    n_bets: int
    n_placed: int
    n_skipped_no_edge: int
    wins: int
    losses: int
    max_drawdown: float
    equity: pd.DataFrame


def kelly_fraction(q: float, price: float) -> float:
    """Fraction of bankroll to stake buying a $1-payoff share at `price`.

    f* = (q - p) / (1 - p) when q > p, else 0.
    """
    if price <= 0 or price >= 1:
        return 0.0
    if q <= price:
        return 0.0
    return (q - price) / (1.0 - price)


def max_drawdown(equity: pd.Series) -> float:
    if equity.empty:
        return 0.0
    peak = equity.cummax()
    dd = (equity - peak) / peak
    return float((-dd).max()) if len(dd) else 0.0


def simulate_league_kelly(
    bets: pd.DataFrame,
    *,
    league: str,
    threshold: float,
    starting_bankroll: float = 1000.0,
    q: float | None = None,
    kelly_mult: float = 1.0,
    max_fraction: float = 1.0,
) -> KellySimResult:
    """Walk bets in time order with Kelly sizing; independent bankroll per league.

    `q` defaults to the empirical win rate in `bets` (in-sample).
    Stake is the USDC paid for shares; win returns stake/price, lose loses stake.
    """
    ordered = bets.sort_values(["trigger_ts", "market_id"]).reset_index(drop=True)
    if q is None:
        q = float(ordered["won"].mean()) if len(ordered) else 0.0

    bankroll = float(starting_bankroll)
    rows: list[dict] = []
    skipped = 0
    placed = 0
    wins = 0
    losses = 0

    # starting point
    if len(ordered):
        t0 = int(ordered.iloc[0]["trigger_ts"])
    else:
        t0 = 0
    rows.append(
        {
            "league": league,
            "threshold": threshold,
            "trigger_ts": t0,
            "bankroll": bankroll,
            "stake": 0.0,
            "fraction": 0.0,
            "entry_price": None,
            "won": None,
            "pnl": 0.0,
            "placed": False,
        }
    )

    for _, bet in ordered.iterrows():
        price = float(bet["entry_price"])
        frac = kelly_fraction(q, price) * kelly_mult
        frac = max(0.0, min(frac, max_fraction))
        stake = bankroll * frac
        if stake <= 0 or frac <= 0:
            skipped += 1
            rows.append(
                {
                    "league": league,
                    "threshold": threshold,
                    "trigger_ts": int(bet["trigger_ts"]),
                    "bankroll": bankroll,
                    "stake": 0.0,
                    "fraction": 0.0,
                    "entry_price": price,
                    "won": bool(bet["won"]),
                    "pnl": 0.0,
                    "placed": False,
                    "market_id": bet.get("market_id"),
                    "question": bet.get("question"),
                }
            )
            continue

        # Cap stake so we never try to buy more than bankroll
        stake = min(stake, bankroll)
        won = bool(bet["won"])
        if won:
            # pay stake for stake/price shares; redeem at 1 each
            pnl = stake * (1.0 - price) / price
            bankroll += pnl
            wins += 1
        else:
            pnl = -stake
            bankroll += pnl
            losses += 1
        placed += 1
        rows.append(
            {
                "league": league,
                "threshold": threshold,
                "trigger_ts": int(bet["trigger_ts"]),
                "bankroll": bankroll,
                "stake": stake,
                "fraction": frac,
                "entry_price": price,
                "won": won,
                "pnl": pnl,
                "placed": True,
                "market_id": bet.get("market_id"),
                "question": bet.get("question"),
            }
        )

    equity = pd.DataFrame(rows)
    ending = float(equity["bankroll"].iloc[-1]) if len(equity) else starting_bankroll
    return KellySimResult(
        league=league,
        threshold=threshold,
        q=float(q),
        starting_bankroll=starting_bankroll,
        ending_bankroll=ending,
        total_return=(ending / starting_bankroll) - 1.0,
        n_bets=len(ordered),
        n_placed=placed,
        n_skipped_no_edge=skipped,
        wins=wins,
        losses=losses,
        max_drawdown=max_drawdown(equity["bankroll"]),
        equity=equity,
    )


def run_portfolio_kelly(
    detail: pd.DataFrame,
    league_thresholds: dict[str, float] | None = None,
    *,
    starting_bankroll: float = 1000.0,
    kelly_mult: float = 1.0,
) -> list[KellySimResult]:
    league_thresholds = league_thresholds or DEFAULT_LEAGUE_THRESHOLDS
    results: list[KellySimResult] = []
    for league, threshold in league_thresholds.items():
        # float tolerances for CSV thresholds
        mask = (detail["league"] == league) & (
            (detail["threshold"] - threshold).abs() < 1e-9
        )
        bets = detail.loc[mask].copy()
        results.append(
            simulate_league_kelly(
                bets,
                league=league,
                threshold=threshold,
                starting_bankroll=starting_bankroll,
                kelly_mult=kelly_mult,
            )
        )
    return results


def write_kelly_reports(
    results: list[KellySimResult],
    report_dir: Path,
) -> tuple[Path, Path, Path]:
    report_dir.mkdir(parents=True, exist_ok=True)
    summary = pd.DataFrame(
        [
            {
                "league": r.league,
                "threshold": r.threshold,
                "q_win_rate": r.q,
                "starting_bankroll": r.starting_bankroll,
                "ending_bankroll": r.ending_bankroll,
                "total_return": r.total_return,
                "n_bets": r.n_bets,
                "n_placed": r.n_placed,
                "n_skipped_no_edge": r.n_skipped_no_edge,
                "wins": r.wins,
                "losses": r.losses,
                "max_drawdown": r.max_drawdown,
            }
            for r in results
        ]
    )
    equity = pd.concat([r.equity for r in results], ignore_index=True)
    summary_path = report_dir / "kelly_summary.csv"
    equity_path = report_dir / "kelly_equity.csv"
    chart_path = report_dir / "kelly_equity.png"
    summary.to_csv(summary_path, index=False)
    equity.to_csv(equity_path, index=False)

    fig, ax = plt.subplots(figsize=(10, 5))
    for r in results:
        eq = r.equity.copy()
        eq["t"] = pd.to_datetime(eq["trigger_ts"], unit="s", utc=True)
        ax.plot(
            eq["t"],
            eq["bankroll"],
            label=f"{r.league.upper()} @ {r.threshold:.0%} → {r.ending_bankroll:.0f} ({r.total_return:+.1%})",
        )
    ax.axhline(results[0].starting_bankroll if results else 1000, color="#888", ls="--", lw=1)
    ax.set_title("Kelly bankroll by league (independent $1000 starts)")
    ax.set_xlabel("Time")
    ax.set_ylabel("Bankroll")
    ax.legend()
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(chart_path, dpi=140)
    plt.close(fig)
    return summary_path, equity_path, chart_path


def summaries_markdown(results: list[KellySimResult]) -> str:
    lines = [
        "| league | threshold | q | bets placed | skipped | end bankroll | return | max DD |",
        "|--------|-----------|---|-------------|---------|--------------|--------|--------|",
    ]
    for r in results:
        lines.append(
            f"| {r.league} | {r.threshold:.2f} | {r.q:.3f} | {r.n_placed}/{r.n_bets} | "
            f"{r.n_skipped_no_edge} | {r.ending_bankroll:.2f} | {r.total_return:+.1%} | "
            f"{r.max_drawdown:.1%} |"
        )
    return "\n".join(lines)
