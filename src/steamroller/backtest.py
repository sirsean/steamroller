from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from .db import get_prices, init_db, insert_signal
from .strategy import evaluate_market


@dataclass
class BacktestSummary:
    threshold: float
    triggers: int
    wins: int
    losses: int
    win_rate: float
    total_pnl: float
    avg_pnl: float
    capital: float
    roi: float
    mean_entry: float
    calibration_gap: float
    league: str = "all"


def _summarize_group(group: pd.DataFrame, threshold: float, league: str) -> BacktestSummary:
    wins = int(group["won"].sum())
    triggers = len(group)
    losses = triggers - wins
    total_pnl = float(group["pnl"].sum())
    capital = float(group["entry_price"].sum())
    mean_entry = float(group["entry_price"].mean()) if triggers else 0.0
    win_rate = wins / triggers if triggers else 0.0
    return BacktestSummary(
        threshold=float(threshold),
        triggers=triggers,
        wins=wins,
        losses=losses,
        win_rate=win_rate,
        total_pnl=total_pnl,
        avg_pnl=total_pnl / triggers if triggers else 0.0,
        capital=capital,
        roi=total_pnl / capital if capital else 0.0,
        mean_entry=mean_entry,
        calibration_gap=win_rate - mean_entry,
        league=league,
    )


def summarize_detail(detail: pd.DataFrame) -> tuple[list[BacktestSummary], list[BacktestSummary]]:
    """Return (overall_by_threshold, by_league_and_threshold)."""
    overall: list[BacktestSummary] = []
    by_league: list[BacktestSummary] = []
    if detail.empty:
        return overall, by_league

    for threshold, group in detail.groupby("threshold"):
        overall.append(_summarize_group(group, float(threshold), "all"))
    overall.sort(key=lambda s: s.threshold)

    for (league, threshold), group in detail.groupby(["league", "threshold"]):
        by_league.append(_summarize_group(group, float(threshold), str(league)))
    by_league.sort(key=lambda s: (s.league, s.threshold))
    return overall, by_league


def run_backtest(
    conn: sqlite3.Connection,
    thresholds: list[float],
    *,
    source: str = "backtest",
    persist_signals: bool = True,
) -> tuple[pd.DataFrame, list[BacktestSummary], list[BacktestSummary]]:
    init_db(conn)
    markets = conn.execute(
        """
        SELECT market_id, outcomes_json, token_ids_json, resolution_json,
               league, event_title, question, volume
        FROM markets
        WHERE resolved = 1
        """
    ).fetchall()

    rows: list[dict] = []
    for m in markets:
        outcomes = json.loads(m["outcomes_json"])
        token_ids = json.loads(m["token_ids_json"])
        resolution = json.loads(m["resolution_json"] or "[]")
        if not token_ids or not resolution or len(token_ids) != len(outcomes):
            continue
        series = [get_prices(conn, tid) for tid in token_ids]
        if not any(series):
            continue
        for result in evaluate_market(series, resolution, thresholds):
            label = outcomes[result.outcome_index] if result.outcome_index < len(outcomes) else None
            row = {
                "market_id": m["market_id"],
                "league": m["league"],
                "event_title": m["event_title"],
                "question": m["question"],
                "volume": m["volume"],
                "threshold": result.threshold,
                "outcome_index": result.outcome_index,
                "outcome_label": label,
                "trigger_ts": result.trigger_ts,
                "entry_price": result.entry_price,
                "won": result.won,
                "pnl": result.pnl,
            }
            rows.append(row)
            if persist_signals:
                insert_signal(
                    conn,
                    market_id=m["market_id"],
                    threshold=result.threshold,
                    outcome_index=result.outcome_index,
                    outcome_label=label,
                    trigger_ts=result.trigger_ts,
                    entry_price=result.entry_price,
                    source=source,
                )
    if persist_signals:
        conn.commit()

    detail = pd.DataFrame(rows)
    overall, by_league = summarize_detail(detail)
    return detail, overall, by_league


def write_reports(
    detail: pd.DataFrame,
    summaries: list[BacktestSummary],
    report_dir: Path,
    by_league: list[BacktestSummary] | None = None,
) -> tuple[Path, Path, Path | None]:
    report_dir.mkdir(parents=True, exist_ok=True)
    detail_path = report_dir / "backtest_detail.csv"
    summary_path = report_dir / "backtest_summary.csv"
    detail.to_csv(detail_path, index=False)
    pd.DataFrame([s.__dict__ for s in summaries]).to_csv(summary_path, index=False)
    league_path = None
    if by_league is not None:
        league_path = report_dir / "backtest_summary_by_league.csv"
        pd.DataFrame([s.__dict__ for s in by_league]).to_csv(league_path, index=False)
    return detail_path, summary_path, league_path


def summaries_markdown(summaries: list[BacktestSummary], *, include_league: bool = False) -> str:
    if include_league:
        lines = [
            "| league | threshold | triggers | wins | win_rate | total_pnl | roi | mean_entry | calibration_gap |",
            "|--------|-----------|----------|------|----------|-----------|-----|------------|-----------------|",
        ]
        for s in summaries:
            lines.append(
                f"| {s.league} | {s.threshold:.2f} | {s.triggers} | {s.wins} | {s.win_rate:.3f} | "
                f"{s.total_pnl:.3f} | {s.roi:.3f} | {s.mean_entry:.3f} | {s.calibration_gap:.3f} |"
            )
        return "\n".join(lines)

    lines = [
        "| threshold | triggers | wins | win_rate | total_pnl | roi | mean_entry | calibration_gap |",
        "|-----------|----------|------|----------|-----------|-----|------------|-----------------|",
    ]
    for s in summaries:
        lines.append(
            f"| {s.threshold:.2f} | {s.triggers} | {s.wins} | {s.win_rate:.3f} | "
            f"{s.total_pnl:.3f} | {s.roi:.3f} | {s.mean_entry:.3f} | {s.calibration_gap:.3f} |"
        )
    return "\n".join(lines)


def update_results_md(
    path: Path,
    summaries: list[BacktestSummary],
    *,
    dataset_note: str,
    by_league: list[BacktestSummary] | None = None,
) -> None:
    table = summaries_markdown(summaries)
    league_section = ""
    if by_league:
        league_section = (
            "\n### Summary by league × threshold\n\n"
            + summaries_markdown(by_league, include_league=True)
            + "\n"
        )

    live_section = """## Live paper monitor

| threshold | open_bets | settled | wins | win_rate | total_pnl |
|-----------|-----------|---------|------|----------|-----------|
| — | — | — | — | — | — |

Update as the monitor settles markets.
"""
    if path.exists():
        existing = path.read_text()
        marker = "## Live paper monitor"
        if marker in existing:
            live_section = existing.split(marker, 1)[1]
            live_section = marker + live_section
            live_section = live_section.strip() + "\n"

    content = f"""# Results

## Historical backtest

### Summary by threshold

{table}
{league_section}
### Notes

- {dataset_note}
- Report CSV also written under `data/reports/`

{live_section}"""
    path.write_text(content)


def update_live_results_md(path: Path, live_rows: list[dict]) -> None:
    if not live_rows:
        table = (
            "| league | threshold | open_bets | settled | wins | win_rate | total_pnl |\n"
            "|--------|-----------|-----------|---------|------|----------|-----------|\n"
            "| — | — | — | — | — | — | — |\n"
        )
    else:
        lines = [
            "| league | threshold | open_bets | settled | wins | win_rate | total_pnl | skipped |",
            "|--------|-----------|-----------|---------|------|----------|-----------|---------|",
        ]
        for r in live_rows:
            league = r.get("league", "—")
            lines.append(
                f"| {league} | {r['threshold']:.2f} | {r['open_bets']} | {r['settled']} | {r['wins']} | "
                f"{r['win_rate']:.3f} | {r['total_pnl']:.3f} | {r.get('skipped', 0)} |"
            )
        table = "\n".join(lines) + "\n"

    live_section = f"""## Live paper monitor

{table}
Update as the monitor settles markets.
"""
    if path.exists():
        existing = path.read_text()
        marker = "## Live paper monitor"
        if marker in existing:
            head = existing.split(marker, 1)[0].rstrip() + "\n\n"
            path.write_text(head + live_section)
            return
    path.write_text("# Results\n\n" + live_section)
