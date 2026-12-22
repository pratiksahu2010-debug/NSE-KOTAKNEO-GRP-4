import hashlib
import logging
import os
import random
import secrets
import signal
import threading
import time as time_module
from datetime import datetime, time, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify, redirect, request, make_response

from bot.config import Settings
from bot.database import Store
from bot.runtime import runtime_snapshot, update_runtime
from bot.market import in_session, _holiday_set
from bot.ratelimit import classify, find_rate_limit

app = Flask(__name__)
IST = ZoneInfo("Asia/Kolkata")
log = logging.getLogger("nse-fno.web")

# Render Free has no always-on background-worker entitlement. Run the scanner
# as a daemon thread inside this single Gunicorn web process instead.
_scanner_lock = threading.Lock()
_scanner_started = False
_scanner_thread = None
_scanner_stop_event = threading.Event()
_store_init_lock = threading.Lock()
_store_initialized = False

# One threshold for every endpoint. The lease keeper heartbeats every 15s.
HEARTBEAT_MAX_AGE_SECONDS = 60
TICK_MAX_AGE_SECONDS = 120
EXPECTED_EXITS = {"session_closed", "token_expired", "token_changed"}


def _diagnostics_authorized():
    """Fail closed for detailed operational endpoints unless a bearer token is configured."""
    expected = os.getenv("DIAGNOSTICS_TOKEN", "").strip()
    if not expected:
        return False, (jsonify({"error": "diagnostics_auth_not_configured"}), 503)
    supplied = request.headers.get("Authorization", "")
    scheme, _, token = supplied.partition(" ")
    if scheme.lower() != "bearer" or not token or not secrets.compare_digest(token, expected):
        return False, (jsonify({"error": "unauthorized"}), 401)
    return True, None


def _require_diagnostics_auth():
    ok, response = _diagnostics_authorized()
    return None if ok else response


def _scanner_retry_delay(exc, failure_streak):
    delay = min(900, 60 * (2 ** min(max(int(failure_streak) - 1, 0), 4)))
    rate_limited = find_rate_limit(exc) is not None or classify(message=str(exc)) is not None
    return max(300, delay) if rate_limited else delay


def _retry_plan(exc, failure_streak, rng=random.random):
    """Return (delay_seconds, state, rate_limit_info) for a failed scanner run."""
    limited = find_rate_limit(exc)
    if limited is not None:
        # Wait out the recorded window, plus jitter. Never wake up inside it.
        delay = max(60.0, limited.remaining) + 30 * rng()
        return delay, "rate_limited", {"endpoint": limited.endpoint, "code": limited.code}
    return _scanner_retry_delay(exc, failure_streak) * (1 + 0.2 * rng()), "backoff", None


def _scanner_cycle(failure_streak, sleep=time_module.sleep):
    """Run the scanner once and sleep as appropriate. Returns the new failure streak."""
    update_runtime(state="starting", startup_stage="scanner_starting", lease_active=False,
                   feed_connected=False, feed_healthy=False, subscription_status=None,
                   first_tick_count=0, retry_in_seconds=None, next_retry_at=None,
                   backfill_state="not_started", backfill_total=0, backfill_completed=0,
                   backfill_valid=0, backfill_failed=0, backfill_started_at=None,
                   backfill_last_progress_at=None)
    try:
        import asyncio
        from main import run as scanner_run
        reason = asyncio.run(scanner_run(stop_event=_scanner_stop_event))
        if reason == "process_shutdown" or _scanner_stop_event.is_set():
            log.info("Scanner cycle stopped for graceful process shutdown")
            return failure_streak
        if reason in EXPECTED_EXITS:
            log.info("Scanner cycle ended (%s); starting the next cycle shortly", reason)
            update_runtime(last_error_type=None, rate_limit=None)
            sleep(15)
            return 0
        log.error("Scanner exited unexpectedly; retrying in 60 seconds")
        delay, state, info, error_type = 60, "backoff", None, None
        failure_streak = 0
    except Exception as exc:
        failure_streak += 1
        log.exception("Scanner process failed")
        delay, state, info = _retry_plan(exc, failure_streak)
        error_type = type(exc).__name__
    next_retry = datetime.now(IST) + timedelta(seconds=delay)
    log.warning("Scanner retry scheduled state=%s retry_delay=%.0fs next_retry_at=%s consecutive_failures=%d rate_limit=%s",
                state, delay, next_retry.isoformat(timespec="seconds"), failure_streak, info)
    update_runtime(state=state, startup_stage=state, backfill_state="failed",
                   lease_active=False, feed_connected=False, feed_healthy=False,
                   last_error_type=error_type, retry_in_seconds=round(delay),
                   next_retry_at=next_retry.isoformat(timespec="seconds"), rate_limit=info)
    sleep(delay)
    return failure_streak


def _scanner_runner():
    failure_streak = 0
    while not _scanner_stop_event.is_set():
        failure_streak = _scanner_cycle(failure_streak, sleep=_scanner_stop_event.wait)
    log.info("Embedded scanner runner exited after shutdown request")


def _request_scanner_shutdown(signum=None, frame=None):
    """Ask the scanner coroutine to stop, release its DB lease, and close its feed."""
    if not _scanner_stop_event.is_set():
        log.warning("Received process shutdown signal=%s; requesting scanner cleanup", signum)
        _scanner_stop_event.set()
    thread = _scanner_thread
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        # Gunicorn's graceful_timeout is configured to 30s. Leave time for the
        # feed's bounded 15s join and the owner-fenced PostgreSQL lease release.
        thread.join(timeout=22)
        if thread.is_alive():
            log.error("Scanner did not finish graceful shutdown within 22s; lease will expire by TTL")
        else:
            log.info("Scanner completed graceful shutdown and released its lease")


def _chained_shutdown_handler(previous_handler, shutdown=_request_scanner_shutdown):
    """Run scanner cleanup, then preserve Gunicorn's original worker signal behavior."""
    def handler(signum, frame):
        shutdown(signum, frame)
        if callable(previous_handler):
            previous_handler(signum, frame)
            return
        if previous_handler == signal.SIG_IGN:
            return
        # Preserve the operating system's default termination after bounded cleanup.
        signal.signal(signum, previous_handler)
        os.kill(os.getpid(), signum)
    return handler


# Gunicorn installs its worker signal handlers before importing app:app. Keep
# those handlers: replacing them outright can leave the worker alive after the
# scanner thread has been asked to stop, preventing clean lease handoff.
for _shutdown_signal in (signal.SIGTERM, signal.SIGINT):
    try:
        _previous_handler = signal.getsignal(_shutdown_signal)
        if _previous_handler is not _request_scanner_shutdown:
            signal.signal(_shutdown_signal, _chained_shutdown_handler(_previous_handler))
    except (ValueError, OSError):
        # Importing under a non-main thread (e.g. a test runner) is harmless.
        pass


def _ensure_scanner_started():
    global _scanner_started, _scanner_thread
    with _scanner_lock:
        if _scanner_thread is not None and _scanner_thread.is_alive():
            return
        _scanner_started = True
        _scanner_thread = threading.Thread(
            target=_scanner_runner,
            name="dhan-market-scanner",
            daemon=True,
        )
        _scanner_thread.start()
        log.info("Started embedded scanner thread in the Render web process")


@app.before_request
def start_embedded_scanner():
    # The first health/login/status request after a cold start also wakes scanner.
    _ensure_scanner_started()


def _store():
    global _store_initialized
    cfg = Settings.from_env()
    if not cfg.database_url:
        raise RuntimeError("DATABASE_URL is required")
    store = Store(cfg.database_url)
    try:
        if not _store_initialized:
            with _store_init_lock:
                if not _store_initialized:
                    store.initialize()
                    _store_initialized = True
        return store
    except Exception:
        store.close()
        raise


@app.get("/")
def index():
    return jsonify({
        "service": "NSE F&O Kotak Neo liquidity signal bot",
        "mode": "signal-only",
        "scanner_mode": "embedded_web_process",
        "login": "/login",
        "auth_status": "/auth/status",
    })


@app.get("/ping")
def ping():
    # Empty response for an external uptime monitor; the before_request hook
    # also starts the embedded scanner after a cold start.
    return "", 204


def _scanner_health():
    state = runtime_snapshot()
    thread_alive = bool(_scanner_thread is not None and _scanner_thread.is_alive())
    now = datetime.now(IST)
    def age_seconds(value):
        if not value:
            return None
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return max(0.0, (datetime.now(stamp.tzinfo) - stamp).total_seconds())
        except (TypeError, ValueError):
            return None
    heartbeat_age = age_seconds(state.get("last_heartbeat_at"))
    tick_age = age_seconds(state.get("last_tick_at"))
    # A subscription acknowledgement is not proof of live market data.
    first_tick_received = int(state.get("first_tick_count") or 0) > 0 or state.get("subscription_status") == "first_tick_received"
    subscription_confirmed = first_tick_received
    expected_symbols = max(0, int(state.get("symbols") or 0))
    symbols_seen = max(0, int(state.get("symbols_seen") or 0))
    symbol_coverage_status = (
        "unknown" if expected_symbols == 0 else
        "none" if symbols_seen == 0 else
        "complete" if symbols_seen >= expected_symbols else
        "partial"
    )
    ready = bool(
        thread_alive and state.get("state") == "scanning"
        and heartbeat_age is not None and heartbeat_age <= HEARTBEAT_MAX_AGE_SECONDS
        and tick_age is not None and tick_age <= TICK_MAX_AGE_SECONDS
        and state.get("feed_connected") and subscription_confirmed
        and state.get("feed_healthy") is True
        and int((state.get("feed") or {}).get("dropped_ticks", 0) or 0) == 0
    )
    return {
        "scanner_state": state.get("state"),
        "startup_stage": state.get("startup_stage"),
        "backfill": {
            "state": state.get("backfill_state", "not_started"),
            "total": int(state.get("backfill_total") or 0),
            "completed": int(state.get("backfill_completed") or 0),
            "valid": int(state.get("backfill_valid") or 0),
            "failed": int(state.get("backfill_failed") or 0),
            "started_at": state.get("backfill_started_at"),
            "last_progress_at": state.get("backfill_last_progress_at"),
        },
        "scanner_thread_alive": thread_alive,
        "scanner_ready": ready,
        "feed_subscription_confirmed": subscription_confirmed,
        "first_tick_received": first_tick_received,
        "last_heartbeat_age_seconds": round(heartbeat_age, 1) if heartbeat_age is not None else None,
        "last_tick_age_seconds": round(tick_age, 1) if tick_age is not None else None,
        "tick_count": state.get("tick_count", 0),
        "symbols": expected_symbols,
        "symbols_seen": symbols_seen,
        "symbol_coverage_status": symbol_coverage_status,
        "symbol_coverage_percent": round(100 * symbols_seen / expected_symbols, 1) if expected_symbols else None,
        "symbols_missing_count": len(state.get("symbols_missing", []) or []),
        "symbols_missing": state.get("symbols_missing", []),
        "symbol_tick_counts": state.get("symbol_tick_counts", {}),
        "symbol_last_tick_age_seconds": {
            symbol: round(max(0.0, time_module.time() - float(epoch)), 1)
            for symbol, epoch in (state.get("symbol_last_tick_epoch", {}) or {}).items()
        },
        "first_tick_count": state.get("first_tick_count", 0),
        "subscription_status": state.get("subscription_status", state.get("subscription_ack_status")),
        "subscription_ack_count": state.get("subscription_ack_count", 0),
        "subscription_ack_status": state.get("subscription_ack_status"),
        "subscription_ack_missing": state.get("subscription_ack_missing", []),
        "subscription_ack_expected": state.get("subscription_ack_expected", expected_symbols),
        "lease_active": state.get("lease_active", False),
        "feed_connected": state.get("feed_connected", False),
        "last_error_type": state.get("last_error_type"),
        "retry_in_seconds": state.get("retry_in_seconds"),
        "next_retry_at": state.get("next_retry_at"),
        "rate_limit": state.get("rate_limit"),
        "universe": state.get("universe"),
        "feed": state.get("feed") or {},
        "feed_healthy": bool(state.get("feed_healthy")),
        "candles": state.get("candles") or {},
        "strategy": state.get("strategy") or {},
        "telegram": state.get("telegram") or {},
        "render_free_limitation": "scanner stops when the free web service sleeps",
    }


def _market_clock(now=None):
    now = now or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    now = now.astimezone(IST)
    if now.weekday() >= 5:
        reason = "weekend"
    elif now.date() in _holiday_set():
        reason = "nse_holiday"
    elif now.time() < time(9, 15):
        reason = "pre_market"
    elif now.time() > time(15, 30):
        reason = "post_market"
    else:
        reason = "regular_session"
    return {
        "is_open": reason == "regular_session",
        "reason": reason,
        "timezone": "Asia/Kolkata",
        "local_time": now.isoformat(),
    }


def _health_diagnostics():
    cfg = Settings.from_env()
    scanner = _scanner_health()
    market = _market_clock()
    db_ok = False
    db_lease_active = False
    token_valid = False
    token_expires_at = None
    db_error = None
    outbox = None
    try:
        store = _store()
        try:
            with store.pool.connection() as connection:
                connection.execute("SELECT 1").fetchone()
            db_ok = True
            db_lease_active = store.scanner_lease_active()
            if hasattr(store, "outbox_summary"):
                outbox = store.outbox_summary()
            token_row = store.kotak_token_status()
            if token_row:
                token_expires_at = token_row[0].isoformat()
                token_valid = token_row[0] > datetime.now(token_row[0].tzinfo)
        finally:
            store.close()
    except Exception as exc:
        db_error = type(exc).__name__
        log.exception("Health database check failed")

    heartbeat_age = scanner.get("last_heartbeat_age_seconds")
    heartbeat_fresh = heartbeat_age is not None and heartbeat_age <= HEARTBEAT_MAX_AGE_SECONDS
    app_configured = bool(cfg.client_id and cfg.kotak_mobile_number and cfg.kotak_ucc and cfg.dhan_pin and cfg.dhan_totp_secret)
    thread_alive = scanner["scanner_thread_alive"]
    runtime_lease = bool(scanner["lease_active"])
    lease_ok = db_lease_active and runtime_lease
    state = scanner.get("scanner_state")
    if market["is_open"]:
        expected_state = "scanning"
    elif token_valid:
        expected_state = "waiting_for_session"
    else:
        expected_state = "waiting_for_auth"

    checks = {
        "database": {"ok": db_ok, "error_type": db_error},
        "kotak_app_configuration": {"ok": app_configured},
        "kotak_session": {
            "ok": token_valid,
            "status": "valid" if token_valid else "token_generation_pending",
            "expires_at": token_expires_at,
        },
        "scanner_thread": {"ok": thread_alive},
        "scanner_lease": {"ok": lease_ok, "database_active": db_lease_active,
                          "runtime_active": runtime_lease},
        "scanner_heartbeat": {"ok": heartbeat_fresh,
                              "age_seconds": heartbeat_age},
        "market_data_feed": {
            "required_now": market["is_open"],
            "ok": bool(scanner["feed_connected"]) if market["is_open"] else None,
            "status": ("connected" if scanner["feed_connected"] else "not_connected")
                      if market["is_open"] else "not_required_outside_market_hours",
            "symbol_coverage": scanner.get("symbol_coverage_status"),
            "symbols_seen": scanner.get("symbols_seen", 0),
            "symbols_expected": scanner.get("symbols", 0),
            "coverage_percent": scanner.get("symbol_coverage_percent"),
        },
        "first_tick_proof": {
            "required_now": market["is_open"],
            "ok": scanner.get("feed_subscription_confirmed", False) if market["is_open"] else None,
            "status": scanner.get("subscription_status"),
            "first_tick_count": scanner.get("first_tick_count", 0),
        },
    }

    components = _components(scanner, market, token_valid, token_expires_at,
                             thread_alive, db_lease_active, heartbeat_fresh, outbox, cfg)

    base_healthy = db_ok and app_configured and thread_alive and lease_ok and heartbeat_fresh
    if state == "rate_limited":
        health_status = "external_rate_limit"
        healthy = False
    elif not db_ok or not thread_alive or not lease_ok or not heartbeat_fresh:
        health_status = "degraded"
        healthy = False
    elif not app_configured:
        health_status = "configuration_error"
        healthy = False
    elif not market["is_open"] and state in {"waiting_for_session", "initializing", "building_universe"}:
        health_status = ("warming_up_outside_market_hours" if state != "waiting_for_session"
                         else "healthy_outside_market_hours") if token_valid else "kotak_auth_generation_pending"
        healthy = base_healthy
    elif not market["is_open"] and state == "waiting_for_auth" and not token_valid:
        health_status = "kotak_auth_generation_pending"
        healthy = base_healthy
    elif market["is_open"] and scanner["scanner_ready"]:
        if scanner.get("symbol_coverage_status") == "complete":
            health_status = "healthy_market_open"
        else:
            health_status = "degraded_market_open_partial_coverage"
        healthy = scanner.get("symbol_coverage_status") == "complete"
    elif market["is_open"]:
        health_status = "degraded_market_open"
        healthy = False
    else:
        health_status = "degraded_unexpected_scanner_state"
        healthy = False

    return {
        "status": health_status,
        "healthy": healthy,
        "market": market,
        "expected_scanner_state": expected_state,
        "actual_scanner_state": state,
        "checks": checks,
        "components": components,
        "database_configured": bool(cfg.database_url),
        "kotak_app_configured": app_configured,
        "database_lease_active": db_lease_active,
        "scanner_mode": "embedded_web_process",
        **scanner,
    }


def _components(scanner, market, token_valid, token_expires_at, thread_alive,
                db_lease_active, heartbeat_fresh, outbox, cfg):
    is_open = market["is_open"]
    ages = scanner.get("symbol_last_tick_age_seconds") or {}
    fresh = sum(1 for age in ages.values() if age <= TICK_MAX_AGE_SECONDS)
    universe = scanner.get("universe") or {}
    strategy = scanner.get("strategy") or {}
    totals = strategy.get("totals") or {}
    backfill = scanner.get("backfill") or {"state": "not_started", "total": 0,
                                           "completed": 0, "valid": 0, "failed": 0}
    telegram = scanner.get("telegram") or {}
    tick_age = scanner.get("last_tick_age_seconds")

    def live(value):
        return value if is_open else "not_required_outside_market_hours"

    if not getattr(cfg, "enable_telegram_alerts", False):
        telegram_state = "disabled (ENABLE_TELEGRAM_ALERTS is not true)"
    elif telegram.get("config_ok") is False:
        telegram_state = "misconfigured"
    elif telegram.get("last_delivery_error") or (outbox or {}).get("last_error"):
        telegram_state = "delivery_error"
    elif telegram.get("config_ok"):
        telegram_state = "ready"
    else:
        telegram_state = "unverified"

    return {
        "web_process": {"state": "up"},
        "scanner_thread": {"state": "alive" if thread_alive else "dead",
                           "scanner_state": scanner.get("scanner_state"),
                           "last_error_type": scanner.get("last_error_type"),
                           "next_retry_at": scanner.get("next_retry_at"),
                           "rate_limit": scanner.get("rate_limit")},
        "scanner_lease": {"state": ("held" if db_lease_active and scanner.get("lease_active") and heartbeat_fresh
                                    else "held_elsewhere_or_stale" if db_lease_active else "not_held"),
                          "heartbeat_age_seconds": scanner.get("last_heartbeat_age_seconds"),
                          "heartbeat_max_age_seconds": HEARTBEAT_MAX_AGE_SECONDS},
        "universe": {"state": "ready" if universe.get("total_count") == 100 else "not_ready", **universe},
        "kotak_token": {"state": "unexpired" if token_valid else "token_required_or_expired",
                        "expires_at": token_expires_at},
        "websocket": {"state": live("connected" if scanner.get("feed_connected") else "disconnected"),
                      "subscription_ack_status": scanner.get("subscription_ack_status"),
                      "subscription_ack_count": scanner.get("subscription_ack_count", 0),
                      "subscription_ack_expected": scanner.get("subscription_ack_expected", scanner.get("symbols", 0)),
                      "subscription_ack_missing": scanner.get("subscription_ack_missing", []),
                      **(scanner.get("feed") or {})},
        "first_tick_proof": {"state": live("received" if scanner.get("feed_subscription_confirmed") else "awaiting"),
                             "status": scanner.get("subscription_status"),
                             "first_tick_count": scanner.get("first_tick_count", 0)},
        "tick_reception": {"state": live("fresh" if tick_age is not None and tick_age <= TICK_MAX_AGE_SECONDS
                                         and scanner.get("feed_healthy") else "not_fresh"),
                           "last_tick_age_seconds": tick_age},
        "symbol_freshness": {
            "state": live(
                "all_fresh" if fresh >= int(scanner.get("symbols") or 100) else
                "partial" if fresh > 0 else "no_fresh_symbols"
            ),
            "fresh": fresh, "stale": max(0, len(ages) - fresh),
            "never_seen": scanner.get("symbols_missing_count", 0),
            "expected": scanner.get("symbols", 0),
            "coverage_status": scanner.get("symbol_coverage_status"),
            "coverage_percent": scanner.get("symbol_coverage_percent"),
            "max_age_seconds": TICK_MAX_AGE_SECONDS,
        },
        "historical_backfill": {
            **backfill,
            "progress_percent": round(100 * backfill.get("completed", 0) / backfill.get("total", 1), 1)
                if backfill.get("total", 0) else 0.0,
        },
        "completed_candles": {"state": "processing" if (scanner.get("candles") or {}).get("completed") else "none_yet",
                              **(scanner.get("candles") or {})},
        "strategy_evaluation": {"state": "evaluating" if (totals.get("engine_a_evaluations") or totals.get("engine_b_evaluations")) else "none_yet",
                                "engine_a": totals.get("engine_a_evaluations", 0),
                                "engine_b": totals.get("engine_b_evaluations", 0),
                                "last_evaluation_at": (strategy.get("last_seen") or {}).get("engine_a_evaluations")},
        "signal_rejections": {"counters": totals, "last_seen": strategy.get("last_seen") or {},
                              "recent": (strategy.get("recent_rejections") or [])[-10:]},
        "telegram": {"state": telegram_state, **telegram, "outbox": outbox},
    }


@app.get("/health")
def health():
    # Public, credential-free operational report for ChatGPT and uptime monitors.
    # Keep HTTP 200 so degraded-state JSON remains readable by automated diagnostics.
    report = _public_health_report(_health_diagnostics())
    response = jsonify(report)
    response.headers["Cache-Control"] = "no-store"
    return response, 200



def _public_health_report(full):
    """Allowlisted, credential-free operational summary for external diagnostics."""
    market = full.get("market") or {}
    checks = full.get("checks") or {}
    components = full.get("components") or {}
    issues = []

    def add_issue(code, severity, component, detail, action):
        issues.append({"code": code, "severity": severity, "component": component,
                       "detail": detail, "recommended_action": action})

    db = checks.get("database") or {}
    if db.get("ok") is False:
        add_issue("DATABASE_UNAVAILABLE", "critical", "database",
                  "Database connectivity check failed.",
                  "Check DATABASE_URL, database availability, connection limits, and recent database logs.")
    config = checks.get("kotak_app_configuration") or {}
    if config.get("ok") is False:
        add_issue("KOTAK_CONFIG_INCOMPLETE", "critical", "broker_auth",
                  "One or more required Kotak application settings are missing.",
                  "Verify required Kotak environment-variable names and non-empty values in Render; never expose their values.")
    session = checks.get("kotak_session") or {}
    if session.get("ok") is False and market.get("is_open"):
        add_issue("KOTAK_SESSION_INVALID", "critical", "broker_auth",
                  "Kotak session is not valid during market hours.",
                  "Refresh/login the Kotak session and inspect sanitized authentication logs.")
    if (checks.get("scanner_thread") or {}).get("ok") is False:
        add_issue("SCANNER_THREAD_DOWN", "critical", "scanner",
                  "Scanner worker thread is not alive.",
                  "Inspect scanner startup traceback and Render instance/restart events.")
    if (checks.get("scanner_lease") or {}).get("ok") is False:
        add_issue("SCANNER_LEASE_NOT_HELD", "critical", "scanner",
                  "Scanner lease is missing, stale, or held by another process.",
                  "Inspect PostgreSQL lease owner and heartbeat; ensure only one active scanner instance.")
    if (checks.get("scanner_heartbeat") or {}).get("ok") is False:
        add_issue("SCANNER_HEARTBEAT_STALE", "critical", "scanner",
                  "Scanner heartbeat is missing or older than its allowed threshold.",
                  "Inspect scanner loop, lease keeper, database latency, and process errors.")
    feed = checks.get("market_data_feed") or {}
    if feed.get("required_now") and feed.get("ok") is False:
        add_issue("MARKET_FEED_DISCONNECTED", "critical", "market_data",
                  "Market data feed is not connected during the NSE session.",
                  "Inspect Kotak WebSocket connection, authentication, reconnect and subscription-ack logs.")
    if market.get("is_open") and (components.get("tick_reception") or {}).get("state") == "not_fresh":
        add_issue("MARKET_TICKS_STALE", "critical", "market_data",
                  "No sufficiently fresh market tick is available.",
                  "Check last tick age, WebSocket callbacks, symbol mapping, and dropped-message counters.")
    universe = components.get("universe") or {}
    if universe.get("total_count") not in (None, 100):
        add_issue("UNIVERSE_COUNT_MISMATCH", "critical", "universe",
                  "Configured universe does not contain exactly 100 instruments.",
                  "Inspect fixed and dynamic universe construction; preserve the 60 + 40 target.")
    backfill_state = (components.get("historical_backfill") or {}).get("state")
    if (market.get("is_open") and backfill_state != "running"
            and (components.get("completed_candles") or {}).get("state") == "none_yet"):
        add_issue("NO_COMPLETED_CANDLES", "warning", "candles",
                  "No completed candles have been recorded yet.",
                  "Check tick timestamps, 5-minute candle rollover, history warm-up, and candle freshness checks.")
    telegram = components.get("telegram") or {}
    if telegram.get("state") in {"misconfigured", "delivery_error"}:
        add_issue("TELEGRAM_DELIVERY_PROBLEM", "warning", "telegram",
                  "Telegram configuration or delivery reports a problem.",
                  "Inspect Telegram configuration verification and outbox retry/error logs; do not send a synthetic alert.")
    strategy = components.get("strategy_evaluation") or {}
    if market.get("is_open") and not strategy.get("engine_a") and not strategy.get("engine_b"):
        add_issue("STRATEGY_NOT_EVALUATING", "warning", "strategy",
                  "Neither strategy engine has recorded an evaluation.",
                  "Check completed candle flow, warm-up requirements, entry cutoff, and strategy exception logs.")

    return {
        "schema_version": 1,
        "service": "nse-fno-dhan",
        "mode": "signal-only",
        "generated_at": market.get("local_time"),
        "status": full.get("status", "unknown"),
        "healthy": bool(full.get("healthy")),
        "market": {"is_open": bool(market.get("is_open")),
                   "session_state": market.get("reason"),
                   "timezone": market.get("timezone", "Asia/Kolkata")},
        "scanner": {
            "state": full.get("actual_scanner_state"),
            "startup_stage": full.get("startup_stage"),
            "historical_backfill": components.get("historical_backfill") or {},
            "thread_alive": full.get("scanner_thread_alive"),
            "ready": full.get("scanner_ready"),
            "heartbeat_age_seconds": full.get("last_heartbeat_age_seconds"),
            "last_tick_age_seconds": full.get("last_tick_age_seconds"),
            "symbols_expected": full.get("symbols"),
            "symbols_seen": full.get("symbols_seen"),
            "symbol_coverage": full.get("symbol_coverage_status"),
            "last_error_type": full.get("last_error_type"),
            "retry_in_seconds": full.get("retry_in_seconds"),
        },
        "checks": {
            name: {"ok": value.get("ok"), "status": value.get("status"),
                   "required_now": value.get("required_now"), "error_type": value.get("error_type")}
            for name, value in checks.items() if isinstance(value, dict)
        },
        "components": {
            name: {"state": value.get("state")}
            for name, value in components.items()
            if isinstance(value, dict) and name != "signal_rejections"
        },
        "diagnostics": {
            "database": {
                "configured": bool(full.get("database_configured")),
                "connected": (checks.get("database") or {}).get("ok"),
                "error_type": (checks.get("database") or {}).get("error_type"),
                "scanner_lease_active": full.get("database_lease_active"),
            },
            "broker": {
                "name": "Kotak Neo",
                "app_configured": full.get("kotak_app_configured"),
                "session": components.get("kotak_token") or {},
            },
            "websocket": {
                **(components.get("websocket") or {}),
                "connected": (checks.get("market_data_feed") or {}).get("ok"),
                "required_now": (checks.get("market_data_feed") or {}).get("required_now"),
                "first_tick": components.get("first_tick_proof") or {},
                "tick_reception": components.get("tick_reception") or {},
                "symbol_freshness": components.get("symbol_freshness") or {},
            },
            "instruments": components.get("universe") or {},
            "candles": components.get("completed_candles") or {},
            "historical_backfill": components.get("historical_backfill") or {},
            "engines": components.get("strategy_evaluation") or {},
            "rejections": {
                "counters": (components.get("signal_rejections") or {}).get("counters") or {},
                "last_seen": (components.get("signal_rejections") or {}).get("last_seen") or {},
                "recent_count": len((components.get("signal_rejections") or {}).get("recent") or []),
            },
            "telegram": {
                "state": (components.get("telegram") or {}).get("state"),
                "alerts_enabled": (components.get("telegram") or {}).get("alerts_enabled"),
                "config_ok": (components.get("telegram") or {}).get("config_ok"),
                "last_delivery_error_present": bool((components.get("telegram") or {}).get("last_delivery_error")
                    or ((components.get("telegram") or {}).get("outbox") or {}).get("last_error")),
                "outbox": {
                    key: value for key, value in ((components.get("telegram") or {}).get("outbox") or {}).items()
                    if key in {"pending", "processing", "sent", "failed", "last_signal_persisted_at",
                               "last_sent_at", "last_telegram_message_id", "last_error"}
                    and key != "last_error"
                },
            },
            "runtime": {
                "scanner_mode": full.get("scanner_mode"),
                "expected_scanner_state": full.get("expected_scanner_state"),
                "actual_scanner_state": full.get("actual_scanner_state"),
                "startup_stage": full.get("startup_stage"),
                "retry_in_seconds": full.get("retry_in_seconds"),
                "next_retry_at": full.get("next_retry_at"),
                "last_error_type": full.get("last_error_type"),
                "render_free_limitation": full.get("render_free_limitation"),
            },
        },
        "strategy": {"engine_a_evaluations": strategy.get("engine_a", 0),
                     "engine_b_evaluations": strategy.get("engine_b", 0)},
        "issues": issues,
        "issue_count": len(issues),
        "endpoints": {
            "health": "/health",
            "public_report": "/health/report",
            "authenticated_status": "/status",
            "authenticated_diagnostics": "/diagnostics",
            "authenticated_readiness": "/ready",
            "authentication_status": "/auth/status",
        },
        "security": {
            "public_report": "allowlisted operational fields only",
            "secrets_exposed": False,
            "symbol_level_tick_maps_exposed": False,
            "signal_payloads_exposed": False,
            "authenticated_detail_required_for": ["/status", "/diagnostics", "/ready"],
        },
        "note": "This public report is intended for automated diagnostics. HTTP 200 means the report was served, not that the bot is healthy; inspect healthy, checks, diagnostics, and issues.",
    }


@app.get("/health/report")
def public_health_report():
    # Public output is allowlisted; raw exceptions, symbols, signal payloads and credentials stay private.
    report = _public_health_report(_health_diagnostics())
    response = jsonify(report)
    response.headers["Cache-Control"] = "no-store"
    return response, 200


@app.get("/status")
def status():
    denied = _require_diagnostics_auth()
    if denied:
        return denied
    full = _health_diagnostics()
    return jsonify({
        "status": full["status"], "healthy": full["healthy"], "market": full["market"],
        "scanner_ready": full["scanner_ready"],
        "components": {name: value.get("state", "see /diagnostics")
                       for name, value in full["components"].items() if name != "signal_rejections"},
    }), 200


@app.get("/diagnostics")
def diagnostics():
    denied = _require_diagnostics_auth()
    if denied:
        return denied
    full = _health_diagnostics()
    strategy = full.get("strategy") or {}
    return jsonify({
        "status": full["status"], "healthy": full["healthy"], "market": full["market"],
        "components": full["components"],
        "symbols_missing": full.get("symbols_missing", []),
        "symbol_last_tick_age_seconds": full.get("symbol_last_tick_age_seconds", {}),
        "symbol_tick_counts": full.get("symbol_tick_counts", {}),
        "recent_rejections": strategy.get("recent_rejections", []),
    }), 200


def _production_acceptance(full):
    """Evaluate explicit production gates from one sanitized diagnostics snapshot."""
    checks = full.get("checks") or {}
    components = full.get("components") or {}
    market = full.get("market") or {}
    strategy = components.get("strategy_evaluation") or {}
    candles = components.get("completed_candles") or {}
    telegram = components.get("telegram") or {}
    outbox = telegram.get("outbox") or {}
    feed = full.get("feed") or {}
    universe = components.get("universe") or {}
    market_open = bool(market.get("is_open"))

    def gate(passed, detail, required=True):
        return {"ok": bool(passed) if required else None,
                "status": ("pass" if passed else "fail") if required else "not_required",
                "detail": detail, "required_now": required}

    gates = {
        "database": gate((checks.get("database") or {}).get("ok") is True,
                         "PostgreSQL connectivity and schema access."),
        "kotak_configuration": gate((checks.get("kotak_app_configuration") or {}).get("ok") is True,
                         "Required Kotak application settings are present."),
        "kotak_session": gate((checks.get("kotak_session") or {}).get("ok") is True,
                         "Kotak session is valid.", required=market_open),
        "scanner_thread": gate((checks.get("scanner_thread") or {}).get("ok") is True,
                         "Scanner thread is alive."),
        "scanner_lease": gate((checks.get("scanner_lease") or {}).get("ok") is True,
                         "This process owns the active PostgreSQL scanner lease."),
        "scanner_heartbeat": gate((checks.get("scanner_heartbeat") or {}).get("ok") is True,
                         "Scanner heartbeat is within the configured freshness limit."),
        "websocket_connected": gate((checks.get("market_data_feed") or {}).get("ok") is True,
                         "Kotak WebSocket is connected.", required=market_open),
        "first_real_tick": gate((checks.get("first_tick_proof") or {}).get("ok") is True
                         and (checks.get("first_tick_proof") or {}).get("status") == "first_tick_received",
                         "At least one validated exchange tick was received.", required=market_open),
        "subscription_ack_complete": gate(
                         int(full.get("subscription_ack_count") or 0) >= int(full.get("subscription_ack_expected") or 0)
                         and int(full.get("subscription_ack_expected") or 0) == 100
                         and not (full.get("subscription_ack_missing") or []),
                         "Broker subscription acknowledgement covers all 100 configured instruments.",
                         required=market_open),
        "feed_integrity": gate(full.get("feed_healthy") is True
                         and int(feed.get("dropped_ticks", 0) or 0) == 0
                         and int(feed.get("stale_timestamp_count", 0) or 0) == 0
                         and int(feed.get("invalid_timestamp_count", 0) or 0) == 0,
                         "Feed health is true; no dropped, stale, or invalid timestamps.", required=market_open),
        "universe_100": gate(universe.get("total_count") == 100
                         and universe.get("fixed_count") == 60
                         and universe.get("dynamic_count") == 40,
                         "Exactly 60 fixed plus 40 dynamic instruments.", required=market_open),
        "completed_candles": gate(int(candles.get("completed") or 0) > 0,
                         "At least one completed 5-minute candle has been processed.", required=market_open),
        "engine_a_evaluated": gate(int(strategy.get("engine_a") or 0) > 0,
                         "Engine A has evaluated completed candles.", required=market_open),
        "engine_b_evaluated": gate(int(strategy.get("engine_b") or 0) > 0,
                         "Engine B has evaluated completed candles.", required=market_open),
        "telegram_enabled_and_verified": gate(telegram.get("alerts_enabled") is True
                         and telegram.get("config_ok") is True,
                         "Telegram alerts are enabled and getMe/getChat verification passed.", required=market_open),
        "real_signal_persisted": gate(bool(outbox.get("last_signal_persisted_at")),
                         "At least one genuine qualified signal was persisted.", required=market_open),
        "real_telegram_delivery": gate(bool(outbox.get("last_sent_at")
                         and outbox.get("last_telegram_message_id"))
                         and not telegram.get("last_delivery_error")
                         and not outbox.get("last_error"),
                         "A genuine outbox message was delivered and acknowledged by Telegram.",
                         required=market_open),
    }
    failed = [name for name, item in gates.items()
              if item["required_now"] and not item["ok"]]
    return {
        "complete": bool(market_open and not failed),
        "operationally_ready": not failed,
        "market_gates_deferred": not market_open,
        "market_open": market_open,
        "gates": gates,
        "failed_gates": failed,
        "note": ("Live-market gates are deferred until NSE market hours."
                 if not market_open else
                 "A real qualified signal is required to prove persistence and Telegram delivery; no synthetic signal is generated."),
    }


@app.get("/ready")
def ready():
    denied = _require_diagnostics_auth()
    if denied:
        return denied
    try:
        full = _health_diagnostics()
        acceptance = _production_acceptance(full)
        ready_now = bool(full.get("healthy") and acceptance["complete"])
        response = {
            "ready": ready_now,
            "production_acceptance": acceptance,
            "status": full.get("status"),
            "market": full.get("market"),
            "scanner_ready": full.get("scanner_ready"),
            "components": {name: value.get("state", "see /diagnostics")
                           for name, value in (full.get("components") or {}).items()
                           if name != "signal_rejections"},
        }
        return jsonify(response), (200 if ready_now else 503)
    except Exception:
        log.exception("Readiness check failed")
        return jsonify({"ready": False, "error": "Readiness diagnostics unavailable"}), 503


@app.get("/login")
def login():
    cfg = Settings.from_env()
    configured = bool(cfg.client_id and cfg.kotak_mobile_number and cfg.kotak_ucc
                      and cfg.dhan_pin and cfg.dhan_totp_secret)
    return jsonify({
        "broker": "Kotak Neo",
        "authentication": "automatic_totp_mpin",
        "configured": configured,
        "message": (
            "Kotak Neo session generation is automatic using the registered TOTP seed and MPIN. "
            "Configure KOTAK_CONSUMER_KEY, KOTAK_MOBILE_NUMBER, KOTAK_UCC, KOTAK_MPIN and "
            "KOTAK_TOTP_SECRET in Render."
            if configured else
            "Configure the five KOTAK_* credentials in Render. Do not send secrets in chat."
        ),
        "orders_enabled": False,
    }), (200 if configured else 503)


@app.get("/auth/status")
def auth_status():
    cfg = Settings.from_env()
    configured = bool(cfg.client_id and cfg.kotak_mobile_number and cfg.kotak_ucc
                      and cfg.dhan_pin and cfg.dhan_totp_secret)
    try:
        store = _store()
        try:
            row = store.kotak_token_status()
        finally:
            store.close()
        if not row:
            return jsonify({
                "authenticated": False, "broker": "Kotak Neo",
                "totp_auth_configured": configured,
                "message": "No Kotak Neo session is stored yet; scanner will authenticate automatically.",
            })
        return jsonify({
            "authenticated": True, "broker": "Kotak Neo",
            "expires_at": row[0].isoformat(), "updated_at": row[1].isoformat(),
            "totp_auth_configured": configured,
        })
    except Exception:
        app.logger.exception("Kotak Neo auth status check failed")
        return jsonify({"authenticated": False, "error": "Database unavailable"}), 503
