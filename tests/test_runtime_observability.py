from main import _redact_runtime_error, _tick_timestamp


def test_runtime_error_redacts_telegram_token_and_database_dsn():
    token = "123456:TOP_SECRET"
    dsn = "postgresql://user:password@host/database"
    exc = RuntimeError(f"send failed for {token}; database={dsn}")

    message = _redact_runtime_error(exc, token, dsn)

    assert "RuntimeError:" in message
    assert "[redacted]" in message
    assert token not in message
    assert dsn not in message


def test_tick_timestamp_prefers_exchange_feed_time_over_last_trade_time():
    tick = {
        "exch_feed_time": 1_800_000_100,
        "last_traded_time": 1_800_000_000,
        "timestamp": 1_800_000_050,
    }

    assert _tick_timestamp(tick) == 1_800_000_100
