from steamroller.clob import executable_ask_usd, parse_book_levels
from steamroller.config import DEFAULT_KELLY_MULT
from steamroller.kelly import kelly_fraction
from steamroller.monitor import SizingLimits, size_bet


def test_quarter_kelly_default():
    assert DEFAULT_KELLY_MULT == 0.25


def test_size_bet_no_edge():
    limits = SizingLimits(kelly_mult=0.25)
    frac, stake, reason = size_bet(bankroll=1000, price=0.99, q=0.98, limits=limits)
    assert reason == "no_edge"
    assert stake == 0


def test_size_bet_positive():
    limits = SizingLimits(kelly_mult=0.25, max_fraction=0.25, max_stake_usd=250)
    q, p = 0.9833, 0.94
    full = kelly_fraction(q, p)
    frac, stake, reason = size_bet(bankroll=1000, price=p, q=q, limits=limits)
    assert reason is None
    assert abs(frac - full * 0.25) < 1e-9
    assert abs(stake - 1000 * frac) < 1e-6


def test_parse_book_levels_skips_junk():
    levels = parse_book_levels(
        [
            {"price": "0.94", "size": "10"},
            {"price": "0", "size": "100"},
            {"price": "0.95", "size": "-1"},
            {"nope": True},
            "bad",
        ]
    )
    assert levels == [(0.94, 10.0)]


def test_executable_ask_usd_only_at_or_below_wanted_price():
    asks = [(0.93, 10.0), (0.94, 20.0), (0.95, 1000.0), (0.99, 5000.0)]
    # 0.93*10 + 0.94*20 = 9.3 + 18.8 = 28.1; ignore worse prices
    assert abs(executable_ask_usd(asks, 0.94) - 28.1) < 1e-9
    assert executable_ask_usd(asks, 0.92) == 0.0


def test_inside_ask_usd_uses_cheapest_level_only():
    from steamroller.clob import inside_ask_usd

    asks = [(0.99, 5000.0), (0.94, 20.0), (0.95, 1000.0)]
    inside = inside_ask_usd(asks)
    assert inside is not None
    best, usd = inside
    assert best == 0.94
    assert abs(usd - 18.8) < 1e-9


def test_select_watch_ask_levels_keeps_target_band():
    from steamroller.clob import select_watch_ask_levels

    asks = [(0.40, 10.0), (0.41, 10.0), (0.70, 10.0), (0.94, 20.0), (0.99, 5.0)]
    kept = dict(select_watch_ask_levels(asks))
    assert 0.40 in kept
    assert 0.94 in kept
    assert 0.99 in kept
    assert 0.70 not in kept


def test_size_bet_caps_to_book_depth():
    limits = SizingLimits(kelly_mult=0.25, max_fraction=0.25, max_stake_usd=250)
    q, p = 0.9833, 0.94
    _, kelly_stake, reason = size_bet(bankroll=1000, price=p, q=q, limits=limits)
    assert reason is None
    assert kelly_stake > 50

    frac, stake, reason = size_bet(
        bankroll=1000, price=p, q=q, limits=limits, executable_usd=28.1
    )
    assert reason is None
    assert abs(stake - 28.1) < 1e-9
    assert abs(frac - 28.1 / 1000) < 1e-9


def test_size_bet_does_not_raise_above_book_for_min_shares():
    limits = SizingLimits(
        kelly_mult=0.25,
        max_fraction=0.25,
        max_stake_usd=250,
        min_shares=5.0,
        min_stake_usd=1.0,
    )
    # 3 shares at 0.94 = $2.82, below 5-share minimum
    frac, stake, reason = size_bet(
        bankroll=1000,
        price=0.94,
        q=0.9833,
        limits=limits,
        executable_usd=2.82,
    )
    assert reason == "thin_book"
    assert abs(stake - 2.82) < 1e-9
    assert frac > 0


def test_size_bet_keeps_kelly_when_book_is_deeper():
    limits = SizingLimits(kelly_mult=0.25, max_fraction=0.25, max_stake_usd=250)
    q, p = 0.9833, 0.94
    frac, stake, reason = size_bet(bankroll=1000, price=p, q=q, limits=limits)
    capped_frac, capped_stake, capped_reason = size_bet(
        bankroll=1000, price=p, q=q, limits=limits, executable_usd=10_000
    )
    assert reason is None and capped_reason is None
    assert abs(stake - capped_stake) < 1e-9
    assert abs(frac - capped_frac) < 1e-9
