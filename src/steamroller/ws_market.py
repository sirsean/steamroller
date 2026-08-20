from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from .clob import inside_ask_usd, select_watch_ask_levels

logger = logging.getLogger(__name__)

MARKET_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
PING_INTERVAL_SEC = 10.0
# Keep frames/queue modest — sports books can dump multi-MB payloads; WSL OOMs hard.
MAX_WS_MESSAGE_BYTES = 1_000_000
MAX_WS_QUEUE = 16

MessageHandler = Callable[[dict[str, Any]], Awaitable[None] | None]


_NON_BOOK_MARKERS = (
    '"event_type":"best_bid_ask"',
    '"event_type": "best_bid_ask"',
    '"event_type":"price_change"',
    '"event_type": "price_change"',
    '"event_type":"last_trade_price"',
    '"event_type": "last_trade_price"',
    '"event_type":"market_resolved"',
    '"event_type": "market_resolved"',
    '"event_type":"tick_size_change"',
    '"event_type": "tick_size_change"',
)


def _looks_like_book_only(raw: str) -> bool:
    """True when this frame is book data we should not json.loads."""
    if '"event_type":"book"' not in raw and '"event_type": "book"' not in raw:
        return False
    if raw[:1] == "{":
        return True
    # Array of books (common on subscribe). Skip json.loads unless other events
    # are mixed in — full books are multi-MB and OOM WSL.
    return not any(m in raw for m in _NON_BOOK_MARKERS)


def _json_quoted_field(blob: str, key: str, *, last: bool = False) -> str | None:
    needle = f'"{key}"'
    i = blob.rfind(needle) if last else blob.find(needle)
    if i < 0:
        return None
    colon = blob.find(":", i + len(needle))
    if colon < 0:
        return None
    j = colon + 1
    n = len(blob)
    while j < n and blob[j] in " \t\n\r":
        j += 1
    if j >= n or blob[j] != '"':
        return None
    j += 1
    end = blob.find('"', j)
    if end < 0:
        return None
    return blob[j:end]


def _parse_price_size_objects(blob: str) -> list[tuple[float, float]]:
    """Parse consecutive `{price, size}` objects from a JSON array body."""
    levels: list[tuple[float, float]] = []
    i = 0
    n = len(blob)
    while i < n:
        start = blob.find("{", i)
        if start < 0:
            break
        end = blob.find("}", start)
        if end < 0:
            break
        chunk = blob[start : end + 1]
        price_s = _json_quoted_field(chunk, "price")
        size_s = _json_quoted_field(chunk, "size")
        if price_s is not None and size_s is not None:
            try:
                price = float(price_s)
                size = float(size_s)
            except ValueError:
                price = size = 0.0
            if price > 0 and size > 0:
                levels.append((price, size))
                if len(levels) >= 4000:
                    break
        i = end + 1
    return levels


def _summary_from_asks(asset_id: str, asks: list[tuple[float, float]]) -> dict[str, Any]:
    if not asks:
        return {
            "event_type": "book_liq",
            "asset_id": asset_id,
            "best_ask": None,
            "ask_usd": 0.0,
            "asks": [],
        }
    inside = inside_ask_usd(asks)
    best_ask, ask_usd = inside if inside is not None else (None, 0.0)
    return {
        "event_type": "book_liq",
        "asset_id": asset_id,
        "best_ask": best_ask,
        "ask_usd": ask_usd,
        "asks": select_watch_ask_levels(asks),
    }


def summarize_book_frames(raw: str) -> list[dict[str, Any]]:
    """Pull compact ask ladders out of one or more `book` objects in `raw`.

    Does not json.loads the frame (sports books are huge). Each token keeps the
    cheapest ask levels so later `best_bid_ask` / `price_change` events can
    recompute Ask$ from the WS stream.
    """
    summaries: list[dict[str, Any]] = []
    start = 0
    while True:
        k = raw.find('"asks"', start)
        if k < 0:
            break
        lookback = raw[max(0, k - 4000) : k]
        asset_id = _json_quoted_field(lookback, "asset_id", last=True)
        bracket = raw.find("[", k + 6)
        start = k + 6
        if not asset_id or bracket < 0:
            continue
        close = raw.find("]", bracket)
        window_end = len(raw) if close < 0 else close
        window_end = min(window_end, bracket + 250_000)
        asks = _parse_price_size_objects(raw[bracket:window_end])
        summaries.append(_summary_from_asks(asset_id, asks))
        if close > 0:
            start = max(start, close)
    return summaries


def summarize_book_frame(raw: str) -> dict[str, Any] | None:
    """Reduce a raw `book` frame to inside-ask liquidity without json.loads."""
    frames = summarize_book_frames(raw)
    return frames[0] if frames else None


class MarketWebsocket:
    """Polymarket CLOB market-channel client."""

    def __init__(
        self,
        *,
        url: str = MARKET_WS_URL,
        on_message: MessageHandler | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> None:
        self.url = url
        self.on_message = on_message
        self.on_status = on_status
        self._ws: Any = None
        self._subscribed: set[str] = set()
        self._stop = asyncio.Event()

    def _status(self, msg: str) -> None:
        if self.on_status:
            self.on_status(msg)
        logger.info(msg)

    async def run(self, initial_asset_ids: Iterable[str] | None = None) -> None:
        try:
            import websockets
        except ImportError as exc:
            raise RuntimeError(
                "websockets package required for realtime monitor: pip install websockets"
            ) from exc

        asset_ids = [str(a) for a in (initial_asset_ids or []) if a]
        if asset_ids:
            self._subscribed = set(asset_ids)
        backoff = 1.0
        while not self._stop.is_set():
            try:
                async with websockets.connect(
                    self.url,
                    ping_interval=None,
                    max_size=MAX_WS_MESSAGE_BYTES,
                    max_queue=MAX_WS_QUEUE,
                ) as ws:
                    self._ws = ws
                    self._status("WS connected")
                    backoff = 1.0
                    # Re-subscribe current book after (re)connect
                    await self._subscribe(sorted(self._subscribed), replace=True)
                    ping_task = asyncio.create_task(self._ping_loop())
                    try:
                        async for raw in ws:
                            if self._stop.is_set():
                                break
                            if raw == "PONG":
                                continue
                            if isinstance(raw, bytes):
                                raw = raw.decode("utf-8", errors="replace")
                            await self._dispatch(raw)
                    finally:
                        ping_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await ping_task
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._status(f"WS disconnected: {exc}; retry in {backoff:.0f}s")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
            finally:
                self._ws = None

    async def stop(self) -> None:
        self._stop.set()
        ws = self._ws
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()

    async def set_assets(self, asset_ids: Iterable[str]) -> None:
        desired = {str(a) for a in asset_ids if a}
        to_add = sorted(desired - self._subscribed)
        to_remove = sorted(self._subscribed - desired)
        if to_remove:
            await self._send({"assets_ids": to_remove, "operation": "unsubscribe"})
            self._subscribed -= set(to_remove)
        if to_add:
            await self._subscribe(to_add, replace=False)
        self._status(f"WS watching {len(self._subscribed)} tokens")

    async def _subscribe(self, asset_ids: list[str], *, replace: bool) -> None:
        if replace:
            self._subscribed = set(asset_ids)
            payload = {
                "assets_ids": asset_ids,
                "type": "market",
                "custom_feature_enabled": True,
            }
        else:
            if not asset_ids:
                return
            self._subscribed.update(asset_ids)
            payload = {
                "assets_ids": asset_ids,
                "operation": "subscribe",
                "custom_feature_enabled": True,
            }
        await self._send(payload)

    async def _send(self, payload: dict[str, Any]) -> None:
        if self._ws is None:
            return
        await self._ws.send(json.dumps(payload))

    async def _ping_loop(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(PING_INTERVAL_SEC)
            if self._ws is None:
                return
            try:
                await self._ws.send("PING")
            except Exception:
                return

    async def _emit(self, msg: dict[str, Any]) -> None:
        if not self.on_message:
            return
        result = self.on_message(msg)
        if asyncio.iscoroutine(result):
            await result

    async def _dispatch(self, raw: str) -> None:
        if '"asks"' in raw and (
            '"event_type":"book"' in raw or '"event_type": "book"' in raw
        ):
            for summary in summarize_book_frames(raw):
                await self._emit(summary)
            if _looks_like_book_only(raw) or len(raw) > 100_000:
                return
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return
        if isinstance(data, list):
            messages = [m for m in data if isinstance(m, dict)]
        elif isinstance(data, dict):
            messages = [data]
        else:
            return
        for msg in messages:
            et = str(msg.get("event_type") or msg.get("type") or "").lower()
            if et == "book":
                continue
            await self._emit(msg)
