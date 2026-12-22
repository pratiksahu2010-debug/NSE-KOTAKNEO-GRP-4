from app import app


def client(monkeypatch):
    monkeypatch.setattr("app._ensure_scanner_started", lambda: None)
    return app.test_client()


def test_ping_remains_empty_204(monkeypatch):
    response = client(monkeypatch).get("/ping")
    assert response.status_code == 204
    assert response.data == b""


def test_health_is_public_operational_report(monkeypatch):
    monkeypatch.setattr("app._health_diagnostics", lambda: {
        "status": "healthy_market_open", "healthy": True,
        "market": {"is_open": True, "reason": "regular_session",
                   "timezone": "Asia/Kolkata", "local_time": "2026-12-22T10:00:00+05:30"},
        "checks": {
            "database": {"ok": True},
            "kotak_app_configuration": {"ok": True},
            "kotak_session": {"ok": True},
            "scanner_thread": {"ok": True},
            "scanner_lease": {"ok": True},
            "scanner_heartbeat": {"ok": True},
            "market_data_feed": {"ok": True, "required_now": True},
        },
        "components": {
            "universe": {"state": "ready", "total_count": 100, "fixed_count": 60, "dynamic_count": 40},
            "websocket": {"state": "connected", "subscription_ack_count": 100,
                          "subscription_ack_expected": 100},
            "first_tick_proof": {"state": "received", "first_tick_count": 1},
            "tick_reception": {"state": "fresh", "last_tick_age_seconds": 1},
            "symbol_freshness": {"state": "all_fresh", "fresh": 100, "stale": 0, "expected": 100},
            "completed_candles": {"state": "processing", "completed": 100, "timeframe": "5m"},
            "strategy_evaluation": {"state": "evaluating", "engine_a": 10, "engine_b": 10},
            "signal_rejections": {"counters": {}, "last_seen": {}, "recent": []},
            "telegram": {"state": "ready", "alerts_enabled": True, "config_ok": True,
                         "last_delivery_error": None,
                         "outbox": {"pending": 0, "sent": 2, "last_error": None}},
        },
        "actual_scanner_state": "scanning", "scanner_thread_alive": True,
        "scanner_ready": True, "last_heartbeat_age_seconds": 2,
        "last_tick_age_seconds": 1, "symbols": 100, "symbols_seen": 100,
        "symbol_coverage_status": "complete", "last_error_type": None,
        "retry_in_seconds": None, "next_retry_at": None,
        "database_configured": True, "database_lease_active": True,
        "kotak_app_configured": True, "subscription_ack_count": 100,
        "subscription_ack_expected": 100, "subscription_ack_missing": [],
        "feed_healthy": True, "feed": {"dropped_ticks": 0},
        "strategy": {"engine_a": 10, "engine_b": 10},
    })
    response = client(monkeypatch).get("/health")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["service"] == "nse-fno-dhan"
    assert payload["mode"] == "signal-only"
    assert payload["healthy"] is True
    assert payload["diagnostics"]["websocket"]["subscription_ack_count"] == 100
    assert payload["diagnostics"]["instruments"]["total_count"] == 100
    assert payload["diagnostics"]["candles"]["completed"] == 100
    assert payload["diagnostics"]["engines"]["engine_a"] == 10
    assert payload["diagnostics"]["engines"]["engine_b"] == 10
    assert payload["diagnostics"]["telegram"]["outbox"]["pending"] == 0
    assert response.headers["Cache-Control"] == "no-store"


def test_detailed_endpoints_fail_closed_when_token_missing(monkeypatch):
    monkeypatch.delenv("DIAGNOSTICS_TOKEN", raising=False)
    test_client = client(monkeypatch)
    for path in ("/status", "/diagnostics", "/ready"):
        response = test_client.get(path)
        assert response.status_code == 503
        assert response.get_json()["error"] == "diagnostics_auth_not_configured"


def test_detailed_endpoints_reject_invalid_bearer_token(monkeypatch):
    monkeypatch.setenv("DIAGNOSTICS_TOKEN", "expected-test-token")
    response = client(monkeypatch).get("/diagnostics", headers={"Authorization": "Bearer wrong"})
    assert response.status_code == 401
    assert response.get_json()["error"] == "unauthorized"


def test_detailed_endpoint_accepts_valid_bearer_token(monkeypatch):
    monkeypatch.setenv("DIAGNOSTICS_TOKEN", "expected-test-token")
    monkeypatch.setattr("app._health_diagnostics", lambda: {
        "status": "degraded", "healthy": False, "market": {}, "components": {},
        "scanner_ready": False,
    })
    response = client(monkeypatch).get("/status", headers={"Authorization": "Bearer expected-test-token"})
    assert response.status_code == 200
    assert response.get_json()["status"] == "degraded"


def test_public_health_report_is_actionable_but_does_not_expose_secrets(monkeypatch):
    monkeypatch.setattr("app._health_diagnostics", lambda: {
        "status": "degraded", "healthy": False,
        "market": {"is_open": True, "reason": "regular_session",
                   "timezone": "Asia/Kolkata", "local_time": "2026-12-21T10:00:00+05:30"},
        "checks": {
            "database": {"ok": True},
            "kotak_app_configuration": {"ok": True},
            "kotak_session": {"ok": True},
            "scanner_thread": {"ok": True},
            "scanner_lease": {"ok": True},
            "scanner_heartbeat": {"ok": False, "age_seconds": 99},
            "market_data_feed": {"required_now": True, "ok": False},
        },
        "components": {
            "universe": {"state": "ready", "total_count": 100},
            "tick_reception": {"state": "not_fresh"},
            "completed_candles": {"state": "none_yet"},
            "strategy_evaluation": {"state": "none_yet", "engine_a": 0, "engine_b": 0},
            "telegram": {"state": "ready", "bot_token": "DO_NOT_EXPOSE"},
            "signal_rejections": {"recent": [{"symbol": "PRIVATE_SYMBOL"}]},
        },
        "actual_scanner_state": "backoff", "scanner_thread_alive": True,
        "scanner_ready": False, "last_heartbeat_age_seconds": 99,
        "last_tick_age_seconds": 180, "symbols": 100, "symbols_seen": 95,
        "symbol_coverage_status": "partial", "last_error_type": "RuntimeError",
        "retry_in_seconds": 60, "strategy": {"engine_a": 0, "engine_b": 0},
    })
    response = client(monkeypatch).get("/health/report")
    assert response.status_code == 200
    payload = response.get_json()
    codes = {item["code"] for item in payload["issues"]}
    assert "SCANNER_HEARTBEAT_STALE" in codes
    assert "MARKET_FEED_DISCONNECTED" in codes
    assert "MARKET_TICKS_STALE" in codes
    serialized = response.get_data(as_text=True)
    assert "DO_NOT_EXPOSE" not in serialized
    assert "PRIVATE_SYMBOL" not in serialized
    assert "signal_rejections" not in payload["components"]


def test_public_health_report_can_be_read_without_diagnostics_token(monkeypatch):
    monkeypatch.delenv("DIAGNOSTICS_TOKEN", raising=False)
    monkeypatch.setattr("app._health_diagnostics", lambda: {
        "status": "healthy_outside_market_hours", "healthy": True,
        "market": {"is_open": False, "reason": "weekend", "timezone": "Asia/Kolkata"},
        "checks": {}, "components": {}, "strategy": {},
    })
    response = client(monkeypatch).get("/health/report")
    assert response.status_code == 200
    assert response.get_json()["issues"] == []
