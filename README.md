# steamroller

Polymarket sports threshold research + live auto-betting.

**Strategy:** buy when a league outcome hits its threshold, sized with **quarter-Kelly** and capped to ask depth at that price.

| League | Threshold |
|--------|-----------|
| EPL | 96% |
| MLB | 94% |
| NFL | 95% |

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
# for real orders:
pip install -e ".[trading]"
cp .env.example .env  # then edit credentials
```

## Commands

```bash
# Historical ingest + backtest
steamroller ingest --leagues mlb,nba,epl,nfl,mls,nhl --limit-per-league 60
steamroller backtest --thresholds 0.91,0.92,0.93,0.94,0.95,0.96
steamroller kelly --kelly-mult 0.25

# Paper auto-bet monitor (TUI dashboard)
steamroller monitor --reset-bankrolls --bankroll 1000
# Plain text loop instead of TUI
steamroller monitor --plain
steamroller monitor --once

# LIVE trading (requires .env credentials)
steamroller monitor --live --max-stake 50

steamroller live-summary
```

See [`plans/`](plans/) for research notes, results, and live ops.
