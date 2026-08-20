# Backtest method

## Entry rule

Scan each outcome token's price series in time order. At the first point where `p >= T` for any outcome, record a signal for that outcome at that `p` and stop for that market.

## Settlement

From Gamma market metadata after close:

- `outcomes` and `outcomePrices` are parallel arrays (often JSON strings).
- Bought outcome wins if its resolved price is `1` (or `> 0.5`).

## Metrics (per threshold)

| Metric | Definition |
|--------|------------|
| triggers | Markets that crossed T |
| wins / losses | Settled outcomes |
| win_rate | wins / triggers |
| total_pnl | Sum of per-bet PnL |
| avg_pnl | total_pnl / triggers |
| capital | Sum of entry prices (amount risked) |
| roi | total_pnl / capital |
| mean_entry | Average entry `p` |
| calibration_gap | win_rate − mean_entry |

## Known biases

- History mid/last ≠ executable ask (optimistic).
- No fees or slippage.
- 5-minute fidelity can miss intra-bar spikes or enter slightly late.
- Late-game spikes to 90%+ are a different regime than pre-game favorites; slice by time-to-resolution and league when volume allows.
