from datetime import datetime
from zoneinfo import ZoneInfo

from bot.market import in_session, is_market_day

IST = ZoneInfo("Asia/Kolkata")


def test_market_day_is_true_before_open_on_weekday(monkeypatch):
    monkeypatch.setenv("NSE_HOLIDAYS", "")
    now = datetime(2026, 12, 21, 8, 45, tzinfo=IST)
    assert is_market_day(now)
    assert not in_session(now)


def test_weekend_is_not_market_day(monkeypatch):
    monkeypatch.setenv("NSE_HOLIDAYS", "")
    now = datetime(2026, 12, 20, 10, 0, tzinfo=IST)
    assert not is_market_day(now)
    assert not in_session(now)


def test_configured_nse_holiday_is_not_market_day(monkeypatch):
    monkeypatch.setenv("NSE_HOLIDAYS", "2026-12-25")
    now = datetime(2026, 12, 25, 10, 0, tzinfo=IST)
    assert not is_market_day(now)
    assert not in_session(now)


def test_session_boundaries_remain_unchanged(monkeypatch):
    monkeypatch.setenv("NSE_HOLIDAYS", "")
    assert not in_session(datetime(2026, 12, 21, 9, 14, 59, tzinfo=IST))
    assert in_session(datetime(2026, 12, 21, 9, 15, 0, tzinfo=IST))
    assert in_session(datetime(2026, 12, 21, 15, 30, 0, tzinfo=IST))
    assert not in_session(datetime(2026, 12, 21, 15, 30, 1, tzinfo=IST))
