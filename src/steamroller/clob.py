from __future__ import annotations

from typing import Any, Iterable

from .http import CLOB_BASE, PolymarketClient

AskLevel = tuple[float, float]  # (price, size in shares)


def parse_book_levels(raw: Any) -> list[AskLevel]:
    """Parse CLOB `{price, size}` rows into float pairs; skip malformed levels."""
    if not isinstance(raw, list):
        return []
    levels: list[AskLevel] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        try:
            price = float(row["price"])
            size = float(row["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if price <= 0 or size <= 0:
            continue
        levels.append((price, size))
    return levels


def executable_ask_usd(asks: Iterable[AskLevel], max_price: float) -> float:
    """USD needed to take all asks at or below `max_price` (the price we want)."""
    if max_price <= 0:
        return 0.0
    total = 0.0
    for price, size in asks:
        if price <= max_price + 1e-12:
            total += price * size
    return total


def inside_ask_usd(asks: Iterable[AskLevel]) -> tuple[float, float] | None:
    """Best ask price and USD size sitting at that price. None if no asks."""
    levels = [(p, s) for p, s in asks if p > 0 and s > 0]
    if not levels:
        return None
    best = min(p for p, _ in levels)
    return best, executable_ask_usd(levels, best)


# Keep inside depth plus the 90¢+ band where our thresholds live (94–96¢).
WATCH_ASK_NEAR_INSIDE = 0.12
WATCH_ASK_TARGET_LO = 0.90
MAX_WATCH_ASK_LEVELS = 256


def select_watch_ask_levels(asks: Iterable[AskLevel]) -> list[AskLevel]:
    """Keep inside-ask neighborhood and trigger-band levels; drop the middle.

    Cheapest-N trim would drop 94¢ size when the inside is 50¢ on a fine tick.
    """
    rows = sorted((float(p), float(s)) for p, s in asks if p > 0 and s > 0)
    if not rows:
        return []
    inside = rows[0][0]
    keep: dict[float, float] = {}
    for price, size in rows:
        if price <= inside + WATCH_ASK_NEAR_INSIDE + 1e-12 or price >= WATCH_ASK_TARGET_LO - 1e-12:
            keep[round(price, 4)] = size
    out = sorted(keep.items())
    if len(out) <= MAX_WATCH_ASK_LEVELS:
        return out
    near = [(p, s) for p, s in out if p <= inside + WATCH_ASK_NEAR_INSIDE + 1e-12]
    band = [(p, s) for p, s in out if p >= WATCH_ASK_TARGET_LO - 1e-12]
    half = MAX_WATCH_ASK_LEVELS // 2
    merged = dict(near[:half])
    merged.update(band[-half:])
    return sorted(merged.items())


class ClobClient:
    def __init__(self, http: PolymarketClient | None = None) -> None:
        self._http = http or PolymarketClient()
        self._owns_http = http is None

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> ClobClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def prices_history(
        self,
        token_id: str,
        *,
        start_ts: int | None = None,
        end_ts: int | None = None,
        interval: str | None = None,
        fidelity: int = 5,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"market": token_id, "fidelity": fidelity}
        if start_ts is not None:
            params["startTs"] = start_ts
        if end_ts is not None:
            params["endTs"] = end_ts
        if interval is not None:
            params["interval"] = interval
        data = self._http.get_json(f"{CLOB_BASE}/prices-history", params)
        history = data.get("history") if isinstance(data, dict) else None
        if not history:
            return []
        return [{"t": int(p["t"]), "p": float(p["p"])} for p in history]

    def prices_history_range(
        self,
        token_id: str,
        start_ts: int,
        end_ts: int,
        *,
        fidelity: int = 5,
        chunk_seconds: int = 15 * 24 * 3600,
    ) -> list[dict[str, Any]]:
        """Fetch history over an absolute window, chunking long ranges."""
        if end_ts <= start_ts:
            return []
        points: list[dict[str, Any]] = []
        cursor = start_ts
        while cursor < end_ts:
            chunk_end = min(cursor + chunk_seconds, end_ts)
            chunk = self.prices_history(
                token_id,
                start_ts=cursor,
                end_ts=chunk_end,
                fidelity=fidelity,
            )
            points.extend(chunk)
            cursor = chunk_end
        # Deduplicate by timestamp (chunk boundaries can overlap slightly)
        by_t: dict[int, float] = {}
        for pt in points:
            by_t[pt["t"]] = pt["p"]
        return [{"t": t, "p": by_t[t]} for t in sorted(by_t)]

    def midpoint(self, token_id: str) -> float | None:
        try:
            data = self._http.get_json(
                f"{CLOB_BASE}/midpoint",
                {"token_id": token_id},
            )
        except Exception:
            return None
        if isinstance(data, dict) and "mid" in data:
            return float(data["mid"])
        return None

    def order_book(self, token_id: str) -> dict[str, Any]:
        data = self._http.get_json(f"{CLOB_BASE}/book", {"token_id": token_id})
        if not isinstance(data, dict):
            raise TypeError(f"unexpected /book payload: {type(data)}")
        return data

    def asks(self, token_id: str) -> list[AskLevel]:
        return parse_book_levels(self.order_book(token_id).get("asks"))


def fetch_asks(token_id: str) -> list[AskLevel]:
    with ClobClient() as clob:
        return clob.asks(token_id)
