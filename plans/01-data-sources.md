# Data sources

## APIs

| Need | Endpoint |
|------|----------|
| League catalog | `GET https://gamma-api.polymarket.com/sports` |
| Events / markets / resolution | `GET https://gamma-api.polymarket.com/events` |
| Odds history | `GET https://clob.polymarket.com/prices-history` |
| Recent trades (optional) | `GET https://data-api.polymarket.com/trades` |

Sports parent tag: `id=1`, slug `sports`.

## Closed-market history quirk

For resolved markets, `interval=max` (and similar) often returns `{"history":[]}`.

**Use absolute ranges instead:**

```
GET /prices-history?market={tokenId}&startTs={unix}&endTs={unix}&fidelity={minutes}
```

Window: roughly `startDate - 1d` through `closedTime + a few hours`. Chunk long windows (e.g. 15 days) if needed.

Always send a `User-Agent` header; bare requests can get HTTP 403.

## Closed series listing quirk

Gamma `/events?series_id=…&closed=true` often returns **oldest first**. MLB especially has years of pre-2025 events before recent games appear. Ingest probes for a starting offset and skips events before `min_end_date` (default 2025-01-01), counting only markets that successfully get price history toward `limit_per_league`.

## Rate limits (Gamma, approximate)

- General: 4000 / 10s
- `/events`: 500 / 10s
- `/markets`: 300 / 10s

Backoff on HTTP 429.

## Fidelity

Default ingest fidelity: **5 minutes** for game markets (balance of detail vs request size).
