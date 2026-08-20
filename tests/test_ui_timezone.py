from __future__ import annotations

from datetime import datetime, timezone

from steamroller.timeutil import format_ui, to_ui, ui_timezone_name, ui_zone
from steamroller.tui import _fmt_when, format_ask_usd


def test_ui_timezone_from_env(monkeypatch):
    monkeypatch.setenv("STEAMROLLER_UI_TIMEZONE", "America/Chicago")
    assert ui_timezone_name() == "America/Chicago"
    assert str(ui_zone()) == "America/Chicago"


def test_ui_timezone_invalid_falls_back_to_utc(monkeypatch):
    monkeypatch.setenv("STEAMROLLER_UI_TIMEZONE", "Not/A_Zone")
    assert ui_zone().key == "UTC"


def test_format_ui_chicago(monkeypatch):
    monkeypatch.setenv("STEAMROLLER_UI_TIMEZONE", "America/Chicago")
    # August is CDT (UTC-5)
    assert format_ui("2026-08-14T18:30:00+00:00") == "08-14 13:30"
    assert format_ui("2026-08-01 12:00:00") == "08-01 07:00"
    local = to_ui(datetime(2026, 8, 14, 18, 30, tzinfo=timezone.utc))
    assert local is not None
    assert local.hour == 13


def test_fmt_when_prefers_settle_time(monkeypatch):
    monkeypatch.setenv("STEAMROLLER_UI_TIMEZONE", "UTC")
    assert _fmt_when("2026-08-01 12:00:00", "2026-08-14T18:30:00+00:00") == "08-14 18:30"
    assert _fmt_when("2026-08-01 12:00:00", None) == "08-01 12:00"
    assert _fmt_when(None, None) == "—"


def test_fmt_when_converts_to_chicago(monkeypatch):
    monkeypatch.setenv("STEAMROLLER_UI_TIMEZONE", "America/Chicago")
    assert _fmt_when("2026-08-01 12:00:00", "2026-08-14T18:30:00+00:00") == "08-14 13:30"


def test_format_ask_usd():
    assert format_ask_usd(None) == "—"
    assert format_ask_usd(0.0) == "$0.0"
    assert format_ask_usd(18.8) == "$19"
    assert format_ask_usd(9.4) == "$9.4"
    assert format_ask_usd(1500) == "$1.5k"
    assert format_ask_usd(25000) == "$25k"
