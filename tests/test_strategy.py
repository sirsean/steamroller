from steamroller.strategy import evaluate_market, first_threshold_cross, settle_pnl


def test_first_cross_picks_earliest():
    series = [
        [(100, 0.5), (200, 0.91), (300, 0.95)],
        [(150, 0.92), (250, 0.4)],
    ]
    trig = first_threshold_cross(series, 0.90)
    assert trig is not None
    assert trig.outcome_index == 1
    assert trig.trigger_ts == 150
    assert trig.entry_price == 0.92


def test_evaluate_and_pnl():
    series = [
        [(100, 0.4), (200, 0.91)],
        [(100, 0.6), (200, 0.09)],
    ]
    results = evaluate_market(series, [1.0, 0.0], [0.90])
    assert len(results) == 1
    assert results[0].won is True
    assert results[0].pnl == settle_pnl(0.91, True)
