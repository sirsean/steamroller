from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .clob import executable_ask_usd, select_watch_ask_levels
from .db import connect, init_db
from .gamma import GammaClient
from .http import PolymarketClient
from .monitor import (
    LogEvent,
    MarketSnapshot,
    MonitorConfig,
    MonitorStats,
    attempt_trigger_bet,
    discover_markets,
    refresh_snapshot_prices,
    settle_open_bets,
    sort_snapshots,
)
from .trading import Trader, make_trader
from .ws_market import MarketWebsocket

# Cap parallel blocking I/O (SQLite + HTTP) so discover/settle/bets don't stampede.
MAX_PARALLEL_IO = 2
# UI / callback push cadence — faster than this thrashes Textual and WSL input.
MARKETS_PUSH_INTERVAL_SEC = 1.0
REFRESH_INTERVAL_SEC = 1.0


@dataclass
class RealtimeCallbacks:
    on_log: Callable[[LogEvent], None] | None = None
    on_markets: Callable[[list[MarketSnapshot]], None] | None = None
    on_status: Callable[[str], None] | None = None
    on_refresh: Callable[[], None] | None = None


def _px_key(price: float) -> float:
    return round(float(price), 4)


@dataclass
class WatchBook:
    by_market_id: dict[str, MarketSnapshot] = field(default_factory=dict)
    token_to_market: dict[str, str] = field(default_factory=dict)
    condition_to_market: dict[str, str] = field(default_factory=dict)
    # token_id -> {price: size in shares} from WS book + price_change
    ask_ladders: dict[str, dict[float, float]] = field(default_factory=dict)

    def replace(self, markets: list[MarketSnapshot]) -> list[str]:
        old_ladders = self.ask_ladders
        self.by_market_id = {m.market_id: m for m in markets}
        self.token_to_market = {}
        self.condition_to_market = {}
        self.ask_ladders = {}
        tokens: list[str] = []
        for m in markets:
            if m.condition_id:
                self.condition_to_market[m.condition_id.lower()] = m.market_id
            for tok in m.token_ids:
                tid = str(tok)
                self.token_to_market[tid] = m.market_id
                tokens.append(tid)
                if tid in old_ladders:
                    self.ask_ladders[tid] = old_ladders[tid]
            _sync_ask_usd(self, m)
        return tokens

    def snapshots(self) -> list[MarketSnapshot]:
        return sort_snapshots(list(self.by_market_id.values()))


def _trim_ask_ladder(book: WatchBook, asset: str) -> None:
    ladder = book.ask_ladders.get(asset)
    if not ladder:
        return
    keep = {p: s for p, s in select_watch_ask_levels(ladder.items())}
    if len(keep) == len(ladder):
        return
    book.ask_ladders[asset] = keep


def _set_ask_levels(
    book: WatchBook,
    asset: str,
    levels: list[tuple[float, float]],
    *,
    replace: bool,
) -> None:
    if replace:
        book.ask_ladders[asset] = {}
    ladder = book.ask_ladders.setdefault(asset, {})
    for price, size in levels:
        key = _px_key(price)
        if size <= 0:
            ladder.pop(key, None)
        else:
            ladder[key] = float(size)
    _trim_ask_ladder(book, asset)


def _ask_usd_at_level(ladder: dict[float, float], price: float) -> float:
    """USD of asks at this price only (not a walk of cheaper levels)."""
    key = _px_key(price)
    size = ladder.get(key)
    if size is None:
        for px, sz in ladder.items():
            if abs(px - price) < 1e-9:
                size = sz
                break
    if not size:
        return 0.0
    return price * size


def _sync_ask_usd(book: WatchBook, snap: MarketSnapshot) -> bool:
    """Set current Ask$ (inside) and T$ (asks at the threshold only).

    Returns True when either displayed value changed. `None` means we have not
    seen any ask-side WS data for this token yet.
    """
    if not snap.token_ids:
        return False
    asset = str(snap.token_ids[snap.best_idx])
    ladder = book.ask_ladders.get(asset)
    if not ladder:
        return False
    usd = executable_ask_usd(ladder.items(), snap.best_price)
    target = _ask_usd_at_level(ladder, snap.threshold)
    if (
        snap.ask_usd == usd
        and snap.ask_usd_at_target == target
        and snap.ask_token_id == asset
    ):
        return False
    snap.ask_usd = usd
    snap.ask_usd_at_target = target
    snap.ask_token_id = asset
    return True


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _event_type(msg: dict[str, Any]) -> str:
    return str(msg.get("event_type") or msg.get("type") or "").lower()


def copy_snapshot(snap: MarketSnapshot) -> MarketSnapshot:
    """Shallow-copy a snapshot (lists cloned) without deepcopy overhead."""
    return replace(
        snap,
        outcomes=list(snap.outcomes),
        prices=list(snap.prices),
        token_ids=list(snap.token_ids),
    )


def apply_ws_price_update(book: WatchBook, msg: dict[str, Any]) -> tuple[MarketSnapshot | None, bool]:
    """Apply a market WS message.

    Returns `(snapshot, price_changed)`. Ask$ comes from a compact per-token
    ask ladder: `book` snapshots seed it, `price_change` patches it, and
    `best_bid_ask` only updates the price (then we re-read size at that price).
    """
    et = _event_type(msg)
    updates: list[tuple[str, float]] = []  # token_id, price
    ladder_assets: set[str] = set()

    if et == "best_bid_ask":
        asset = str(msg.get("asset_id") or "")
        ask = _as_float(msg.get("best_ask"))
        bid = _as_float(msg.get("best_bid"))
        price = ask if ask is not None else bid
        if asset and price is not None:
            updates.append((asset, price))
    elif et == "price_change":
        for ch in msg.get("price_changes") or []:
            if not isinstance(ch, dict):
                continue
            asset = str(ch.get("asset_id") or ch.get("tokenId") or "")
            ask = _as_float(ch.get("best_ask") or ch.get("bestAsk"))
            level_px = _as_float(ch.get("price"))
            price = ask if ask is not None else level_px
            if asset and price is not None:
                updates.append((asset, price))
            side = str(ch.get("side") or "").upper()
            size = _as_float(ch.get("size"))
            if asset and level_px is not None and size is not None:
                # SELL = ask book. Also treat a change *at* best_ask as ask size
                # (a buy that lifts the ask reports remaining size at that price).
                at_best_ask = ask is not None and abs(level_px - ask) < 1e-9
                if side == "SELL" or at_best_ask:
                    _set_ask_levels(book, asset, [(level_px, size)], replace=False)
                    ladder_assets.add(asset)
    elif et == "last_trade_price":
        asset = str(msg.get("asset_id") or msg.get("tokenId") or "")
        price = _as_float(msg.get("price"))
        if asset and price is not None:
            updates.append((asset, price))
    elif et == "book_liq":
        asset = str(msg.get("asset_id") or "")
        ask = _as_float(msg.get("best_ask"))
        raw_asks = msg.get("asks")
        levels: list[tuple[float, float]] = []
        if isinstance(raw_asks, list):
            for row in raw_asks:
                if isinstance(row, (list, tuple)) and len(row) >= 2:
                    p, s = _as_float(row[0]), _as_float(row[1])
                    if p is not None and s is not None:
                        levels.append((p, s))
        if not levels and ask is not None:
            usd = _as_float(msg.get("ask_usd"))
            if usd is not None and ask > 0:
                levels.append((ask, usd / ask))
        if asset and levels:
            _set_ask_levels(book, asset, levels, replace=True)
            ladder_assets.add(asset)
        if asset and ask is not None:
            updates.append((asset, ask))
    elif et == "book":
        return None, False
    else:
        return None, False

    changed: MarketSnapshot | None = None
    price_changed = False
    seen_assets = {asset for asset, _ in updates} | ladder_assets

    for asset in seen_assets:
        market_id = book.token_to_market.get(asset)
        if not market_id:
            continue
        snap = book.by_market_id.get(market_id)
        if snap is None:
            continue
        try:
            idx = snap.token_ids.index(asset)
        except ValueError:
            continue
        if idx >= len(snap.prices):
            continue

        new_price = next((p for a, p in updates if a == asset), None)
        if new_price is not None and abs(snap.prices[idx] - new_price) >= 1e-9:
            snap.prices[idx] = new_price
            refresh_snapshot_prices(snap)
            price_changed = True
            changed = snap

        if new_price is not None:
            ladder = book.ask_ladders.get(asset)
            if ladder:
                for px in list(ladder):
                    if px < new_price - 1e-9:
                        del ladder[px]

        if _sync_ask_usd(book, snap):
            changed = snap
        elif price_changed and not book.ask_ladders.get(asset) and (
            snap.ask_usd is not None or snap.ask_usd_at_target is not None
        ):
            snap.ask_usd = None
            snap.ask_usd_at_target = None
            snap.ask_token_id = ""
            changed = snap

    return changed, price_changed


class RealtimeMonitor:
    """Discovery poll + market WebSocket prices/resolve + REST settle fallback."""

    def __init__(
        self,
        db_path: Path | str,
        cfg: MonitorConfig,
        *,
        discover_interval_sec: float = 60.0,
        settle_interval_sec: float = 90.0,
        callbacks: RealtimeCallbacks | None = None,
        trader: Trader | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.cfg = cfg
        self.discover_interval_sec = discover_interval_sec
        self.settle_interval_sec = settle_interval_sec
        self.callbacks = callbacks or RealtimeCallbacks()
        self.trader = trader or make_trader(live=cfg.live)
        self.stats = MonitorStats()
        self.book = WatchBook()
        self.paused = False
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._discover_event: asyncio.Event | None = None
        self._ws: MarketWebsocket | None = None
        self._markets_dirty = False
        self._last_markets_push = 0.0
        self._last_refresh_emit = 0.0
        self._refresh_dirty = False
        self._io_sem: asyncio.Semaphore | None = None
        self._pending_bets: set[str] = set()
        self._settle_queued = False
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def start_background(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._thread_main, name="steamroller-realtime", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        loop = self._loop
        if loop is not None and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._async_stop(), loop)
            with contextlib.suppress(Exception):
                fut.result(timeout=min(timeout, 3.0))
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def request_discover(self) -> None:
        loop = self._loop
        ev = self._discover_event
        if loop is not None and ev is not None and loop.is_running():
            loop.call_soon_threadsafe(ev.set)

    def set_paused(self, paused: bool) -> None:
        self.paused = paused

    def snapshot_markets(self) -> list[MarketSnapshot]:
        with self._lock:
            return [copy_snapshot(m) for m in self.book.snapshots()]

    def run_forever(self) -> None:
        """Blocking asyncio loop (plain CLI)."""
        asyncio.run(self._run())

    def _thread_main(self) -> None:
        asyncio.run(self._run())

    async def _async_stop(self) -> None:
        if self._ws is not None:
            await self._ws.stop()
        if self._discover_event is not None:
            self._discover_event.set()
        for task in list(self._bg_tasks):
            task.cancel()

    async def _run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._io_sem = asyncio.Semaphore(MAX_PARALLEL_IO)
        self._discover_event = asyncio.Event()
        self._discover_event.set()
        self._ws = MarketWebsocket(
            on_message=self._on_ws_message,
            on_status=self._status,
        )
        ws_task = asyncio.create_task(self._ws.run([]))
        discover_task = asyncio.create_task(self._discover_loop())
        settle_task = asyncio.create_task(self._settle_loop())
        push_task = asyncio.create_task(self._markets_push_loop())
        try:
            while not self._stop.is_set():
                await asyncio.sleep(0.25)
        finally:
            await self._async_stop()
            for task in (discover_task, settle_task, push_task, ws_task):
                task.cancel()
            for task in list(self._bg_tasks) + [
                discover_task,
                settle_task,
                push_task,
                ws_task,
            ]:
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    def _track(self, task: asyncio.Task[Any]) -> asyncio.Task[Any]:
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def _run_io(self, fn: Callable[..., Any], /, *args: Any) -> Any:
        """Run blocking work on a thread, capped by MAX_PARALLEL_IO."""
        assert self._io_sem is not None
        async with self._io_sem:
            if self._stop.is_set():
                return None
            return await asyncio.to_thread(fn, *args)

    async def _discover_loop(self) -> None:
        assert self._discover_event is not None
        while not self._stop.is_set():
            await self._do_discover()
            if self._stop.is_set():
                return
            try:
                await asyncio.wait_for(
                    self._discover_event.wait(),
                    timeout=self.discover_interval_sec,
                )
                self._discover_event.clear()
            except asyncio.TimeoutError:
                pass

    async def _do_discover(self) -> None:
        self._status("Discovering markets…")
        try:
            markets = await self._run_io(self._discover_sync)
        except Exception as exc:
            self._log(LogEvent(kind="fail", message=f"Discover error: {exc}"))
            self._status(f"Discover error: {exc}")
            return
        if markets is None or self._stop.is_set():
            return

        with self._lock:
            tokens = self.book.replace(markets)
            self.stats.scans += 1
            self.stats.open_markets_seen = len(markets)

        if self._ws is not None:
            await self._ws.set_assets(tokens)

        n_trig = sum(1 for m in markets if m.zone == "triggered")
        n_near = sum(1 for m in markets if m.zone == "near")
        self._log(
            LogEvent(
                kind="scan",
                message=(
                    f"DISCOVER · {len(markets)} moneylines · "
                    f"{n_trig} at threshold · {n_near} near · "
                    f"WS tokens={len(tokens)}"
                ),
            )
        )
        self._push_markets(force=True)
        self._emit_refresh(force=True)

        if not self.paused:
            for snap in markets:
                if snap.zone == "triggered":
                    self._schedule_bet(snap.market_id)

    def _discover_sync(self) -> list[MarketSnapshot]:
        conn = connect(self.db_path)
        try:
            init_db(conn)
            return discover_markets(conn, self.cfg)
        finally:
            conn.close()

    async def _settle_loop(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(self.settle_interval_sec)
            if self._stop.is_set():
                return
            self._schedule_settle()

    def _schedule_settle(self) -> None:
        """Coalesce settle requests so WS resolve storms don't stack HTTP work."""
        if self._stop.is_set():
            return
        if self._settle_queued:
            return
        self._settle_queued = True
        self._track(asyncio.create_task(self._settle_task()))

    async def _settle_task(self) -> None:
        try:
            await self._run_io(self._settle_sync)
        except Exception as exc:
            self._log(LogEvent(kind="fail", message=f"Settle error: {exc}"))
        finally:
            self._settle_queued = False

    def _settle_sync(self) -> None:
        conn = connect(self.db_path)
        try:
            init_db(conn)
            with PolymarketClient() as http:
                gamma = GammaClient(http)
                n, events = settle_open_bets(
                    conn, gamma, self.cfg.limits.starting_bankroll, quiet=True
                )
                conn.commit()
            if n:
                with self._lock:
                    self.stats.settled += n
                for ev in events:
                    self._log(ev)
                self._emit_refresh(force=True)
        except Exception as exc:
            self._log(LogEvent(kind="fail", message=f"Settle error: {exc}"))
        finally:
            conn.close()

    def _schedule_bet(self, market_id: str) -> None:
        """Queue at most one in-flight bet attempt per market; never block the WS loop."""
        if self._stop.is_set() or self.paused:
            return
        with self._lock:
            if market_id in self._pending_bets:
                return
            self._pending_bets.add(market_id)
        self._track(asyncio.create_task(self._bet_task(market_id)))

    async def _bet_task(self, market_id: str) -> None:
        try:
            await self._run_io(self._try_bet_sync, market_id)
        except Exception as exc:
            self._log(LogEvent(kind="fail", message=f"Bet error: {exc}"))
        finally:
            with self._lock:
                self._pending_bets.discard(market_id)

    async def _on_ws_message(self, msg: dict[str, Any]) -> None:
        et = _event_type(msg)
        if et == "market_resolved":
            self._schedule_settle()
            return
        if et == "book":
            return

        with self._lock:
            changed, price_changed = apply_ws_price_update(self.book, msg)
            if changed is None:
                return
            market_id = changed.market_id
            zone = changed.zone
            self._markets_dirty = True

        if price_changed and zone == "triggered" and not self.paused:
            self._schedule_bet(market_id)

    def _try_bet_sync(self, market_id: str) -> None:
        with self._lock:
            snap = self.book.by_market_id.get(market_id)
            if snap is None or snap.zone != "triggered":
                return
            # Copy so trader work doesn't race with WS price mutations
            snap_copy = copy_snapshot(snap)

        conn = connect(self.db_path)
        try:
            init_db(conn)
            bet_stats, events = attempt_trigger_bet(
                conn, self.cfg, snap_copy, self.trader
            )
            with self._lock:
                self.stats.new_signals += bet_stats.new_signals
                self.stats.bets_placed += bet_stats.bets_placed
                self.stats.bets_skipped += bet_stats.bets_skipped
                self.stats.bets_failed += bet_stats.bets_failed
            for ev in events:
                self._log(ev)
            if events:
                self._emit_refresh(force=True)
        except Exception as exc:
            self._log(LogEvent(kind="fail", message=f"Bet error: {exc}"))
        finally:
            conn.close()

    async def _markets_push_loop(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(MARKETS_PUSH_INTERVAL_SEC)
            if self._markets_dirty:
                self._push_markets(force=False)
            if self._refresh_dirty:
                self._emit_refresh(force=False)

    def _push_markets(self, *, force: bool) -> None:
        now = time.monotonic()
        if not force and now - self._last_markets_push < MARKETS_PUSH_INTERVAL_SEC:
            self._markets_dirty = True
            return
        self._markets_dirty = False
        self._last_markets_push = now
        if not self.callbacks.on_markets:
            return
        markets = self.snapshot_markets()
        try:
            self.callbacks.on_markets(markets)
        except Exception:
            pass
        n_trig = sum(1 for m in markets if m.zone == "triggered")
        n_near = sum(1 for m in markets if m.zone == "near")
        stamp = datetime.now(timezone.utc).strftime("%H:%M:%SZ")
        pause = " · PAUSED" if self.paused else ""
        self._status(
            f"Live {stamp} · {len(markets)} markets · "
            f"{n_trig} at threshold · {n_near} near · "
            f"placed {self.stats.bets_placed}{pause}"
        )

    def _log(self, event: LogEvent) -> None:
        if self.callbacks.on_log:
            try:
                self.callbacks.on_log(event)
            except Exception:
                pass

    def _status(self, message: str) -> None:
        if self.callbacks.on_status:
            try:
                self.callbacks.on_status(message)
            except Exception:
                pass

    def _emit_refresh(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_refresh_emit < REFRESH_INTERVAL_SEC:
            self._refresh_dirty = True
            return
        self._refresh_dirty = False
        self._last_refresh_emit = now
        if self.callbacks.on_refresh:
            try:
                self.callbacks.on_refresh()
            except Exception:
                pass


def run_realtime_loop(
    db_path: Path | str,
    cfg: MonitorConfig,
    *,
    interval_sec: int = 60,
) -> None:
    trader = make_trader(live=cfg.live)
    mode = "LIVE" if cfg.live else "PAPER"
    strat_desc = ", ".join(
        f"{s.league}:{s.threshold:.0%}(q={s.q:.3f})" for s in cfg.strategies.values()
    )
    print(
        f"{mode} realtime · quarter-Kelly×{cfg.limits.kelly_mult} · "
        f"{strat_desc} · discover every {interval_sec}s (Ctrl+C to stop)"
    )
    bal = trader.collateral_balance()
    if bal is not None:
        print(f"CLOB collateral ≈ ${bal:.2f}")

    def on_log(ev: LogEvent) -> None:
        stamp = ev.ts.strftime("%H:%M:%S")
        print(f"[{stamp}] {ev.message}")

    def on_status(msg: str) -> None:
        print(f"  · {msg}")

    mon = RealtimeMonitor(
        db_path,
        cfg,
        discover_interval_sec=float(interval_sec),
        callbacks=RealtimeCallbacks(on_log=on_log, on_status=on_status),
        trader=trader,
    )
    try:
        mon.run_forever()
    finally:
        mon.stop()
