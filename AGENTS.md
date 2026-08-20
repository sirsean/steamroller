# steamroller

Polymarket sports **threshold** research and auto-betting. Python 3.12+, package under `src/steamroller`, CLI entry `steamroller = steamroller.cli:app`.

Install: `python3 -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"`. Live CLOB client: `pip install -e ".[trading]"`. Tests: `pytest`. Do not commit `.env`, `data/*.db`, or `data/reports/`.

## Do not

- Place real orders unless the user explicitly asked. Default is paper (`DryRunTrader`). `--live` spends money via FAK market buys.
- Walk the book into worse prices. Stake is capped to ask depth at **p** (`price <= p` only). Skip `thin_book` rather than lifting.
- Treat `plans/00-overview.md` as current ops. Auto-betting exists; locked params live in `config.py` and `plans/04-live-monitor.md`.
- Store timestamps in local TZ. SQLite/API stay UTC. TUI display uses `STEAMROLLER_UI_TIMEZONE` (IANA; default `UTC`).

## Strategy (locked)

Canonical source: `src/steamroller/config.py` (`STRATEGY`, Kelly/sizing defaults, moneyline + active-game filters).

| League | Threshold | Kelly `q` |
|--------|-----------|-----------|
| epl | 0.96 | 0.9889 |
| mlb | 0.94 | 0.9833 |
| nfl | 0.95 | 0.9959 |

- First outcome with CLOB price `>= T` is the trigger. One signal/bet per `(market_id, threshold, source)`.
- Stake: `f = min(max_fraction, kelly_mult * (q-p)/(1-p))`, then `min(f * available_bankroll, max_stake, ask depth at p)`. Default `kelly_mult=0.25`, `max_fraction=0.25`, `max_stake=250`, `min_shares=5`, `min_stake=1`.
- Independent tracked bankroll per league (default $1000). Open stakes reduce available bankroll until settle. Skip `no_edge` when `p >= q`.
- Monitor universe: **moneyline only**, **active games only** (exclude `ended`/`closed`, far-future kickoffs; include `live` plus start within ~12h / ~8h after start). Discovery may scan up to 400 Gamma events per league because lists are future-first.

CLI override: `steamroller monitor --strategies epl:0.96,mlb:0.94,nfl:0.95`.

## Layout

| Path | Role |
|------|------|
| `cli.py` | Typer commands |
| `config.py` | Locked strategy + sizing + filter flags |
| `strategy.py` | First-cross + 1-share PnL (`+(1-p)` / `-p`) |
| `kelly.py` | `kelly_fraction`, historical portfolio sim + charts |
| `ingest.py` | Closed Gamma events + CLOB price history → SQLite |
| `backtest.py` | Multi-threshold eval; writes CSVs; can rewrite `plans/03-results.md` |
| `monitor.py` | Discover, size, paper/live bet, settle, summaries |
| `realtime.py` | WS prices/resolve + REST rediscovery/settle fallback |
| `tui.py` | Textual dashboard (default monitor UI) |
| `ws_market.py` | Market WS client; book frames may be summarized without full JSON parse |
| `clob.py` | REST book / `executable_ask_usd` / price history |
| `gamma.py` | Gamma `/sports`, `/events`, `/markets`; `normalize_market` |
| `http.py` | httpx + 429/5xx retries; UA required (bare requests → 403) |
| `db.py` | SQLite schema, WAL, idempotent `ALTER` migrations |
| `trading.py` | `DryRunTrader` vs `LiveClobTrader.from_env()` |
| `active_games.py` | Pregame/in-play window; ignore bogus far-ahead `live=true` |
| `sports.py` | League catalog; ingest defaults include more leagues than live STRATEGY |
| `timeutil.py` | Parse Gamma timestamps; UI TZ helpers |
| `plans/` | Research notes; `03-results.md` is machine-updated by backtest/kelly/live-summary |

## CLI

Default DB: `data/steamroller.db`.

```bash
steamroller ingest --leagues mlb,nba,epl,nfl,mls,nhl --limit-per-league 60
steamroller backtest --thresholds 0.91,0.92,0.93,0.94,0.95,0.96
steamroller kelly --kelly-mult 0.25
steamroller monitor --reset-bankrolls --bankroll 1000   # paper TUI
steamroller monitor --plain | --once
steamroller monitor --live --max-stake 50               # real orders
steamroller live-summary
steamroller set-bankroll mlb 1000
steamroller clear-paper                                 # paper rows only
```

TUI: `h` history tab, `r` rediscover, `p` pause betting (prices still update), `q` quit.

`--once` is a single REST scan (no WS). Default long-run monitor is TUI + market WebSocket.

`backtest` / `kelly` rewrite sections of `plans/03-results.md` unless `--no-update-plans`.

## Data

SQLite (`db.connect` + `init_db`): `leagues`, `markets`, `prices`, `signals` (`source` in `backtest`|`live`), `paper_bets` (paper **and** live; `mode` column), `bankrolls`.

Bet status: `open` | `won` | `lost` | `skipped` | `failed`. Skip reasons include `thin_book`, `no_edge`. Failed book fetch must **not** consume the unique signal so a later scan can retry.

Ingest: Gamma closed series is often **oldest-first**; skip events before `min_end_date` (default 2025-01-01). Price history: absolute `startTs`/`endTs`/`fidelity` — `interval=max` is often empty on resolved markets. Default fidelity 5 minutes.

APIs: Gamma `https://gamma-api.polymarket.com`, CLOB `https://clob.polymarket.com`. Live env: `POLYMARKET_PRIVATE_KEY`, `POLYMARKET_FUNDER`, `POLYMARKET_SIGNATURE_TYPE` (see `.env.example`). Load `.env` into the shell yourself; the app reads `os.environ`.

## Code conventions

- `from __future__ import annotations`; dataclasses; `sqlite3.Row`.
- Inject `BookFetcher` / `Trader` in tests; do not hit the network in unit tests.
- Live orders: FAK buy with `price_hint` = trigger/best ask as worst-price cap (`trading.py`).
- Keep strategy math in `strategy.py` / `kelly.py` / `monitor.size_bet`; keep HTTP in `http.py`/`gamma.py`/`clob.py`.
- Prefer extending existing CLI flags over new scripts.

## Tests

`tests/` — pytest, no extra config. Coverage includes strategy, sizing/book caps, active-game filter, WS price/liq updates, trigger+thin_book, TUI history/timezone. After logic changes, run `pytest`.
