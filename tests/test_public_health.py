from app import app, _public_health_report


def _report_snapshot():
    return {
        "status": "healthy_market_open",
        "healthy": True,
        "market": {
            "is_open": True,
            "reason": "regular_session",
            "timezone": "Asia/Kolkata",
            "local_time": "2026-12-22T10:00:00+05:30",
        },
        "actual_scanner_state": "scanning",
        "expected_scanner_state": "scanning",
        "scanner_thread_alive": True,
        "scanner_ready": True,
        "last_heartbeat_age_seconds": 2.0,
        "last_tick_age_seconds": 1.0,
        "symbols": 100,
        "symbols_seen": 100,
        "symbol_coverage_status": "complete",
        "last_error_type": None,
        "retry_in_seconds": None,
        "next_retry_at": None,
        "render_free_limitation": "scanner stops when the free web service sleeps",
        "scanner_mode": "embedded_web_process",
        "database_configured": True,
        "database_lease_active": True,
        "kotak_app_configured": True,
        "checks": {
            "database": {"ok": True, "error_type": None},
            "kotak_app_configuration": {"ok": True},
            "kotak_session": {"ok": True, "status": "valid"},
            "scanner_thread": {"ok": True},
            "scanner_lease": {"ok": True},
            "scanner_heartbeat": {"ok": True},
            "market_data_feed": {"ok": True, "required_now": True},
        },
        "components": {
            "universe": {"state": "ready", "total_count": 100, "fixed_count": 60, "dynamic_count": 40},
            "kotak_token": {"state": "unexpired"},
            "websocket": {"state": "connected", "subscription_ack_count": 100,
                          "subscription_ack_expected": 100, "dropped_ticks": 0},
            "first_tick_proof": {"state": "received", "first_tick_count": 1},
            "tick_reception": {"state": "fresh", "last_tick_age_seconds": 1.0},
            "symbol_freshness": {"state": "all_fresh", "fresh": 100, "stale": 0, "expected": 100},
            "historical_backfill": {"state": "complete", "total": 100, "completed": 100,
                                    "valid": 100, "failed": 0, "progress_percent": 100.0},
            "completed_candles": {"state": "processing", "completed": 100, "timeframe": "5m"},
            "strategy_evaluation": {"state": "evaluating", "engine_a": 100, "engine_b": 100},
            "signal_rejections": {"counters": {"engine_a_reject_risk": 2}, "last_seen": {}, "recent": []},
            "telegram": {"state": "ready", "alerts_enabled": True, "config_ok": True,
                         "last_delivery_error": None,
                         "outbox": {"pending": 0, "sent": 2, "last_error": None,
                                    "last_sent_at": "2026-12-22T10:00:00+05:30"}},
        },
    }


def test_health_is_public_and_returns_operational_diagnostics(monkeypatch):
    monkeypatch.setattr("app._health_diagnostics", _report_snapshot)
    response = app.test_client().get("/health")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["service"] == "nse-fno-dhan"
    assert payload["mode"] == "signal-only"
    assert payload["healthy"] is True
    assert payload["diagnostics"]["websocket"]["subscription_ack_count"] == 100
    assert payload["diagnostics"]["instruments"]["total_count"] == 100
    assert payload["diagnostics"]["candles"]["completed"] == 100
    assert payload["diagnostics"]["historical_backfill"]["progress_percent"] == 100.0
    assert payload["diagnostics"]["engines"]["engine_a"] == 100
    assert payload["diagnostics"]["engines"]["engine_b"] == 100
    assert payload["diagnostics"]["telegram"]["outbox"]["pending"] == 0
    assert response.headers["Cache-Control"] == "no-store"


def test_public_health_does_not_expose_secrets_or_raw_symbol_maps(monkeypatch):
    snapshot = _report_snapshot()
    snapshot["components"]["telegram"]["outbox"]["last_error"] = "secret-like internal exception"
    snapshot["components"]["telegram"]["outbox"]["last_telegram_message_id"] = 123
    monkeypatch.setattr("app._health_diagnostics", lambda: snapshot)
    payload = app.test_client().get("/health").get_json()
    rendered = str(payload)
    assert "secret-like internal exception" not in rendered
    assert "symbol_tick_counts" not in rendered
    assert payload["security"]["secrets_exposed"] is False
    assert payload["diagnostics"]["telegram"]["last_delivery_error_present"] is True


def test_public_health_report_remains_available_without_diagnostics_token(monkeypatch):
    monkeypatch.delenv("DIAGNOSTICS_TOKEN", raising=False)
    monkeypatch.setattr("app._health_diagnostics", _report_snapshot)
    response = app.test_client().get("/health")
    assert response.status_code == 200


def test_in_progress_backfill_is_reported_without_false_no_candles_issue():
    full = _report_snapshot()
    full["components"]["completed_candles"] = {"state": "none_yet", "completed": 0}
    full["components"]["historical_backfill"] = {
        "state": "running", "total": 100, "completed": 10,
        "valid": 10, "failed": 0, "progress_percent": 10.0,
    }

    report = _public_health_report(full)

    assert report["diagnostics"]["historical_backfill"]["state"] == "running"
    assert report["diagnostics"]["historical_backfill"]["completed"] == 10
    assert "NO_COMPLETED_CANDLES" not in {issue["code"] for issue in report["issues"]}
