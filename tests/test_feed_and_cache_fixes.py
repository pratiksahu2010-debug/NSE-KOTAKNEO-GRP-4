import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from bot.candles import CandleBuilder
from bot.group4_engines import _participation
from bot.kotak_feed import KotakFeed
from main import _cache_is_complete, _reconnect_feed

IST = ZoneInfo("Asia/Kolkata")


def _day(year, month, day, count=75):
    start = datetime(year, month, day, 9, 15, tzinfo=IST)
    return [{"time": start + timedelta(minutes=5 * i)} for i in range(count)]


def test_cache_requires_full_previous_session():
    now = datetime(2026, 12, 22, 8, 30, tzinfo=IST)
    assert _cache_is_complete(_day(2026, 12, 21), now)
    assert not _cache_is_complete(_day(2026, 12, 21, 74), now)
    assert not _cache_is_complete(_day(2026, 12, 18), now)


def test_cache_rejects_hole_in_today():
    now = datetime(2026, 12, 22, 9, 31, tzinfo=IST)
    previous = _day(2026, 12, 21)
    assert _cache_is_complete(previous + _day(2026, 12, 22, 3), now)
    assert not _cache_is_complete(previous + _day(2026, 12, 22, 2), now)


def test_sdk_disconnect_is_counted_but_not_during_stop():
    feed = KotakFeed(None, [], asyncio.Queue())
    feed._on_sdk_disconnect()
    feed._stop.set()
    feed._on_sdk_disconnect()
    assert feed.metrics()["gap_count"] == 1


def test_premarket_reconnect_does_not_wait_for_ticks():
    class Feed:
        connected = type("Flag", (), {"is_set": lambda self: True})()

        def metrics(self):
            return {"dropped_ticks": 0, "subscription_error": None,
                    "subscription_status": "subscription_call_completed",
                    "unexpected_symbols": []}

        def is_healthy(self):
            return False

        def stop(self):
            pass

        def restart(self, loop):
            pass

    async def no_sleep(_):
        pass

    asyncio.run(_reconnect_feed(Feed(), "disconnected", sleep_fn=no_sleep,
                                timeout=1, require_ticks=False))


def test_opening_candle_kept_only_when_heard_from_the_start():
    def at(minute, second):
        return datetime(2026, 12, 22, 9, minute, second, tzinfo=IST).timestamp()

    builder = CandleBuilder()
    builder.update("X", at(15, 2), 100, 10)
    assert builder.update("X", at(20, 1), 101, 20)["open"] == 100
    late = CandleBuilder()
    late.update("X", at(15, 40), 100, 10)
    assert late.update("X", at(20, 1), 101, 20) is None


def test_cash_index_has_no_synthetic_participation_or_rvol():
    # Cash indices have no directly traded spot volume. Treat RVOL as
    # unavailable rather than manufacturing a neutral 1.0 participation value.
    assert _participation("NSE:NIFTY50-INDEX", None) is None
