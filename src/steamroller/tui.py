from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.reactive import reactive
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    RichLog,
    Static,
    TabbedContent,
    TabPane,
)

from .db import connect, init_db
from .monitor import (
    LogEvent,
    MarketSnapshot,
    MonitorConfig,
    bets_history,
    open_bets_detail,
    potential_win_usd,
    strategy_pnl_summary,
)
from .realtime import RealtimeCallbacks, RealtimeMonitor
from .timeutil import format_ui
from .trading import make_trader


class StatusBar(Static):
    def set_status(self, text: str) -> None:
        self.update(text)


class BankrollPanel(Static):
    def show(self, rows: list[dict]) -> None:
        if not rows:
            self.update("No bankroll data")
            return
        lines = ["[b]Bankrolls[/b]  total · available · open"]
        for r in rows:
            pnl = r["pnl"]
            sign = "+" if pnl >= 0 else ""
            color = "green" if pnl > 0 else ("red" if pnl < 0 else "white")
            lines.append(
                f"{r['league'].upper()} @ {r['threshold']:.0%}  "
                f"total [b]${r['bankroll']:.0f}[/b]  "
                f"avail ${r.get('available', r['bankroll']):.0f}  "
                f"open ${r['open_stake']:.0f} ({r['open_n']})  "
                f"[{color}]pnl {sign}${pnl:.2f}[/]  "
                f"W{r['wins']}/L{r['losses']}"
            )
        self.update("\n".join(lines))


class MonitorTUI(App[None]):
    """Live/paper monitor dashboard with WebSocket prices."""

    TITLE = "steamroller"
    CSS = """
    Screen {
        layout: vertical;
    }
    #top {
        height: 1fr;
        min-height: 12;
    }
    #main-tabs {
        width: 3fr;
        height: 1fr;
        border: solid #444;
    }
    #main-tabs ContentSwitcher {
        height: 1fr;
    }
    #right {
        width: 2fr;
    }
    #bankrolls {
        height: auto;
        max-height: 8;
        border: solid #444;
        padding: 0 1;
    }
    #bets {
        height: 1fr;
        border: solid #444;
    }
    #log {
        height: 12;
        border: solid #444;
    }
    #status {
        height: 1;
        background: #1a1a1a;
        color: #ccc;
        padding: 0 1;
    }
    DataTable {
        height: 1fr;
    }
    .triggered {
        color: #7CFC00;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("r", "scan_now", "Rediscover"),
        Binding("p", "toggle_pause", "Pause"),
        Binding("h", "toggle_history", "History"),
    ]

    paused: reactive[bool] = reactive(False)

    def __init__(
        self,
        db_path: Path | str,
        cfg: MonitorConfig,
        *,
        interval_sec: int = 60,
    ) -> None:
        super().__init__()
        self.db_path = Path(db_path)
        self.cfg = cfg
        self.interval_sec = interval_sec
        self.trader = make_trader(live=cfg.live)
        self.conn = connect(self.db_path)
        init_db(self.conn)
        mode = "LIVE" if cfg.live else "PAPER"
        self.sub_title = f"{mode} · ¼ Kelly · WS · discover {interval_sec}s"
        self.monitor = RealtimeMonitor(
            self.db_path,
            cfg,
            discover_interval_sec=float(interval_sec),
            callbacks=RealtimeCallbacks(
                on_log=self._on_engine_log,
                on_markets=self._on_engine_markets,
                on_status=self._on_engine_status,
                on_refresh=self._on_engine_refresh,
            ),
            trader=self.trader,
        )

    def on_unmount(self) -> None:
        self.monitor.stop()
        try:
            self.conn.close()
        except Exception:
            pass

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="top"):
            with TabbedContent(id="main-tabs", initial="tab-markets"):
                with TabPane("Markets", id="tab-markets"):
                    yield DataTable(id="markets", zebra_stripes=True)
                with TabPane("History", id="tab-history"):
                    yield DataTable(id="history", zebra_stripes=True)
            with Vertical(id="right"):
                yield BankrollPanel(id="bankrolls")
                yield DataTable(id="bets", zebra_stripes=True)
        yield RichLog(id="log", highlight=True, markup=True, max_lines=500)
        yield StatusBar(id="status")
        yield Footer()

    def on_mount(self) -> None:
        markets = self.query_one("#markets", DataTable)
        markets.add_columns("Zone", "League", "Live", "T", "Px", "Gap", "Ask$", "T$", "Market")
        markets.cursor_type = "row"

        bets = self.query_one("#bets", DataTable)
        bets.add_columns("League", "Entry", "Stake", "Win", "Mode", "Market")
        bets.cursor_type = "row"

        history = self.query_one("#history", DataTable)
        history.add_columns("When", "Lg", "Status", "Entry", "Stake", "PnL", "Market")
        history.cursor_type = "row"

        self._log(
            "Realtime monitor · WS prices · [b]h[/b] history · "
            "[b]r[/b] rediscover · [b]p[/b] pause · [b]q[/b] quit."
        )
        self._refresh_side_panels()
        self.monitor.start_background()
        self.query_one("#status", StatusBar).set_status("Starting WebSocket…")

    def _on_engine_log(self, event: LogEvent) -> None:
        self.call_from_thread(self._log, event.message, kind=event.kind)

    def _on_engine_markets(self, markets: list[MarketSnapshot]) -> None:
        self.call_from_thread(self._render_markets, markets)

    def _on_engine_status(self, message: str) -> None:
        # Capture message; avoid per-call lambdas that close over changing locals poorly.
        self.call_from_thread(self._set_status, message)

    def _set_status(self, message: str) -> None:
        self.query_one("#status", StatusBar).set_status(message)

    def _on_engine_refresh(self) -> None:
        self.call_from_thread(self._refresh_side_panels)

    def _log(self, message: str, *, kind: str = "info") -> None:
        log = self.query_one("#log", RichLog)
        stamp = format_ui(datetime.now(timezone.utc), fmt="%H:%M:%S")
        colors = {
            "scan": "cyan",
            "signal": "yellow",
            "bet": "green",
            "skip": "orange1",
            "fail": "red",
            "settle": "magenta",
            "info": "white",
        }
        color = colors.get(kind, "white")
        log.write(f"[{color}]{stamp}[/] {message}")

    def action_toggle_pause(self) -> None:
        self.paused = not self.paused
        self.monitor.set_paused(self.paused)
        state = "paused" if self.paused else "running"
        self.query_one("#status", StatusBar).set_status(f"Monitor {state}")
        self._log(f"Monitor {state}")

    def action_scan_now(self) -> None:
        self._log("Rediscovering markets…")
        self.monitor.request_discover()

    def action_toggle_history(self) -> None:
        tabs = self.query_one("#main-tabs", TabbedContent)
        if tabs.active == "tab-history":
            tabs.active = "tab-markets"
        else:
            tabs.active = "tab-history"
            self._refresh_history()

    def _render_markets(self, markets: list[MarketSnapshot]) -> None:
        table = self.query_one("#markets", DataTable)
        table.clear()
        hot = [m for m in markets if m.zone in ("triggered", "near")]
        rest = [m for m in markets if m.zone == "watch"][:40]
        shown = hot + rest
        for m in shown:
            zone = {
                "triggered": "⚡ HIT",
                "near": "▲ near",
                "watch": "·",
            }.get(m.zone, m.zone)
            gap = m.gap
            gap_s = f"{gap:+.0%}" if abs(gap) < 1 else f"{gap:+.2f}"
            if m.live:
                live_s = f"{m.period or 'LIVE'} {m.score}".strip()
            elif m.game_start:
                live_s = format_ui(m.game_start)
            else:
                live_s = "—"
            table.add_row(
                zone,
                m.league.upper(),
                live_s[:14],
                f"{m.threshold:.0%}",
                f"{m.best_price:.0%}",
                gap_s,
                format_ask_usd(m.ask_usd),
                format_ask_usd(m.ask_usd_at_target),
                _market_cell(m.question or m.event_title, m.best_label, width=52),
                key=m.market_id,
            )

    def _refresh_side_panels(self) -> None:
        pnl = strategy_pnl_summary(
            self.conn,
            self.cfg.strategies,
            self.cfg.limits.starting_bankroll,
        )
        self.query_one("#bankrolls", BankrollPanel).show(pnl)

        bets_table = self.query_one("#bets", DataTable)
        bets_table.clear()
        open_bets = open_bets_detail(self.conn, strategies=self.cfg.strategies)
        if not open_bets:
            bets_table.add_row("—", "—", "—", "—", "—", "no open bets")
        else:
            for b in open_bets:
                win = potential_win_usd(
                    stake=float(b["stake"] or 0.0),
                    entry_price=float(b["entry_price"] or 0.0),
                    shares=b.get("shares"),
                )
                bets_table.add_row(
                    b["league"].upper(),
                    f"{b['entry_price']:.0%}",
                    f"${b['stake']:.0f}",
                    Text(f"+${win:.2f}", style="green"),
                    b["mode"],
                    _market_cell(b["question"] or "", b.get("outcome"), width=40),
                    key=str(b["id"]),
                )
        # History tab is expensive; only rebuild when visible.
        tabs = self.query_one("#main-tabs", TabbedContent)
        if tabs.active == "tab-history":
            self._refresh_history()

    def _refresh_history(self) -> None:
        table = self.query_one("#history", DataTable)
        table.clear()
        rows = bets_history(self.conn, strategies=self.cfg.strategies)
        if not rows:
            table.add_row("—", "—", "—", "—", "—", "—", "no bets yet")
            return
        for b in rows:
            table.add_row(
                _fmt_when(b["opened_at"], b["settled_at"]),
                b["league"].upper(),
                _status_cell(b["status"]),
                f"{b['entry_price']:.0%}",
                f"${b['stake']:.0f}",
                _pnl_cell(b),
                _market_cell(b["question"] or "", b.get("outcome"), width=44),
                key=str(b["id"]),
            )


def format_ask_usd(usd: float | None) -> str:
    """Compact inside-ask liquidity for the markets table."""
    if usd is None:
        return "—"
    if usd >= 10_000:
        return f"${usd / 1000:.0f}k"
    if usd >= 1000:
        return f"${usd / 1000:.1f}k"
    if usd < 10:
        return f"${usd:.1f}"
    return f"${usd:.0f}"


def _fmt_when(opened_at: str | None, settled_at: str | None) -> str:
    """Prefer settle time when present; show in STEAMROLLER_UI_TIMEZONE."""
    return format_ui(settled_at or opened_at)


def _market_cell(
    market: str,
    side: str | None,
    *,
    width: int = 48,
    style: str = "bold cyan",
) -> Text:
    """Market label with the best/bet side highlighted in-place when possible."""
    market = (market or "").strip() or "—"
    side = (side or "").strip()
    if not side:
        return Text(market if len(market) <= width else market[: width - 1] + "…")

    idx = market.lower().find(side.lower())
    if idx < 0:
        avail = max(0, width - len(side) - 3)
        if avail <= 0:
            return Text(side[:width], style=style)
        head = market if len(market) <= avail else market[: avail - 1] + "…"
        out = Text(head)
        out.append(" · ")
        out.append(side, style=style)
        return out

    match_end = idx + len(side)
    if len(market) <= width:
        start, end = 0, len(market)
        prefix_el = suffix_el = False
    elif match_end <= width - 1:
        start, end = 0, width - 1
        prefix_el, suffix_el = False, True
    else:
        # Slide window so the highlighted side stays visible.
        body = width - 1  # reserve one char for leading …
        end = min(len(market), match_end + max(0, (body - len(side)) // 4))
        start = max(0, end - body)
        end = min(len(market), start + body)
        if idx < start:
            start = idx
            end = min(len(market), start + body)
        prefix_el = start > 0
        suffix_el = end < len(market)
        if prefix_el and suffix_el and end - start > width - 2:
            end = start + width - 2
            suffix_el = end < len(market)

    chunk = market[start:end]
    local_idx = idx - start
    local_end = local_idx + len(side)
    out = Text()
    if prefix_el:
        out.append("…")
    out.append(chunk[:local_idx])
    out.append(chunk[local_idx:local_end], style=style)
    out.append(chunk[local_end:])
    if suffix_el:
        out.append("…")
    return out


def _status_cell(status: str) -> Text:
    labels = {
        "won": ("WON", "green"),
        "lost": ("LOST", "red"),
        "open": ("OPEN", "yellow"),
        "skipped": ("SKIP", "orange1"),
        "failed": ("FAIL", "red"),
    }
    label, color = labels.get(status, (status.upper(), "white"))
    return Text(label, style=color)


def _pnl_cell(bet: dict) -> Text:
    status = bet.get("status")
    if status in ("skipped", "failed"):
        return Text(str(bet.get("skip_reason") or "—"), style="dim")
    if status == "open":
        return Text("—", style="dim")
    pnl = bet.get("pnl_usd")
    if pnl is None:
        return Text("—", style="dim")
    if pnl >= 0:
        return Text(f"+${pnl:.2f}", style="green")
    return Text(f"-${abs(pnl):.2f}", style="red")


def run_tui(
    db_path: Path | str,
    cfg: MonitorConfig,
    *,
    interval_sec: int = 60,
) -> None:
    app = MonitorTUI(db_path, cfg, interval_sec=interval_sec)
    app.run()


def run_tui_from_path(
    db_path: Path,
    cfg: MonitorConfig,
    *,
    interval_sec: int = 60,
) -> None:
    run_tui(db_path, cfg, interval_sec=interval_sec)
