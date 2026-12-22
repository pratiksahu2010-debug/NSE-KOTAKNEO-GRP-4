from app import _production_acceptance


def _healthy_snapshot():
    return {
        "healthy": True,
        "market": {"is_open": True},
        "checks": {
            "database": {"ok": True},
            "kotak_app_configuration": {"ok": True},
            "kotak_session": {"ok": True},
            "scanner_thread": {"ok": True},
            "scanner_lease": {"ok": True},
            "scanner_heartbeat": {"ok": True},
            "market_data_feed": {"ok": True},
            "first_tick_proof": {"ok": True, "status": "first_tick_received"},
        },
        "feed_healthy": True,
        "feed": {"dropped_ticks": 0, "stale_timestamp_count": 0, "invalid_timestamp_count": 0},
        "subscription_ack_count": 100,
        "subscription_ack_expected": 100,
        "subscription_ack_missing": [],
        "components": {
            "universe": {"total_count": 100, "fixed_count": 60, "dynamic_count": 40},
            "completed_candles": {"completed": 25},
            "strategy_evaluation": {"engine_a": 120, "engine_b": 118},
            "telegram": {
                "alerts_enabled": True,
                "config_ok": True,
                "last_delivery_error": None,
                "outbox": {
                    "last_signal_persisted_at": "2026-12-22T10:00:00+05:30",
                    "last_sent_at": "2026-12-22T10:00:02+05:30",
                    "last_telegram_message_id": 12345,
                },
            },
        },
    }


def test_acceptance_passes_only_when_all_live_gates_have_evidence():
    result = _production_acceptance(_healthy_snapshot())
    assert result["complete"] is True
    assert result["failed_gates"] == []
    assert all(item["status"] == "pass" for item in result["gates"].values())


def test_subscription_ack_alone_does_not_prove_first_market_tick():
    snapshot = _healthy_snapshot()
    snapshot["checks"]["first_tick_proof"] = {
        "ok": False, "status": "subscription_call_completed"
    }
    result = _production_acceptance(snapshot)
    assert result["complete"] is False
    assert "first_real_tick" in result["failed_gates"]


def test_any_dropped_tick_blocks_production_acceptance():
    snapshot = _healthy_snapshot()
    snapshot["feed"]["dropped_ticks"] = 1
    result = _production_acceptance(snapshot)
    assert result["complete"] is False
    assert "feed_integrity" in result["failed_gates"]


def test_incomplete_subscription_ack_blocks_acceptance():
    snapshot = _healthy_snapshot()
    snapshot["subscription_ack_count"] = 99
    snapshot["subscription_ack_missing"] = ["RELIANCE"]
    result = _production_acceptance(snapshot)
    assert result["complete"] is False
    assert "subscription_ack_complete" in result["failed_gates"]


def test_each_engine_must_be_evaluated():
    snapshot = _healthy_snapshot()
    snapshot["components"]["strategy_evaluation"]["engine_b"] = 0
    result = _production_acceptance(snapshot)
    assert result["complete"] is False
    assert "engine_b_evaluated" in result["failed_gates"]


def test_real_delivery_proof_is_required_and_synthetic_signal_is_not_used():
    snapshot = _healthy_snapshot()
    snapshot["components"]["telegram"]["outbox"]["last_sent_at"] = None
    snapshot["components"]["telegram"]["outbox"]["last_telegram_message_id"] = None
    result = _production_acceptance(snapshot)
    assert result["complete"] is False
    assert "real_telegram_delivery" in result["failed_gates"]


def test_persisted_outbox_error_blocks_delivery_acceptance_after_restart():
    snapshot = _healthy_snapshot()
    snapshot["components"]["telegram"]["outbox"]["last_error"] = "Telegram timeout"
    result = _production_acceptance(snapshot)
    assert result["complete"] is False
    assert "real_telegram_delivery" in result["failed_gates"]


def test_market_closed_defers_live_market_acceptance_gates():
    snapshot = _healthy_snapshot()
    snapshot["market"]["is_open"] = False
    result = _production_acceptance(snapshot)
    assert result["complete"] is False
    assert result["operationally_ready"] is True
    assert result["market_gates_deferred"] is True
    assert result["gates"]["first_real_tick"]["status"] == "not_required"
    assert result["gates"]["real_telegram_delivery"]["status"] == "not_required"


def test_cache_acceptance_can_require_engine_b_history_depth():
    from datetime import datetime, timezone, timedelta
    from main import _cache_is_usable

    now = datetime.now(timezone.utc)
    rows_80 = [{"time": now - timedelta(minutes=5 * (79 - i))} for i in range(80)]
    rows_164 = [{"time": now - timedelta(minutes=5 * (163 - i))} for i in range(164)]
    rows_165 = [{"time": now - timedelta(minutes=5 * (164 - i))} for i in range(165)]

    assert _cache_is_usable(rows_80, now_epoch=now.timestamp())
    assert not _cache_is_usable(rows_80, now_epoch=now.timestamp(), min_bars=165)
    assert not _cache_is_usable(rows_164, now_epoch=now.timestamp(), min_bars=165)
    assert _cache_is_usable(rows_165, now_epoch=now.timestamp(), min_bars=165)



def test_every_symbol_requires_full_engine_b_five_minute_context_after_backfill():
    from main import _history_supports_engine_context

    assert not _history_supports_engine_context(80)
    assert not _history_supports_engine_context(164)
    assert _history_supports_engine_context(165)
    assert _history_supports_engine_context(200)
    assert not _history_supports_engine_context(None)


def test_engine_b_history_requires_55_complete_15m_buckets_not_just_165_rows():
    import pandas as pd
    from main import _complete_15m_bucket_count, _history_supports_engine_context

    stamps = pd.date_range("2026-12-01 09:15", periods=165, freq="5min", tz="Asia/Kolkata")
    rows = [
        {"time": stamp, "open": 100.0, "high": 101.0, "low": 99.0,
         "close": 100.5, "volume": 1000.0}
        for stamp in stamps
    ]
    assert _complete_15m_bucket_count(rows) == 55
    assert _history_supports_engine_context(len(rows), _complete_15m_bucket_count(rows))

    # Removing one 5m bar makes its 15m bucket incomplete. A raw row-count
    # threshold alone must not allow Engine B to start with this history.
    gapped = rows[1:]
    assert len(gapped) == 164
    assert _complete_15m_bucket_count(gapped) == 54
    assert not _history_supports_engine_context(len(gapped), _complete_15m_bucket_count(gapped))
