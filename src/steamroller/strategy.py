from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class Trigger:
    outcome_index: int
    trigger_ts: int
    entry_price: float


@dataclass(frozen=True)
class BetResult:
    threshold: float
    outcome_index: int
    trigger_ts: int
    entry_price: float
    won: bool
    pnl: float


def first_threshold_cross(
    series_by_outcome: Sequence[Sequence[tuple[int, float]]],
    threshold: float,
) -> Trigger | None:
    """Return the earliest cross of `threshold` across any outcome series."""
    best: Trigger | None = None
    for idx, series in enumerate(series_by_outcome):
        for ts, price in series:
            if price >= threshold:
                cand = Trigger(outcome_index=idx, trigger_ts=ts, entry_price=price)
                if best is None or (cand.trigger_ts, cand.outcome_index) < (
                    best.trigger_ts,
                    best.outcome_index,
                ):
                    best = cand
                break
    return best


def settle_pnl(entry_price: float, won: bool) -> float:
    if won:
        return 1.0 - entry_price
    return -entry_price


def outcome_won(resolution: Sequence[float], outcome_index: int) -> bool:
    if outcome_index < 0 or outcome_index >= len(resolution):
        return False
    return float(resolution[outcome_index]) > 0.5


def evaluate_market(
    series_by_outcome: Sequence[Sequence[tuple[int, float]]],
    resolution: Sequence[float],
    thresholds: Sequence[float],
) -> list[BetResult]:
    results: list[BetResult] = []
    for threshold in thresholds:
        trigger = first_threshold_cross(series_by_outcome, threshold)
        if trigger is None:
            continue
        won = outcome_won(resolution, trigger.outcome_index)
        results.append(
            BetResult(
                threshold=threshold,
                outcome_index=trigger.outcome_index,
                trigger_ts=trigger.trigger_ts,
                entry_price=trigger.entry_price,
                won=won,
                pnl=settle_pnl(trigger.entry_price, won),
            )
        )
    return results
