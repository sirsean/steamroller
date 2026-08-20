from datetime import datetime, timezone

from steamroller.active_games import is_currently_active_game


def test_excludes_ended_and_far_future():
    now = datetime(2026, 8, 10, 18, 0, tzinfo=timezone.utc)
    ended = {
        "ended": True,
        "live": False,
        "startTime": "2026-08-06T18:20:00Z",
        "title": "Toronto Blue Jays vs. Chicago Cubs",
    }
    future = {
        "ended": False,
        "live": False,
        "startTime": "2026-08-21T19:00:00Z",
        "title": "Arsenal FC vs. Coventry City FC",
    }
    live = {
        "ended": False,
        "live": True,
        "startTime": "2026-08-10T17:00:00Z",
        "period": "Top 5th",
        "score": "2-1",
    }
    tonight = {
        "ended": False,
        "live": False,
        "startTime": "2026-08-10T23:07:00Z",  # ~5h ahead
    }
    assert is_currently_active_game(ended, now=now) is False
    assert is_currently_active_game(future, now=now) is False
    assert is_currently_active_game(live, now=now) is True
    assert is_currently_active_game(tonight, now=now, pregame_hours=12) is True
    assert is_currently_active_game(tonight, now=now, pregame_hours=3) is False


def test_rejects_bogus_live_flag_far_ahead():
    now = datetime(2026, 8, 10, 18, 0, tzinfo=timezone.utc)
    bogus = {
        "ended": False,
        "live": True,
        "startTime": "2026-08-20T18:10:00Z",
    }
    assert is_currently_active_game(bogus, now=now) is False
