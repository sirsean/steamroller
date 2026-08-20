from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Iterable

DEFAULT_DB_PATH = Path("data/steamroller.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS leagues (
  sport TEXT PRIMARY KEY,
  name TEXT,
  series_id TEXT,
  primary_tag_id TEXT
);

CREATE TABLE IF NOT EXISTS markets (
  market_id TEXT PRIMARY KEY,
  condition_id TEXT,
  event_id TEXT,
  event_slug TEXT,
  event_title TEXT,
  league TEXT,
  question TEXT,
  slug TEXT,
  outcomes_json TEXT NOT NULL,
  token_ids_json TEXT NOT NULL,
  resolution_json TEXT,
  volume REAL,
  start_date TEXT,
  end_date TEXT,
  closed_time TEXT,
  closed INTEGER NOT NULL DEFAULT 0,
  resolved INTEGER NOT NULL DEFAULT 0,
  ingested_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS prices (
  token_id TEXT NOT NULL,
  ts INTEGER NOT NULL,
  price REAL NOT NULL,
  PRIMARY KEY (token_id, ts)
);

CREATE INDEX IF NOT EXISTS idx_prices_token_ts ON prices(token_id, ts);

CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  market_id TEXT NOT NULL,
  threshold REAL NOT NULL,
  outcome_index INTEGER NOT NULL,
  outcome_label TEXT,
  trigger_ts INTEGER NOT NULL,
  entry_price REAL NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('backtest', 'live')),
  UNIQUE (market_id, threshold, source)
);

CREATE TABLE IF NOT EXISTS paper_bets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  signal_id INTEGER NOT NULL UNIQUE REFERENCES signals(id),
  status TEXT NOT NULL CHECK (status IN ('open', 'won', 'lost', 'skipped', 'failed')),
  pnl REAL,
  settled_at TEXT,
  stake REAL,
  fraction REAL,
  shares REAL,
  token_id TEXT,
  order_id TEXT,
  mode TEXT DEFAULT 'paper',
  pnl_usd REAL,
  bankroll_before REAL,
  bankroll_after REAL,
  skip_reason TEXT
);

CREATE TABLE IF NOT EXISTS bankrolls (
  league TEXT PRIMARY KEY,
  bankroll REAL NOT NULL,
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

MIGRATIONS = [
    "ALTER TABLE paper_bets ADD COLUMN stake REAL",
    "ALTER TABLE paper_bets ADD COLUMN fraction REAL",
    "ALTER TABLE paper_bets ADD COLUMN shares REAL",
    "ALTER TABLE paper_bets ADD COLUMN token_id TEXT",
    "ALTER TABLE paper_bets ADD COLUMN order_id TEXT",
    "ALTER TABLE paper_bets ADD COLUMN mode TEXT DEFAULT 'paper'",
    "ALTER TABLE paper_bets ADD COLUMN pnl_usd REAL",
    "ALTER TABLE paper_bets ADD COLUMN bankroll_before REAL",
    "ALTER TABLE paper_bets ADD COLUMN bankroll_after REAL",
    "ALTER TABLE paper_bets ADD COLUMN skip_reason TEXT",
]


def connect(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    for stmt in MIGRATIONS:
        try:
            conn.execute(stmt)
        except sqlite3.OperationalError:
            pass  # column already exists
    _relax_paper_bets_status(conn)
    conn.commit()


def _relax_paper_bets_status(conn: sqlite3.Connection) -> None:
    """Old schemas CHECK status IN (open,won,lost); rebuild if needed."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='paper_bets'"
    ).fetchone()
    if not row or not row[0]:
        return
    sql = row[0]
    if "skipped" in sql:
        return
    cols = [r[1] for r in conn.execute("PRAGMA table_info(paper_bets)").fetchall()]
    col_list = ", ".join(cols)
    conn.executescript(
        f"""
        CREATE TABLE paper_bets_new (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          signal_id INTEGER NOT NULL UNIQUE REFERENCES signals(id),
          status TEXT NOT NULL,
          pnl REAL,
          settled_at TEXT,
          stake REAL,
          fraction REAL,
          shares REAL,
          token_id TEXT,
          order_id TEXT,
          mode TEXT DEFAULT 'paper',
          pnl_usd REAL,
          bankroll_before REAL,
          bankroll_after REAL,
          skip_reason TEXT
        );
        INSERT INTO paper_bets_new ({col_list})
        SELECT {col_list} FROM paper_bets;
        DROP TABLE paper_bets;
        ALTER TABLE paper_bets_new RENAME TO paper_bets;
        """
    )


def get_bankroll(conn: sqlite3.Connection, league: str, default: float) -> float:
    row = conn.execute(
        "SELECT bankroll FROM bankrolls WHERE league = ?",
        (league,),
    ).fetchone()
    if row is None:
        set_bankroll(conn, league, default)
        return default
    return float(row["bankroll"])


def available_bankroll(
    conn: sqlite3.Connection,
    league: str,
    default: float,
) -> tuple[float, float]:
    """Return (tracked_bankroll, available_for_new_bets)."""
    tracked = get_bankroll(conn, league, default)
    row = conn.execute(
        """
        SELECT COALESCE(SUM(pb.stake), 0) AS open_stake
        FROM paper_bets pb
        JOIN signals s ON s.id = pb.signal_id
        JOIN markets m ON m.market_id = s.market_id
        WHERE pb.status = 'open' AND m.league = ?
        """,
        (league,),
    ).fetchone()
    open_stake = float(row["open_stake"] or 0.0)
    return tracked, max(0.0, tracked - open_stake)


def set_bankroll(conn: sqlite3.Connection, league: str, bankroll: float) -> None:
    conn.execute(
        """
        INSERT INTO bankrolls(league, bankroll, updated_at)
        VALUES (?, ?, datetime('now'))
        ON CONFLICT(league) DO UPDATE SET
          bankroll=excluded.bankroll,
          updated_at=excluded.updated_at
        """,
        (league, bankroll),
    )


def insert_bet(
    conn: sqlite3.Connection,
    *,
    signal_id: int,
    status: str,
    stake: float | None = None,
    fraction: float | None = None,
    shares: float | None = None,
    token_id: str | None = None,
    order_id: str | None = None,
    mode: str = "paper",
    bankroll_before: float | None = None,
    bankroll_after: float | None = None,
    skip_reason: str | None = None,
    pnl: float | None = None,
    pnl_usd: float | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO paper_bets(
          signal_id, status, stake, fraction, shares, token_id, order_id,
          mode, bankroll_before, bankroll_after, skip_reason, pnl, pnl_usd
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            signal_id,
            status,
            stake,
            fraction,
            shares,
            token_id,
            order_id,
            mode,
            bankroll_before,
            bankroll_after,
            skip_reason,
            pnl,
            pnl_usd,
        ),
    )
    return int(cur.lastrowid)


def upsert_league(conn: sqlite3.Connection, sport: str, name: str, series_id: str, primary_tag_id: str) -> None:
    conn.execute(
        """
        INSERT INTO leagues(sport, name, series_id, primary_tag_id)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(sport) DO UPDATE SET
          name=excluded.name,
          series_id=excluded.series_id,
          primary_tag_id=excluded.primary_tag_id
        """,
        (sport, name, series_id, primary_tag_id),
    )


def upsert_market(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO markets(
          market_id, condition_id, event_id, event_slug, event_title, league,
          question, slug, outcomes_json, token_ids_json, resolution_json,
          volume, start_date, end_date, closed_time, closed, resolved
        ) VALUES (
          :market_id, :condition_id, :event_id, :event_slug, :event_title, :league,
          :question, :slug, :outcomes_json, :token_ids_json, :resolution_json,
          :volume, :start_date, :end_date, :closed_time, :closed, :resolved
        )
        ON CONFLICT(market_id) DO UPDATE SET
          condition_id=excluded.condition_id,
          event_id=excluded.event_id,
          event_slug=excluded.event_slug,
          event_title=excluded.event_title,
          league=excluded.league,
          question=excluded.question,
          slug=excluded.slug,
          outcomes_json=excluded.outcomes_json,
          token_ids_json=excluded.token_ids_json,
          resolution_json=excluded.resolution_json,
          volume=excluded.volume,
          start_date=excluded.start_date,
          end_date=excluded.end_date,
          closed_time=excluded.closed_time,
          closed=excluded.closed,
          resolved=excluded.resolved
        """,
        row,
    )


def insert_prices(conn: sqlite3.Connection, token_id: str, points: Iterable[dict[str, Any]]) -> int:
    rows = [(token_id, int(p["t"]), float(p["p"])) for p in points]
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT INTO prices(token_id, ts, price) VALUES (?, ?, ?)
        ON CONFLICT(token_id, ts) DO UPDATE SET price=excluded.price
        """,
        rows,
    )
    return len(rows)


def insert_signal(
    conn: sqlite3.Connection,
    *,
    market_id: str,
    threshold: float,
    outcome_index: int,
    outcome_label: str | None,
    trigger_ts: int,
    entry_price: float,
    source: str,
) -> int | None:
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO signals(
          market_id, threshold, outcome_index, outcome_label,
          trigger_ts, entry_price, source
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (market_id, threshold, outcome_index, outcome_label, trigger_ts, entry_price, source),
    )
    if cur.rowcount == 0:
        return None
    return int(cur.lastrowid)


def get_prices(conn: sqlite3.Connection, token_id: str) -> list[tuple[int, float]]:
    rows = conn.execute(
        "SELECT ts, price FROM prices WHERE token_id = ? ORDER BY ts ASC",
        (token_id,),
    ).fetchall()
    return [(int(r["ts"]), float(r["price"])) for r in rows]
