from __future__ import annotations

import json
import time
from typing import Any

import httpx

DEFAULT_UA = "steamroller/0.1 (+research; local)"
GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"


class HttpError(RuntimeError):
    def __init__(self, status: int, url: str, body: str) -> None:
        super().__init__(f"HTTP {status} for {url}: {body[:300]}")
        self.status = status
        self.url = url
        self.body = body


class PolymarketClient:
    def __init__(
        self,
        *,
        timeout: float = 30.0,
        max_retries: int = 5,
        user_agent: str = DEFAULT_UA,
    ) -> None:
        self._client = httpx.Client(
            timeout=timeout,
            headers={"User-Agent": user_agent, "Accept": "application/json"},
            follow_redirects=True,
        )
        self._max_retries = max_retries

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> PolymarketClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        last_err: Exception | None = None
        for attempt in range(self._max_retries):
            try:
                resp = self._client.get(url, params=params)
                if resp.status_code == 429:
                    wait = float(resp.headers.get("Retry-After", 2 ** attempt))
                    time.sleep(min(wait, 30))
                    continue
                if resp.status_code >= 400:
                    raise HttpError(resp.status_code, str(resp.url), resp.text)
                return resp.json()
            except (httpx.TransportError, HttpError) as exc:
                last_err = exc
                if isinstance(exc, HttpError) and exc.status < 500 and exc.status != 429:
                    raise
                time.sleep(min(2 ** attempt, 20))
        assert last_err is not None
        raise last_err


def parse_json_field(value: Any) -> Any:
    """Gamma often returns arrays as JSON-encoded strings."""
    if value is None:
        return None
    if isinstance(value, (list, dict)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value
