from __future__ import annotations

from steamroller.monitor import MarketSnapshot, refresh_snapshot_prices
from steamroller.realtime import WatchBook, apply_ws_price_update


def _snap(**kwargs) -> MarketSnapshot:
    base = dict(
        league="mlb",
        market_id="m1",
        question="Yankees vs Red Sox",
        event_title="Yankees vs Red Sox",
        outcomes=["Yankees", "Red Sox"],
        prices=[0.55, 0.45],
        token_ids=["tok_a", "tok_b"],
        threshold=0.94,
        best_idx=0,
        best_price=0.55,
        best_label="Yankees",
        gap=0.39,
        zone="watch",
        condition_id="0xcond",
    )
    base.update(kwargs)
    return MarketSnapshot(**base)


def test_best_bid_ask_updates_price_and_zone():
    book = WatchBook()
    book.replace([_snap(prices=[0.90, 0.10], best_price=0.90, gap=0.04, zone="near")])
    changed, price_changed = apply_ws_price_update(
        book,
        {
            "event_type": "best_bid_ask",
            "asset_id": "tok_a",
            "best_bid": "0.93",
            "best_ask": "0.95",
        },
    )
    assert changed is not None
    assert price_changed
    assert changed.prices[0] == 0.95
    assert changed.zone == "triggered"
    assert changed.best_price == 0.95


def test_price_change_uses_best_ask():
    book = WatchBook()
    book.replace([_snap()])
    changed, price_changed = apply_ws_price_update(
        book,
        {
            "event_type": "price_change",
            "price_changes": [
                {
                    "asset_id": "tok_b",
                    "price": "0.40",
                    "best_ask": "0.42",
                    "best_bid": "0.41",
                }
            ],
        },
    )
    assert changed is not None
    assert price_changed
    assert changed.prices[1] == 0.42


def test_book_events_ignored():
    book = WatchBook()
    book.replace([_snap(prices=[0.55, 0.45])])
    changed, price_changed = apply_ws_price_update(
        book,
        {
            "event_type": "book",
            "asset_id": "tok_a",
            "asks": [{"price": "0.99", "size": "100"}] * 500,
        },
    )
    assert changed is None
    assert not price_changed
    assert book.by_market_id["m1"].prices[0] == 0.55


def test_copy_snapshot_isolates_lists():
    from steamroller.realtime import copy_snapshot

    snap = _snap(prices=[0.55, 0.45])
    cloned = copy_snapshot(snap)
    cloned.prices[0] = 0.99
    assert snap.prices[0] == 0.55


def test_refresh_snapshot_prices():
    snap = _snap(prices=[0.20, 0.80])
    refresh_snapshot_prices(snap)
    assert snap.best_idx == 1
    assert snap.best_label == "Red Sox"
    assert snap.best_price == 0.80


def test_ws_skips_book_raw_without_parse():
    from steamroller.ws_market import _looks_like_book_only

    assert _looks_like_book_only('{"event_type":"book","asks":[]}')
    assert _looks_like_book_only('[{"event_type":"book","asks":[]}]')
    assert not _looks_like_book_only('{"event_type":"best_bid_ask","best_ask":"0.9"}')
    assert not _looks_like_book_only(
        '[{"event_type":"book"},{"event_type":"best_bid_ask","best_ask":"0.9"}]'
    )


def test_summarize_book_frame_inside_ask_only():
    from steamroller.ws_market import summarize_book_frame

    raw = (
        '{"event_type":"book","asset_id":"tok_a","bids":['
        '{"price":"0.01","size":"99999"}],"asks":['
        '{"price":"0.94","size":"20"},{"price":"0.99","size":"5000"}]}'
    )
    summary = summarize_book_frame(raw)
    assert summary is not None
    assert summary["event_type"] == "book_liq"
    assert summary["asset_id"] == "tok_a"
    assert summary["best_ask"] == 0.94
    assert abs(summary["ask_usd"] - 18.8) < 1e-9
    assert summary["asks"][0] == (0.94, 20.0)


def test_summarize_book_array_payload():
    from steamroller.ws_market import summarize_book_frames

    raw = (
        '[{"event_type":"book","asset_id":"tok_a","asks":'
        '[{"price":"0.94","size":"20"}]},'
        '{"event_type":"book","asset_id":"tok_b","asks":'
        '[{"price":"0.10","size":"50"}]}]'
    )
    frames = summarize_book_frames(raw)
    assert [f["asset_id"] for f in frames] == ["tok_a", "tok_b"]
    assert abs(frames[0]["ask_usd"] - 18.8) < 1e-9
    assert abs(frames[1]["ask_usd"] - 5.0) < 1e-9


def test_book_liq_sets_ask_usd_without_walking():
    book = WatchBook()
    book.replace([_snap(prices=[0.94, 0.06], best_price=0.94, gap=0.0, zone="triggered")])
    changed, price_changed = apply_ws_price_update(
        book,
        {
            "event_type": "book_liq",
            "asset_id": "tok_a",
            "best_ask": 0.94,
            "ask_usd": 18.8,
            "asks": [(0.94, 20.0), (0.95, 10.0), (0.99, 5000.0)],
        },
    )
    assert changed is not None
    assert not price_changed
    assert abs(changed.ask_usd - 18.8) < 1e-9
    assert changed.ask_token_id == "tok_a"
    # T=94¢ so target includes 0.94 only (not 0.95/0.99)
    assert abs(changed.ask_usd_at_target - 18.8) < 1e-9


def test_price_change_sell_at_best_ask_updates_liq():
    book = WatchBook()
    book.replace(
        [_snap(prices=[0.94, 0.06], best_price=0.94, gap=0.0, zone="triggered")]
    )
    apply_ws_price_update(
        book,
        {
            "event_type": "book_liq",
            "asset_id": "tok_a",
            "best_ask": 0.94,
            "asks": [(0.94, 20.0)],
        },
    )
    changed, price_changed = apply_ws_price_update(
        book,
        {
            "event_type": "price_change",
            "price_changes": [
                {
                    "asset_id": "tok_a",
                    "price": "0.94",
                    "size": "10",
                    "side": "SELL",
                    "best_ask": "0.94",
                }
            ],
        },
    )
    assert changed is not None
    assert not price_changed
    assert abs(changed.ask_usd - 9.4) < 1e-9


def test_best_bid_ask_recomputes_ask_usd_from_ladder():
    book = WatchBook()
    book.replace(
        [_snap(prices=[0.94, 0.06], best_price=0.94, gap=0.0, zone="triggered")]
    )
    apply_ws_price_update(
        book,
        {
            "event_type": "book_liq",
            "asset_id": "tok_a",
            "best_ask": 0.94,
            "asks": [(0.94, 20.0), (0.95, 8.0), (0.96, 50.0)],
        },
    )
    changed, price_changed = apply_ws_price_update(
        book,
        {
            "event_type": "best_bid_ask",
            "asset_id": "tok_a",
            "best_bid": "0.94",
            "best_ask": "0.95",
        },
    )
    assert changed is not None
    assert price_changed
    # 0.94 dropped (worse than new inside); Ask$ is 8 shares @ 0.95
    assert abs(changed.ask_usd - 7.6) < 1e-9
    # Already through T=94¢, so nothing is available at the target price
    assert changed.ask_usd_at_target == 0.0


def test_best_bid_ask_clears_stale_liq_when_price_moves():
    book = WatchBook()
    book.replace(
        [
            _snap(
                prices=[0.94, 0.06],
                best_price=0.94,
                gap=0.0,
                zone="triggered",
                ask_usd=18.8,
                ask_token_id="tok_a",
            )
        ]
    )
    changed, price_changed = apply_ws_price_update(
        book,
        {
            "event_type": "best_bid_ask",
            "asset_id": "tok_a",
            "best_bid": "0.95",
            "best_ask": "0.96",
        },
    )
    assert changed is not None
    assert price_changed
    assert changed.ask_usd is None


def test_replace_preserves_ask_ladder():
    book = WatchBook()
    book.replace(
        [_snap(prices=[0.94, 0.06], best_price=0.94, gap=0.0, zone="triggered")]
    )
    apply_ws_price_update(
        book,
        {
            "event_type": "book_liq",
            "asset_id": "tok_a",
            "best_ask": 0.94,
            "asks": [(0.94, 20.0)],
        },
    )
    book.replace(
        [_snap(prices=[0.94, 0.06], best_price=0.94, gap=0.0, zone="triggered")]
    )
    assert abs(book.by_market_id["m1"].ask_usd - 18.8) < 1e-9


def test_ask_usd_at_target_while_price_is_below_threshold():
    book = WatchBook()
    book.replace([_snap()])  # px=0.55, T=0.94
    changed, _ = apply_ws_price_update(
        book,
        {
            "event_type": "book_liq",
            "asset_id": "tok_a",
            "best_ask": 0.55,
            "asks": [(0.55, 10.0), (0.80, 100.0), (0.94, 20.0), (0.99, 5000.0)],
        },
    )
    assert changed is not None
    assert abs(changed.ask_usd - 5.5) < 1e-9
    # Only the 94¢ level — not the walk from 55¢ up to T
    assert abs(changed.ask_usd_at_target - 18.8) < 1e-9
