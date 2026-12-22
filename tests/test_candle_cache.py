from contextlib import contextmanager
from datetime import datetime, timezone

from bot.database import Store


class FakeCursor:
    def __init__(self, rows=None, connection=None):
        self.rows = rows or []
        self.connection = connection

    def fetchall(self):
        return self.rows

    def executemany(self, sql, rows):
        self.connection.batch_sql = sql
        self.connection.batch.extend(rows)


class FakeConnection:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.executed = []
        self.batch = []
        self.batch_sql = None

    @contextmanager
    def transaction(self):
        yield

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        return FakeCursor(self.rows if "SELECT candle_time" in sql else [])

    def cursor(self):
        return FakeCursor(connection=self)


class FakePool:
    def __init__(self, connection):
        self._connection = connection

    @contextmanager
    def connection(self):
        yield self._connection


def test_save_market_candles_uses_psycopg3_cursor_executemany():
    store = Store.__new__(Store)
    connection = FakeConnection()
    store.pool = FakePool(connection)
    candles = [
        {"time": datetime(2026, 12, 22, 9, 15, tzinfo=timezone.utc),
         "open": 100, "high": 102, "low": 99, "close": 101, "volume": 500}
    ]

    assert not hasattr(connection, "executemany")
    assert store.save_market_candles("ABC", "123", candles) == 1
    assert len(connection.batch) == 1
    assert connection.batch[0][0:2] == ("ABC", "123")
    assert "ON CONFLICT" in connection.batch_sql


def test_load_market_candles_rejects_invalid_ohlc_and_unaligned_timestamps():
    store = Store.__new__(Store)
    good = (datetime(2026, 12, 22, 9, 15, tzinfo=timezone.utc), 100, 102, 99, 101, 500)
    bad_ohlc = (datetime(2026, 12, 22, 9, 20, tzinfo=timezone.utc), 100, 101, 102, 99, 500)
    unaligned = (datetime(2026, 12, 22, 9, 22, tzinfo=timezone.utc), 100, 102, 99, 101, 500)
    connection = FakeConnection([good, bad_ohlc, unaligned])
    store.pool = FakePool(connection)

    rows = store.load_market_candles("ABC", "123")
    assert rows == [{
        "time": good[0], "open": 100.0, "high": 102.0,
        "low": 99.0, "close": 101.0, "volume": 500.0,
    }]


def test_cache_accepts_weekend_and_holiday_gaps_within_retention_window():
    from main import _cache_is_usable
    now = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
    rows = [{"time": datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)}] * 79
    rows.append({"time": datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)})
    assert _cache_is_usable(rows, now.timestamp()) is True


def test_cache_rejects_stale_short_and_future_cache():
    from main import _cache_is_usable
    now = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc).timestamp()
    short = [{"time": datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)}] * 79
    stale = [{"time": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)}] * 80
    future = [{"time": datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)}] * 80
    assert _cache_is_usable(short, now) is False
    assert _cache_is_usable(stale, now) is False
    assert _cache_is_usable(future, now) is False
