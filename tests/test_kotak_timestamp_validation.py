import math

from bot.kotak_feed import KotakFeed


def test_kotak_exchange_timestamp_freshness_is_fail_closed():
    now = 1_800_000_000.0
    assert KotakFeed._exchange_timestamp_is_fresh(now - 30, now=now)
    assert KotakFeed._exchange_timestamp_is_fresh(now + 30, now=now)
    assert not KotakFeed._exchange_timestamp_is_fresh(now - 30.01, now=now)
    assert not KotakFeed._exchange_timestamp_is_fresh(now + 30.01, now=now)
    assert not KotakFeed._exchange_timestamp_is_fresh(float("nan"), now=now)
    assert not KotakFeed._exchange_timestamp_is_fresh(float("inf"), now=now)
    assert not KotakFeed._exchange_timestamp_is_fresh(0, now=now)
    assert not KotakFeed._exchange_timestamp_is_fresh("not-a-time", now=now)
