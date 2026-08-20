from __future__ import annotations

import time
from typing import Any, Iterator

from .http import GAMMA_BASE, PolymarketClient, parse_json_field


class GammaClient:
    def __init__(self, http: PolymarketClient | None = None) -> None:
        self._http = http or PolymarketClient()
        self._owns_http = http is None

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> GammaClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def sports(self) -> list[dict[str, Any]]:
        data = self._http.get_json(f"{GAMMA_BASE}/sports")
        if not isinstance(data, list):
            raise TypeError(f"unexpected /sports payload: {type(data)}")
        return data

    def events(
        self,
        *,
        series_id: str | None = None,
        tag_id: str | None = None,
        closed: bool | None = None,
        active: bool | None = None,
        limit: int = 50,
        offset: int = 0,
        order: str | None = None,
        ascending: bool | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if series_id is not None:
            params["series_id"] = series_id
        if tag_id is not None:
            params["tag_id"] = tag_id
        if closed is not None:
            params["closed"] = str(closed).lower()
        if active is not None:
            params["active"] = str(active).lower()
        if order is not None:
            params["order"] = order
        if ascending is not None:
            params["ascending"] = str(ascending).lower()
        data = self._http.get_json(f"{GAMMA_BASE}/events", params)
        if not isinstance(data, list):
            raise TypeError(f"unexpected /events payload: {type(data)}")
        return data

    def markets(
        self,
        *,
        slug: str | None = None,
        closed: bool | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if slug is not None:
            params["slug"] = slug
        if closed is not None:
            params["closed"] = str(closed).lower()
        data = self._http.get_json(f"{GAMMA_BASE}/markets", params)
        if not isinstance(data, list):
            raise TypeError(f"unexpected /markets payload: {type(data)}")
        return data

    def market_by_id(self, market_id: str) -> dict[str, Any] | None:
        """Fetch a single market by numeric id (works for closed/resolved games)."""
        try:
            data = self._http.get_json(f"{GAMMA_BASE}/markets/{market_id}")
        except Exception:
            return None
        if isinstance(data, dict) and data.get("id") is not None:
            return data
        return None

    def fetch_market(
        self,
        *,
        market_id: str | None = None,
        slug: str | None = None,
    ) -> dict[str, Any] | None:
        """Resolve market metadata; closed games often vanish from slug listings unless closed=true."""
        if market_id:
            raw = self.market_by_id(str(market_id))
            if raw:
                return raw
        if slug:
            for closed in (None, True):
                try:
                    batch = self.markets(slug=slug, closed=closed, limit=1)
                except Exception:
                    batch = []
                if batch:
                    return batch[0]
        return None

    def iter_events(
        self,
        *,
        series_id: str | None = None,
        tag_id: str | None = None,
        closed: bool | None = None,
        active: bool | None = None,
        page_size: int = 50,
        max_events: int | None = None,
        start_offset: int = 0,
    ) -> Iterator[dict[str, Any]]:
        offset = start_offset
        yielded = 0
        while True:
            if max_events is not None and yielded >= max_events:
                return
            limit = page_size
            if max_events is not None:
                limit = min(page_size, max_events - yielded)
            batch = self.events(
                series_id=series_id,
                tag_id=tag_id,
                closed=closed,
                active=active,
                limit=limit,
                offset=offset,
            )
            if not batch:
                return
            for event in batch:
                yield event
                yielded += 1
                if max_events is not None and yielded >= max_events:
                    return
            if len(batch) < limit:
                return
            offset += len(batch)
            # Soft pacing so rediscovery does not hammer Gamma / spike WSL CPU.
            time.sleep(0.05)


def normalize_market(raw: dict[str, Any]) -> dict[str, Any]:
    outcomes = parse_json_field(raw.get("outcomes")) or []
    prices = parse_json_field(raw.get("outcomePrices")) or []
    token_ids = parse_json_field(raw.get("clobTokenIds")) or []
    return {
        "id": str(raw.get("id")),
        "condition_id": raw.get("conditionId"),
        "question": raw.get("question"),
        "slug": raw.get("slug"),
        "outcomes": list(outcomes),
        "outcome_prices": [float(p) for p in prices] if prices else [],
        "token_ids": [str(t) for t in token_ids],
        "volume": float(raw.get("volumeNum") or raw.get("volume") or 0),
        "closed": bool(raw.get("closed")),
        "active": bool(raw.get("active")),
        "start_date": raw.get("startDate"),
        "end_date": raw.get("endDate"),
        "closed_time": raw.get("closedTime"),
        "uma_resolution_status": raw.get("umaResolutionStatus"),
        "sports_market_type": raw.get("sportsMarketType"),
    }
