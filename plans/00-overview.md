# Overview

## Question

If a Polymarket **sports** market outcome reaches price ≥ **T**, and we buy that outcome at the first trigger, how often does it resolve in our favor, and what is PnL?

## Strategy (v1)

- Universe: sports events from Gamma `/sports` (league series) and Sports tag `id=1`.
- Signal: first time any outcome's CLOB price history has `p >= T`.
- Entry: buy **1 share** of that outcome at price `p`. One bet per market.
- Resolution: Gamma `outcomePrices` after close (`1` / `0`).
- PnL: win → `+(1 - p)`; lose → `-p`.
- Fees / spread ignored in v1 (optimistic fills).

## Thresholds

Default set: `0.85`, `0.90`, `0.92`, `0.95` (CLI-overridable).

## Success criteria

- Historical backtest produces win rate, total PnL, ROI, and calibration gap per threshold.
- Live paper monitor records the same signals on open markets and settles after resolution.
- Auto-betting is deferred until paper results look viable.

## Phases

1. Docs + scaffolding
2. Closed-market ingest + multi-threshold backtest
3. Live paper monitor
4. (Future) auto-betting
