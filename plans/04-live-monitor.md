# Live monitor + auto-betting

## Strategy (locked)

| League | Threshold | q (Kelly) | Sizing |
|--------|-----------|-----------|--------|
| EPL | 96% | 0.9889 | quarter-Kelly (`kelly_mult=0.25`) |
| MLB | 94% | 0.9833 | quarter-Kelly |
| NFL | 95% | 0.9959 | quarter-Kelly |

Stake: `f = min(max_fraction, kelly_mult * (q - p) / (1 - p))`, `stake = min(f * available_bankroll, max_stake, ask depth at p)`. Depth is REST `/book` asks with `price <= p` (the trigger/best ask). No walk into worse prices. Skip `thin_book` when that depth is below `min_stake` / `min_shares`. Live FAK orders use `p` as the worst-price cap.

Independent tracked bankroll per league (default $1000). Open stakes reduce available bankroll until settlement.

## Modes

- **Paper (default):** detect triggers, size bets, record dry-run orders. No CLOB writes.
- **Live (`--live`):** same logic, places FAK market buys via `py_clob_client_v2`.

## Setup for live

```bash
pip install -e ".[trading]"
cp .env.example .env   # fill POLYMARKET_PRIVATE_KEY, POLYMARKET_FUNDER, etc.
set -a && source .env && set +a
```

## Commands

```bash
# Paper TUI (default)
steamroller monitor

# Single paper scan / plain text loop
steamroller monitor --once
steamroller monitor --plain

# LIVE orders (real money)
steamroller monitor --live --max-stake 50

steamroller live-summary
steamroller set-bankroll mlb 1000
steamroller clear-paper
```

### TUI controls

- `h` — toggle bet/settle history (left tab)
- `r` — rediscover markets (refresh WS subscriptions)
- `p` — pause/resume betting (prices still update)
- `q` — quit

Panels: markets (⚡ HIT / ▲ near), history of bets & settles, open bets, bankroll/PnL, activity log.

TUI timestamps use `STEAMROLLER_UI_TIMEZONE` (IANA name, display-only; default `UTC`). Example: `America/Chicago`.

### Realtime feed

Default monitor uses Polymarket **market WebSocket** for prices and `market_resolved`, with REST rediscovery on an interval and REST settlement fallback (WS resolve can be flaky). `--once` still does a single REST scan.

## Safety defaults

- Dry-run unless `--live`
- `max_fraction=0.25`, `max_stake=250`, `min_shares=5`
- Stake also capped to ask depth at the trigger price; skip `thin_book` if too thin
- One signal/bet per `(market, threshold)` 
- Skip when `p >= q` (no Kelly edge)
- **Moneyline only** (`sportsMarketType == moneyline`) — spreads/totals/props ignored
- **Active games only** — exclude finished leftovers (`ended`) and far-future kickoffs; include `live` games plus today's slate (start within ~12h) / in-play fallback (~8h after start)
