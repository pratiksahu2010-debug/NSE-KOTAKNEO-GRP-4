import asyncio
import copy
import logging
import math
import os
import time
import uuid
from datetime import datetime, timedelta, time as dt_time
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from bot.config import Settings
from bot.candles import CandleBuilder
from bot.database import Store
from bot.telegram import Telegram
from bot.kotak_feed import KotakFeed
from bot.levels import previous_session_levels, previous_week_levels
from bot.market import in_session, entry_cutoff_passed, is_market_day
from bot.risk import build_plan
from bot.scoring import minimum_engine_score
from bot.runtime import update_runtime
from bot.diagnostics import SignalDiagnostics
from bot.ratelimit import backoff_delay, classify, find_rate_limit, gate, is_auth_error, RateLimitedError

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("nse-fno")
IST = ZoneInfo("Asia/Kolkata")


def _cache_is_usable(cached_rows, now_epoch=None, max_age_hours=336, min_bars=80):
    """Accept a retained multi-session cache; live-feed/candle gates still prove freshness.

    Wall-clock 96h expiry caused needless full refetches over long weekends/holidays.
    The DB query already bounds retention to max_age_hours; reject empty, short,
    malformed, or future-dated tails here. A later per-symbol candle/level check
    remains mandatory before the universe can enter scanning.
    """
    if len(cached_rows or []) < max(80, int(min_bars)):
        return False
    try:
        latest = cached_rows[-1]["time"]
        latest_epoch = latest.timestamp() if hasattr(latest, "timestamp") else float(latest)
        current = time.time() if now_epoch is None else float(now_epoch)
        age = current - latest_epoch
        return -30 <= age <= float(max_age_hours) * 3600
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        return False


def _cache_is_complete(cached_rows, now=None):
    """True only if the cache has no hole that would distort levels or indicators.

    Requires all 75 five-minute bars (09:15-15:25) of the previous trading day and
    every completed bar of today. Anything less is refetched from the broker.
    """
    now = (now or datetime.now(IST)).astimezone(IST)
    try:
        stamps = set()
        for row in cached_rows or []:
            stamp = row["time"]
            if not isinstance(stamp, datetime):
                stamp = datetime.fromtimestamp(float(stamp), IST)
            stamps.add(stamp.replace(tzinfo=IST) if stamp.tzinfo is None else stamp.astimezone(IST))
    except (KeyError, TypeError, ValueError, OverflowError):
        return False

    def session(day, until=None):
        bar = datetime.combine(day, dt_time(9, 15), IST)
        close = datetime.combine(day, dt_time(15, 30), IST)
        while bar < close and (until is None or bar + timedelta(minutes=5) <= until):
            yield bar
            bar += timedelta(minutes=5)

    previous = now.date() - timedelta(days=1)
    for _ in range(14):
        if is_market_day(datetime.combine(previous, dt_time(12), IST)):
            break
        previous -= timedelta(days=1)
    required = set(session(previous))
    if is_market_day(now):
        required.update(session(now.date(), until=now))
    return required <= stamps


def _history_supports_engine_context(completed_bars, complete_15m_buckets=None, min_bars=165):
    """Require both the minimum 5m row count and 55 genuinely complete 15m buckets."""
    try:
        enough_rows = int(completed_bars) >= max(165, int(min_bars))
        enough_context = (complete_15m_buckets is None
                          or int(complete_15m_buckets) >= 55)
        return enough_rows and enough_context
    except (TypeError, ValueError, OverflowError):
        return False


def _complete_15m_bucket_count(rows):
    """Count only 15-minute buckets containing all three completed 5-minute bars."""
    if not rows:
        return 0
    try:
        import pandas as pd
        frame = pd.DataFrame(rows).set_index("time").sort_index()
        if not isinstance(frame.index, pd.DatetimeIndex) or frame.empty:
            return 0
        grouped = frame["close"].resample(
            "15min", label="right", closed="left", origin="start_day", offset="15min"
        )
        return int((grouped.count() == 3).sum())
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0

def _assert_no_dropped_feed_messages(metrics):
    dropped = int(metrics.get("dropped_ticks", 0) or 0)
    if dropped:
        raise RuntimeError(
            f"Kotak feed dropped {dropped} messages; refusing to evaluate incomplete candles"
        )


def _redact_runtime_error(exc, *secrets):
    """Return useful exception context without exposing credentials or DSNs."""
    message = str(exc) or "no exception detail"
    for secret in secrets:
        if secret:
            message = message.replace(str(secret), "[redacted]")
    return f"{type(exc).__name__}: {message[:240]}"


def _tick_timestamp(tick):
    # exch_feed_time is the exchange's feed-update timestamp. last_traded_time
    # can legitimately remain old for a quiet symbol whose quote is still updated.
    return tick.get("exch_feed_time") or tick.get("last_traded_time") or tick.get("timestamp")


def _capture_startup_ticks(message, latest_by_symbol):
    """Keep only each symbol's newest startup tick; never replay a stale tick stream."""
    items = message if isinstance(message, list) else [message]
    for tick in items:
        if not isinstance(tick, dict) or tick.get("type") not in (None, "sf", "if"):
            continue
        symbol = tick.get("symbol") or tick.get("symbol_name")
        price = tick.get("ltp")
        if price is None:
            price = tick.get("last_traded_price")
        timestamp = _tick_timestamp(tick)
        if not symbol or price is None or timestamp is None:
            continue
        try:
            epoch = CandleBuilder._epoch(timestamp)
            price = float(price)
            if not math.isfinite(price) or price <= 0:
                continue
        except (TypeError, ValueError, OverflowError):
            continue
        previous = latest_by_symbol.get(symbol)
        if previous is None or epoch > previous[0]:
            latest_by_symbol[symbol] = (epoch, tick)


def _weekly_from_daily(daily, today):
    week_start = today - timedelta(days=today.weekday())
    completed = daily[[stamp.date() < week_start for stamp in daily.index]]
    if completed.empty:
        return completed
    return completed.resample("W-FRI").agg({
        "open": "first", "high": "max", "low": "min",
        "close": "last", "volume": "sum",
    }).dropna(subset=["high", "low"])


def _risk_payload(signal, cfg, frame):
    import math
    entry = float(signal["entry"])
    atr_value = float(frame.iloc[-1]["atr14"])
    ema9 = float(frame.iloc[-1]["ema9"])
    if not all(math.isfinite(v) for v in (entry, atr_value, ema9)) or atr_value <= 0:
        return None, "invalid indicator values"
    extension = abs(entry - ema9) / atr_value
    if extension > cfg.max_extension_atr:
        return None, f"entry extension {extension:.2f} ATR exceeds {cfg.max_extension_atr:.2f}"
    plan = build_plan(signal["direction"], entry, float(signal["sweep_extreme"]), atr_value)
    rr = abs(plan.t2 - plan.entry) / plan.risk if plan.risk else 0
    if rr < cfg.min_rr:
        return None, f"risk/reward {rr:.2f} below minimum {cfg.min_rr:.2f}"
    return {
        "stop": round(plan.stop, 2), "t1": round(plan.t1, 2),
        "t2": round(plan.t2, 2), "t3": round(plan.t3, 2),
        "risk": round(plan.risk, 2), "rr_t2": round(rr, 2),
        "basis": "underlying price; not option-premium stop",
    }, None


def _telegram_status(**values):
    from bot.runtime import runtime_snapshot
    update_runtime(telegram={**(runtime_snapshot().get("telegram") or {}), **values})


def _is_transient_history_error(exc):
    """Recognize transport interruptions without retrying broker/data/business errors."""
    seen = set()
    parts = []
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        parts.append(type(current).__name__.lower())
        parts.append(str(current).lower())
        current = current.__cause__ or current.__context__
    text = " ".join(parts)
    transient_names = (
        "connectionterminated", "connectionreseterror", "connectionabortederror",
        "brokenpipeerror", "timeout", "timeoutexception", "connecterror",
        "remoteprotocolerror", "temporarily unavailable", "server disconnected",
        "connection lost", "connection closed", "network is unreachable",
    )
    return any(token in text for token in transient_names)


async def _backfill_symbol(history, symbol, instrument, sleep_fn=None,
                           max_transport_attempts=3):
    """Retry transient transport failures for this symbol; preserve strict completeness."""
    sleep = sleep_fn or asyncio.sleep
    transport_attempt = 0
    rate_limit_attempt = 0
    while True:
        try:
            return await asyncio.to_thread(history.backfill, symbol, instrument)
        except Exception as exc:
            limited = find_rate_limit(exc)
            if limited:
                rate_limit_attempt += 1
                delay = max(1.0, limited.remaining + 1.0)
                log.warning(
                    "Kotak history rate limit for %s; preserving completed symbols and retrying "
                    "after %.0fs (attempt=%d)", symbol, delay, rate_limit_attempt,
                )
                await sleep(delay)
                continue
            if not _is_transient_history_error(exc):
                raise
            transport_attempt += 1
            if transport_attempt >= max(1, int(max_transport_attempts)):
                log.error(
                    "Kotak historical transport failed for %s after %d attempts; "
                    "strict universe gate will reject incomplete history",
                    symbol, transport_attempt,
                )
                raise
            delay = min(8.0, 2.0 ** (transport_attempt - 1))
            log.warning(
                "Transient Kotak history transport failure for %s; retrying same symbol "
                "after %.1fs (attempt=%d/%d): %s",
                symbol, delay, transport_attempt + 1, max_transport_attempts,
                _redact_runtime_error(exc),
            )
            await sleep(delay)


async def _await_thread_call(function, *args, **kwargs):
    """Wait for blocking I/O to finish before allowing asyncio shutdown to close its executor.

    Cancelling asyncio.to_thread() cancels only the asyncio waiter, not the worker
    thread. Shield the worker and join its result on cancellation so callers can
    safely close the database/session after this coroutine exits.
    """
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(worker)
        except Exception:
            # Preserve cancellation; the caller's shutdown path owns reporting.
            pass
        raise


async def _stop_feed_and_tasks(feed, *tasks):
    """Stop the feed and always cancel/join background coroutines.

    A feed-stop timeout must not bypass outbox cancellation and leave work
    racing the event loop or executor teardown.
    """
    feed_stop_error = None
    try:
        if feed is not None:
            feed.stop()
    except Exception as exc:
        feed_stop_error = exc
        log.exception("Kotak feed stop failed during scanner cleanup")
    finally:
        background = [task for task in tasks if task is not None and not task.done()]
        for task in background:
            task.cancel()
        if background:
            await asyncio.gather(*background, return_exceptions=True)
    if feed_stop_error is not None:
        raise feed_stop_error


async def _deliver_pending(db, telegram):
    item = await _await_thread_call(db.claim_outbox)
    if not item:
        return
    try:
        telegram_message_id = await _await_thread_call(telegram.send, item["payload"])
    except Exception as exc:
        detail = _redact_runtime_error(exc, getattr(telegram, "token", None),
                                       getattr(telegram, "chat", None))
        await _await_thread_call(db.retry_outbox, item["id"], item.get("attempts", 1), detail)
        _telegram_status(last_delivery_error=detail,
                         last_delivery_error_at=datetime.now(IST).isoformat())
        log.error("Telegram delivery failed; queued for retry id=%s error=%s", item["id"], detail)
        return
    await _await_thread_call(db.mark_outbox_sent, item["id"], telegram_message_id)
    _telegram_status(last_delivered_at=datetime.now(IST).isoformat(),
                     last_telegram_message_id=telegram_message_id, last_delivery_error=None)
    log.info("Telegram outbox delivered id=%s telegram_message_id=%s", item["id"], telegram_message_id)


async def _outbox_loop(db, cfg, telegram, interval=3, verify_every=600):
    """Deliver queued signals independently of the feed. Never crashes the scanner."""
    _telegram_status(alerts_enabled=bool(cfg.enable_telegram_alerts))
    next_verify = 0.0
    while True:
        try:
            if time.monotonic() >= next_verify:
                next_verify = time.monotonic() + verify_every
                check = await _await_thread_call(telegram.verify)
                _telegram_status(config_ok=check["ok"], config_error=check["error"],
                                 config_checked_at=datetime.now(IST).isoformat())
                if not check["ok"]:
                    log.error("Telegram configuration check failed: %s", check["error"])
                else:
                    # getMe/getChat are read-only checks; no diagnostic message is sent.
                    log.info("Telegram configuration verified; alerts_enabled=%s; outbox_delivery=%s",
                             bool(cfg.enable_telegram_alerts),
                             bool(cfg.enable_telegram_alerts and cfg.telegram_token and cfg.telegram_chat_id))
            if cfg.enable_telegram_alerts and cfg.telegram_token and cfg.telegram_chat_id:
                await _deliver_pending(db, telegram)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            detail = _redact_runtime_error(exc, cfg.telegram_token, cfg.database_url)
            log.error("Telegram outbox cycle failed: %s", detail)
            _telegram_status(last_delivery_error=f"outbox cycle: {detail}",
                             last_delivery_error_at=datetime.now(IST).isoformat())
        await asyncio.sleep(interval)


class LeaseLostError(RuntimeError):
    pass


async def _keep_lease(db, owner, interval=15, max_silence=60):
    """Renew the lease on its own schedule. Returns only when ownership is unsafe.

    max_silence stays below the 90s TTL, so this instance stops itself before
    another instance could legally take over.
    """
    last_ok = time.monotonic()
    while True:
        await asyncio.sleep(interval)
        try:
            ok = await asyncio.wait_for(asyncio.to_thread(db.heartbeat_scanner_lease, owner), timeout=20)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            silence = time.monotonic() - last_ok
            log.warning("Scanner lease heartbeat failed (%s); %.0fs since last success", type(exc).__name__, silence)
            if silence >= max_silence:
                return f"lease could not be renewed for {silence:.0f}s"
            continue
        if not ok:
            return "lease is no longer owned by this scanner"
        last_ok = time.monotonic()
        update_runtime(lease_active=True, last_heartbeat_at=datetime.now(IST).isoformat())


async def _run_with_lease(db, owner, body, stop_event=None, **keeper_options):
    """Run only while lease is held; process shutdown cancels feed work before lease release."""
    work = asyncio.ensure_future(body)
    keeper = asyncio.ensure_future(_keep_lease(db, owner, **keeper_options))
    async def wait_for_shutdown():
        while not stop_event.is_set():
            await asyncio.sleep(0.25)

    stop_waiter = (asyncio.create_task(wait_for_shutdown())
                   if stop_event is not None else None)
    watched = {work, keeper}
    if stop_waiter is not None:
        watched.add(stop_waiter)
    try:
        done, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
        if stop_waiter is not None and stop_waiter in done and stop_event.is_set():
            log.info("Graceful shutdown requested; cancelling scanner/feed tasks")
            return "process_shutdown"
        if work in done:
            return work.result()
        raise LeaseLostError("Scanner lease lost; stopping this instance: " + str(keeper.result()))
    finally:
        for task in (work, keeper, stop_waiter):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (work, keeper, stop_waiter) if task is not None),
                             return_exceptions=True)


def _publish_feed(feed):
    metrics = feed.metrics()
    def iso(epoch):
        return datetime.fromtimestamp(epoch, ZoneInfo("UTC")).isoformat() if epoch else None
    # Use local receipt time for scanner liveness. Exchange timestamps remain
    # separately visible; exchange event time can legitimately lag packet receipt.
    received_epoch = None
    if metrics.get("last_tick_monotonic") is not None:
        received_age = max(0.0, time.monotonic() - metrics["last_tick_monotonic"])
        received_epoch = time.time() - received_age
    update_runtime(
        feed_connected=feed.connected.is_set(), feed_healthy=feed.is_healthy(),
        tick_count=metrics["tick_count"], symbols_seen=metrics["symbols_seen"],
        symbols_missing=metrics["symbols_missing"],
        symbol_tick_counts=metrics["symbol_tick_counts"],
        symbol_last_tick_epoch=metrics["symbol_last_tick_epoch"],
        first_tick_count=metrics["first_tick_count"],
        subscription_status=metrics["subscription_status"],
        subscription_ack_count=metrics["subscription_ack_count"],
        subscription_ack_status=metrics["subscription_ack_status"],
        subscription_ack_missing=metrics["subscription_ack_missing"],
        subscription_ack_expected=metrics["expected_symbols"],
        last_tick_at=iso(received_epoch),
        feed_exchange_tick_at=iso(metrics["last_tick_epoch"]),
        feed={"reconnect_count": metrics["reconnect_count"],
              "last_disconnect_reason": metrics["last_disconnect_reason"],
              "last_successful_subscription_at": iso(metrics["first_tick_epoch"]),
              "dropped_ticks": metrics["dropped_ticks"],
              "stale_timestamp_count": metrics["stale_timestamp_count"],
              "invalid_timestamp_count": metrics["invalid_timestamp_count"],
              "queue_size": metrics["queue_size"],
              "queue_capacity": metrics["queue_capacity"],
              "oldest_queue_age_seconds": round(metrics["oldest_queue_age_seconds"], 3),
              "queue_health_limits": {"max_oldest_age_seconds": 5.0, "max_queue_size": 2500},
              "queue_high_watermark": metrics["queue_high_watermark"],
              "pending_callbacks": metrics["pending_callbacks"],
              "pending_callbacks_high_watermark": metrics["pending_callbacks_high_watermark"],
              "callback_dispatch_lag_ms": round((metrics["last_callback_dispatch_lag_seconds"] or 0) * 1000, 2),
              "max_callback_dispatch_lag_ms": round(metrics["max_callback_dispatch_lag_seconds"] * 1000, 2),
              "queue_wait_ms": round((metrics["last_queue_wait_seconds"] or 0) * 1000, 2),
              "max_queue_wait_ms": round(metrics["max_queue_wait_seconds"] * 1000, 2),
              "queue_dequeued_count": metrics["queue_dequeued_count"],
              "max_symbol_tick_age_seconds": round(max(metrics["symbol_tick_age_seconds"].values(), default=0), 2)},
    )


async def _reconnect_feed(feed, reason, max_attempts=6, sleep_fn=None, timeout=45,
                          require_ticks=True):
    """Reconnect with jittered exponential backoff; succeed only on fresh ack + fresh ticks."""
    sleep = sleep_fn or asyncio.sleep
    loop = asyncio.get_running_loop()
    for attempt in range(1, max_attempts + 1):
        _assert_no_dropped_feed_messages(feed.metrics())
        kind = classify(message=reason)
        if kind:
            raise gate.hit("websocket", kind)
        gate.check("websocket")
        delay = backoff_delay(attempt, 5, 120)
        log.warning("Kotak WebSocket reconnect attempt=%d/%d retry_delay=%.0fs next_retry_at=%s reason=%s",
                    attempt, max_attempts, delay,
                    (datetime.now(IST) + timedelta(seconds=delay)).isoformat(timespec="seconds"), reason)
        feed.stop()
        update_runtime(state="reconnecting", feed_connected=False, feed_healthy=False,
                       subscription_status=None, first_tick_count=0)
        await sleep(delay)
        feed.restart(loop)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            metrics = feed.metrics()
            if metrics["subscription_error"]:
                break
            # Outside market hours there are no fresh ticks to wait for.
            subscribed = (not require_ticks and feed.connected.is_set()
                          and metrics.get("subscription_status") is not None)
            if subscribed or feed.is_healthy():
                if metrics["unexpected_symbols"]:
                    raise RuntimeError("Kotak delivered unexpected symbols outside the configured universe")
                gate.ok("websocket")
                log.info("Kotak WebSocket recovered: fresh first-tick proof and fresh ticks")
                return
            await asyncio.sleep(0.25)
        reason = feed.metrics()["subscription_error"] or "no fresh acknowledgement and ticks before timeout"
    kind = classify(message=reason)
    if kind:
        raise gate.hit("websocket", kind)
    raise RuntimeError(f"Kotak WebSocket did not recover after {max_attempts} attempts: {reason}")


async def _acquire_scanner_lease(db, owner, retry_seconds=10, sleep_fn=None, stop_event=None):
    """Wait for a previous Render instance's lease without leaking ownership on shutdown.

    The stop event can be set while the PostgreSQL acquire call is in flight.
    In that race the database may grant the lease after shutdown was requested;
    release it immediately with the same owner fence before returning standby.
    """
    sleep = sleep_fn or asyncio.sleep
    next_log = 0.0
    while True:
        acquired = await _await_thread_call(db.acquire_scanner_lease, owner)
        if acquired:
            if stop_event is not None and stop_event.is_set():
                try:
                    await _await_thread_call(db.release_scanner_lease, owner)
                except Exception:
                    log.exception("Could not release scanner lease acquired during shutdown")
                update_runtime(state="stopped", startup_stage="stopped", lease_active=False,
                               feed_connected=False, retry_in_seconds=None)
                log.info("Scanner shutdown raced lease acquisition; owner-fenced lease released")
                return False
            break
        if stop_event is not None and stop_event.is_set():
            log.info("Scanner shutdown requested while waiting for lease; leaving standby")
            return False
        now = time.monotonic()
        if now >= next_log:
            log.warning("Scanner lease is owned by another process; remaining in standby and retrying")
            next_log = now + 60
        update_runtime(state="standby", startup_stage="lease_wait", lease_active=False,
                       feed_connected=False, retry_in_seconds=retry_seconds, last_error_type=None)
        await sleep(retry_seconds)
    update_runtime(state="waiting_for_auth", startup_stage="lease_acquired", lease_active=True,
                   feed_connected=False, last_heartbeat_at=datetime.now(IST).isoformat(),
                   last_error_type=None, retry_in_seconds=None)
    log.info("Scanner lease acquired; waiting for a valid daily Kotak token")
    return True


async def run(stop_event=None):
    load_dotenv()
    cfg = Settings.from_env()
    if not all((cfg.client_id, cfg.kotak_mobile_number, cfg.kotak_ucc, cfg.dhan_pin, cfg.dhan_totp_secret)):
        raise RuntimeError("KOTAK_CONSUMER_KEY, KOTAK_MOBILE_NUMBER, KOTAK_UCC, KOTAK_MPIN and KOTAK_TOTP_SECRET are required")
    if not cfg.database_url:
        raise RuntimeError("DATABASE_URL required")

    owner = uuid.uuid4().hex
    db = Store(cfg.database_url)
    try:
        await asyncio.to_thread(db.initialize)
        await asyncio.to_thread(gate.configure, db)
        acquired = await _acquire_scanner_lease(db, owner, stop_event=stop_event)
        if not acquired:
            return "process_shutdown"
        return await _run_with_lease(db, owner, _scan(cfg, db), stop_event=stop_event)
    finally:
        update_runtime(state="stopped", startup_stage="stopped", lease_active=False,
                       feed_connected=False, feed_healthy=False)
        try:
            await asyncio.to_thread(db.release_scanner_lease, owner)
        except Exception:
            log.exception("Could not release scanner lease during shutdown; it will expire by TTL")
        finally:
            await asyncio.to_thread(db.close)


async def _scan(cfg, db):
    feed = None
    outbox_task = asyncio.create_task(
        _outbox_loop(db, cfg, Telegram(cfg.telegram_token, cfg.telegram_chat_id)))
    startup_drain_task = None
    try:
        # Allow pre-market warm-up, but do not start auth/WebSocket/history
        # cycles after the session close. This prevents repeated after-close
        # subscriptions and overlapping shutdown/backfill races.
        while True:
            now = datetime.now(IST)
            if is_market_day(now) and now.time() <= dt_time(15, 30):
                break
            update_runtime(state="waiting_for_session", lease_active=True,
                           feed_connected=False,
                           last_heartbeat_at=datetime.now(IST).isoformat())
            await asyncio.sleep(180)

        from bot.kotak_auth import KotakTokenManager
        token_manager = KotakTokenManager(cfg.client_id, cfg.kotak_mobile_number, cfg.kotak_ucc,
                                          cfg.dhan_pin, cfg.dhan_totp_secret, db)
        log.info("Scanner startup stage=kotak_auth starting")
        token = await asyncio.to_thread(token_manager.ensure_token)
        log.info("Scanner startup stage=kotak_auth complete")

        from bot.kotak_universe import build_universe, load_masters
        update_runtime(state="building_universe", startup_stage="universe_build", universe=None)
        log.info("Scanner startup stage=kotak_client starting")
        kotak_client = token_manager.get_client()
        log.info("Scanner startup stage=kotak_client complete")
        log.info("Scanner startup stage=scrip_master starting")
        masters = await asyncio.to_thread(load_masters, db, cfg.client_id, kotak_client)
        log.info("Scanner startup stage=scrip_master complete cash_instruments=%d fno_underlyings=%d",
                 len(masters.get("cash", {})), len(masters.get("fno_underlyings", [])))
        log.info("Scanner startup stage=universe_selection starting")
        symbols, universe_meta = await asyncio.to_thread(build_universe, cfg.client_id, token, db, masters, kotak_client)
        log.info("Scanner startup stage=universe_selection complete symbols=%d",
                 len(symbols))
        expected_universe_size = 100  # 60 fixed + 40 dynamic; subscription_limit is per request.
        if len(symbols) != expected_universe_size:
            raise RuntimeError(
                f"Expected exactly {expected_universe_size} universe symbols, got {len(symbols)}"
            )
        update_runtime(universe={k: universe_meta[k] for k in
                                 ("selection_date", "fixed_count", "dynamic_count", "total_count", "source")})
        instrument_map = universe_meta["instrument_map"]
        log.info("Kotak universe ready: fixed=%s dynamic=%s total=%s; option_contracts=%d",
                 universe_meta["fixed_count"], universe_meta["dynamic_count"],
                 len(symbols), len(universe_meta["lot_size_by_id"]))

        import pandas as pd
        from bot.kotak_history import KotakHistory
        from bot.group4_engines import BreakoutRetestContinuation, FailedBreakoutTrap
        from bot.indicators import add_indicators
        from bot.kotak_option_selector import KotakOptionSelector

        # Start live market data before the slow historical backfill.
        queue = asyncio.Queue(maxsize=50000)
        feed_instruments = [instrument_map[symbol] for symbol in symbols]
        feed = KotakFeed(kotak_client, feed_instruments, queue)
        update_runtime(startup_stage="websocket_start")
        log.info("Scanner startup stage=websocket_start starting expected_symbols=%d", len(feed_instruments))
        feed.start(asyncio.get_running_loop())
        try:
            startup_metrics = await feed.wait_until_subscribed(timeout=45)
        except Exception as exc:
            feed.stop()
            kind = classify(message=str(exc))
            if kind:
                raise gate.hit("websocket", kind)
            raise RuntimeError(f"Kotak WebSocket startup failed: {exc}") from exc
        log.info("Kotak WebSocket startup confirmed: expected_symbols=%d ack_symbols=%d status=%s",
                 startup_metrics.get("expected_symbols", 0),
                 startup_metrics.get("subscription_ack_count", 0),
                 startup_metrics.get("subscription_status"))

        startup_latest = {}
        startup_buffering = True

        async def _drain_startup_feed():
            while startup_buffering:
                try:
                    message = await asyncio.wait_for(queue.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                try:
                    feed.record_dequeued(message)
                    _capture_startup_ticks(message, startup_latest)
                finally:
                    queue.task_done()

        startup_drain_task = asyncio.create_task(_drain_startup_feed())
        update_runtime(state="initializing", startup_stage="historical_backfill",
                       backfill_state="running", backfill_total=len(symbols),
                       backfill_completed=0, backfill_valid=0, backfill_failed=0,
                       backfill_started_at=datetime.now(IST).isoformat(),
                       backfill_last_progress_at=datetime.now(IST).isoformat(),
                       lease_active=True, feed_connected=True, symbols=len(symbols),
                       last_heartbeat_at=datetime.now(IST).isoformat(),
                       last_error_type=None, retry_in_seconds=None)

        history = KotakHistory(kotak_client, min_interval=3.2)
        candles = CandleBuilder(max_history=500)
        levels_by_symbol = {}
        failed_history = []
        cache_hits = 0
        log.info("Historical warm-up starting for %d subscribed symbols (live feed already connected)", len(symbols))
        for index, symbol in enumerate(symbols, start=1):
            metrics = feed.metrics()
            if not feed.connected.is_set() or metrics.get("subscription_error"):
                await _reconnect_feed(feed, metrics.get("subscription_error")
                                      or metrics.get("last_disconnect_reason") or "disconnected during backfill",
                                      require_ticks=in_session())
            update_runtime(state="initializing", symbols=len(symbols))
            _publish_feed(feed)
            try:
                instrument_id = str(instrument_map[symbol].get("security_id") or "")
                cached_rows = await asyncio.to_thread(
                    db.load_market_candles, symbol, instrument_id, 336
                )
                # Engine B needs 55 complete 15-minute buckets, each built from
                # three completed 5-minute bars. Never accept an 80-bar cache as
                # sufficient history for that context; refetch the longer window.
                used_cache = (_cache_is_usable(cached_rows, min_bars=165)
                              and _cache_is_complete(cached_rows))
                if used_cache:
                    intraday = pd.DataFrame(cached_rows).set_index("time").sort_index()
                    cache_hits += 1
                    log.debug("Using persisted candle cache for %s (%d bars)", symbol, len(intraday))
                    daily = intraday.groupby(intraday.index.normalize()).agg({
                        "open": "first", "high": "max", "low": "min",
                        "close": "last", "volume": "sum",
                    }).sort_index()
                else:
                    intraday, daily = await _backfill_symbol(history, symbol, instrument_map[symbol])
                    if not intraday.empty:
                        await asyncio.to_thread(
                            db.save_market_candles, symbol, instrument_id,
                            intraday.reset_index(names="time").to_dict("records")
                        )
                if not intraday.empty:
                    candles.seed(symbol, intraday.reset_index(names="time").to_dict("records"))
                today = datetime.now(IST).date()
                completed_daily = daily[[stamp.date() < today for stamp in daily.index]]
                levels = previous_session_levels(completed_daily)
                weekly = _weekly_from_daily(completed_daily, today)
                levels.update(previous_week_levels(weekly))
                completed_bars = len(candles.history[symbol])
                complete_15m_buckets = _complete_15m_bucket_count(list(candles.history[symbol]))
                if (not _history_supports_engine_context(completed_bars, complete_15m_buckets)
                        or not levels) and used_cache:
                    # A stale/incomplete cache is not trusted: fall back to the
                    # broker's strict historical response and refresh the cache.
                    candles.history[symbol].clear()
                    intraday, daily = await _backfill_symbol(history, symbol, instrument_map[symbol])
                    if not intraday.empty:
                        await asyncio.to_thread(
                            db.save_market_candles, symbol, instrument_id,
                            intraday.reset_index(names="time").to_dict("records")
                        )
                        candles.seed(symbol, intraday.reset_index(names="time").to_dict("records"))
                    completed_daily = daily[[stamp.date() < today for stamp in daily.index]]
                    levels = previous_session_levels(completed_daily)
                    weekly = _weekly_from_daily(completed_daily, today)
                    levels.update(previous_week_levels(weekly))
                    completed_bars = len(candles.history[symbol])
                    complete_15m_buckets = _complete_15m_bucket_count(list(candles.history[symbol]))
                if (not _history_supports_engine_context(completed_bars, complete_15m_buckets)
                        or not levels):
                    failed_history.append(symbol)
                    log.warning(
                        "Backfill rejected for %s: completed_5m_bars=%d complete_15m_buckets=%d "
                        "required_complete_15m_buckets=55 valid_levels=%s",
                        symbol, completed_bars, complete_15m_buckets, bool(levels)
                    )
                    continue
                levels_by_symbol[symbol] = levels
            except Exception as exc:
                if find_rate_limit(exc):
                    raise
                if isinstance(exc, RuntimeError) and "cannot schedule new futures after shutdown" in str(exc):
                    # The process is shutting down; do not misclassify every
                    # remaining symbol as a historical-data failure.
                    raise
                if is_auth_error(message=str(exc)):
                    raise RuntimeError(
                        f"Kotak history/authentication is blocked; stopping requests safely: {exc}"
                    ) from exc
                failed_history.append(symbol)
                log.warning("Historical backfill unavailable for %s: %s", symbol, exc)
            update_runtime(backfill_completed=index, backfill_valid=len(levels_by_symbol),
                           backfill_failed=len(failed_history),
                           backfill_last_progress_at=datetime.now(IST).isoformat())
            if index % 10 == 0:
                metrics = feed.metrics()
                log.info("Historical warm-up progress %d/%d; cache_hits=%d valid_levels=%d; live_ticks=%d symbols_seen=%d",
                         index, len(symbols), cache_hits, len(levels_by_symbol), metrics["tick_count"], metrics["symbols_seen"])
        if failed_history or len(levels_by_symbol) != len(symbols):
            raise RuntimeError(
                f"Historical backfill incomplete: eligible={len(levels_by_symbol)}/{len(symbols)}; "
                f"rejected={len(failed_history)}. Refusing partial-universe scanning."
            )
        update_runtime(backfill_state="complete", backfill_completed=len(symbols),
                       backfill_valid=len(levels_by_symbol), backfill_failed=0,
                       backfill_last_progress_at=datetime.now(IST).isoformat(),
                       startup_stage="feed_validation")
        log.info("Historical backfill complete; all %d symbols passed history and level validation",
                 len(levels_by_symbol))

        # Keep subscriptions alive while the rate-limited history warm-up runs.
        # Pre-market Render wake-ups can finish this work before 09:15; strategy
        # evaluation still waits for the regular session and fresh instrument ticks.
        while not in_session():
            update_runtime(state="waiting_for_session", lease_active=True,
                           feed_connected=feed.connected.is_set(),
                           last_heartbeat_at=datetime.now(IST).isoformat())
            stored_token = await asyncio.to_thread(db.get_kotak_access_token)
            refreshed = await asyncio.to_thread(
                token_manager.ensure_token, force_refresh=not bool(stored_token)
            )
            if refreshed != token or (stored_token and stored_token != token):
                # Feed and history clients still hold the old session: rebuild them.
                return "token_changed"
            metrics = feed.metrics()
            if not feed.connected.is_set() or metrics.get("subscription_error"):
                await _reconnect_feed(feed, metrics.get("subscription_error")
                                      or metrics.get("last_disconnect_reason") or "disconnected before open",
                                      require_ticks=False)
            # Start evaluating at 09:15:00, not up to 30s late.
            now = datetime.now(IST)
            to_open = (datetime.combine(now.date(), dt_time(9, 15), IST) - now).total_seconds()
            await asyncio.sleep(min(30.0, max(0.2, to_open)) if to_open > 0 else 30.0)

        # Keep only each symbol's newest fresh startup quote. Seed a partial
        # candle so old ticks cannot be replayed into late completed bars.
        startup_buffering = False
        await asyncio.sleep(0.1)
        while not queue.empty():
            try:
                startup_message = queue.get_nowait()
                feed.record_dequeued(startup_message)
                _capture_startup_ticks(startup_message, startup_latest)
                queue.task_done()
            except asyncio.QueueEmpty:
                break
        startup_drain_task.cancel()
        try:
            await startup_drain_task
        except asyncio.CancelledError:
            pass

        latest_prices = {}
        feed_live_cutover_epoch = time.time()
        for symbol, (tick_epoch, tick) in startup_latest.items():
            age = feed_live_cutover_epoch - tick_epoch
            if symbol not in levels_by_symbol or age < -30 or age > 30:
                continue
            price = tick.get("ltp")
            if price is None:
                price = tick.get("last_traded_price")
            volume = tick.get("vol_traded_today")
            if volume is None:
                volume = tick.get("volume")
            try:
                price_value = float(price)
                candles.update(symbol, _tick_timestamp(tick), price_value, volume)
                latest_prices[symbol] = (price_value, tick_epoch)
            except (TypeError, ValueError, OverflowError):
                continue

        # Do not start strategy evaluation until a real Kotak instrument packet proves the feed is delivering.
        ack_deadline = time.monotonic() + 15
        while feed.metrics()["first_tick_count"] == 0 and time.monotonic() < ack_deadline:
            if not feed.connected.is_set():
                raise RuntimeError("Kotak WebSocket disconnected before subscription acknowledgement")
            await asyncio.sleep(0.25)
        initial_metrics = feed.metrics()
        if initial_metrics.get("subscription_error"):
            feed.stop()
            raise RuntimeError("Kotak subscription error: " + initial_metrics["subscription_error"])
        if initial_metrics.get("subscription_status") != "first_tick_received":
            feed.stop()
            raise RuntimeError("Kotak WebSocket sent no real instrument packet after subscription")
        if initial_metrics.get("unexpected_symbols"):
            feed.stop()
            raise RuntimeError("Kotak delivered ticks for symbols outside the configured 100-symbol universe")
        if initial_metrics["tick_count"] == 0:
            feed.stop()
            raise RuntimeError("Kotak WebSocket connected but no instrument ticks arrived during historical backfill")
        _assert_no_dropped_feed_messages(initial_metrics)
        log.info("Kotak live feed confirmed before strategy start; ticks=%d symbol_coverage=%d/%d first_tick_status=%s fresh_startup_prices=%d",
                 initial_metrics["tick_count"], initial_metrics["symbols_seen"],
                 initial_metrics["expected_symbols"], initial_metrics["subscription_status"],
                 len(latest_prices))

        option_selector = KotakOptionSelector(
            cfg.client_id, token, universe_meta["underlying_map"],
            universe_meta["lot_size_by_id"], universe_meta["option_symbol_by_id"],
            universe_meta["expiry_by_underlying"], client=kotak_client
        )
        update_runtime(
            state="scanning", lease_active=True, feed_connected=True,
            tick_count=initial_metrics["tick_count"], symbols=len(symbols),
            symbols_seen=initial_metrics["symbols_seen"],
            symbols_missing=initial_metrics["symbols_missing"],
            symbol_tick_counts=initial_metrics["symbol_tick_counts"],
            symbol_last_tick_epoch=initial_metrics["symbol_last_tick_epoch"],
            first_tick_count=initial_metrics["first_tick_count"],
            subscription_status=initial_metrics["subscription_status"],
            last_tick_at=datetime.fromtimestamp(initial_metrics["last_tick_epoch"],
                                                ZoneInfo("UTC")).isoformat(),
            last_heartbeat_at=datetime.now(IST).isoformat(), last_error_type=None,
        )

        engine_a = BreakoutRetestContinuation(max_extension_atr=cfg.max_extension_atr)
        engine_b = FailedBreakoutTrap(max_extension_atr=cfg.max_extension_atr)
        restored_setup_symbols = set()
        saved_setup_state = {}
        restored_b_setup_symbols = set()
        saved_b_setup_state = {}
        log.info("Scanner running; signal_only=True; dry_run=%s; symbols=%d", cfg.dry_run, len(symbols))

        last_publish = 0.0
        last_token_check = time.monotonic()
        last_feed_health_log = time.monotonic()
        last_diagnostics_log = time.monotonic()
        diagnostics = SignalDiagnostics()
        seen_gap_count = feed.metrics().get("gap_count", 0)

        def _flush_diagnostics_if_due():
            nonlocal last_diagnostics_log
            if time.monotonic() - last_diagnostics_log < 300:
                return
            metrics_now = feed.metrics()
            log.info(
                "SIGNAL_DIAGNOSTICS interval_start=%s feed_ticks=%d symbols_seen=%d/%d "
                "queue=%d dropped=%d latest_spots=%d %s",
                diagnostics.snapshot()["started_at"],
                metrics_now["tick_count"], metrics_now["symbols_seen"],
                metrics_now["expected_symbols"], metrics_now["queue_size"],
                metrics_now["dropped_ticks"], len(latest_prices), diagnostics.render(),
            )
            diagnostics.reset()
            last_diagnostics_log = time.monotonic()

        update_runtime(startup_stage="strategy_running", strategy=diagnostics.published(), candles={})
        _publish_feed(feed)
        while True:
            if not in_session():
                log.info("NSE session closed; stopping the feed and returning to waiting_for_session")
                return "session_closed"
            now_mono = time.monotonic()
            metrics = feed.metrics()
            _assert_no_dropped_feed_messages(metrics)
            _flush_diagnostics_if_due()
            if metrics.get("unexpected_symbols"):
                raise RuntimeError("Kotak delivered unexpected symbols outside the configured universe")
            if now_mono - last_publish >= 5:
                last_publish = now_mono
                _publish_feed(feed)
                update_runtime(strategy=diagnostics.published(), candles={
                    "completed": diagnostics.totals["completed_bars"],
                    "last_completed_at": diagnostics.last_seen.get("completed_bars"),
                    "per_symbol": candles.snapshot(),
                })

            reason = None
            last_tick = metrics["last_tick_monotonic"]
            if not feed.connected.is_set() or metrics.get("subscription_error"):
                reason = metrics.get("subscription_error") or metrics.get("last_disconnect_reason") or "disconnected"
            elif last_tick is not None and now_mono - last_tick > 120:
                reason = f"market-data feed stale for {now_mono - last_tick:.0f}s"
            if reason:
                await _reconnect_feed(feed, reason)
                # Never complete a bar using ticks from both sides of a feed gap.
                while not queue.empty():
                    try:
                        queue.get_nowait()
                        queue.task_done()
                    except asyncio.QueueEmpty:
                        break
                candles.reset_live_state(symbols)
                latest_prices.clear()
                _assert_no_dropped_feed_messages(feed.metrics())
                update_runtime(state="scanning", last_error_type=None)
                _publish_feed(feed)
                log.info("Kotak WebSocket reconnected; discarded partial live candles")
                continue

            if now_mono - last_token_check >= 20:
                last_token_check = now_mono
                stored_token = await asyncio.to_thread(db.get_kotak_access_token)
                refreshed = await asyncio.to_thread(
                    token_manager.ensure_token, force_refresh=not bool(stored_token)
                )
                if refreshed != token or (stored_token and stored_token != token):
                    log.info("Kotak session refreshed or rotated; cleanly restarting scanner with the new authenticated client")
                    return "token_changed"

            try:
                # Drain a bounded batch per event-loop wake-up. This reduces
                # queue scheduling overhead during synchronized 100-symbol
                # candle rollovers without changing tick order or validation.
                messages = [await asyncio.wait_for(queue.get(), timeout=2)]
                while len(messages) < 256:
                    try:
                        messages.append(queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break
                for queued_message in messages:
                    if isinstance(queued_message, list):
                        for queued_tick in queued_message:
                            feed.record_dequeued(queued_tick)
                    else:
                        feed.record_dequeued(queued_message)
                _assert_no_dropped_feed_messages(feed.metrics())
            except asyncio.TimeoutError:
                _flush_diagnostics_if_due()
                if time.monotonic() - last_feed_health_log >= 60:
                    metrics = feed.metrics()
                    last_tick = metrics["last_tick_monotonic"]
                    age = (time.monotonic() - last_tick) if last_tick is not None else float("inf")
                    last_feed_health_log = time.monotonic()
                    log.info(
                        "Kotak feed health ticks=%d last_tick_age=%.1fs queue=%d dropped=%d",
                        metrics["tick_count"], age, metrics["queue_size"], metrics["dropped_ticks"],
                    )
                continue

            gap_count = feed.metrics().get("gap_count", 0)
            if gap_count != seen_gap_count:
                seen_gap_count = gap_count
                candles.reset_live_state(symbols)
                log.warning("Kotak SDK reconnected; discarded partial live candles")

            pending_candle_cache = []
            try:
                ticks = []
                for queued_message in messages:
                    if isinstance(queued_message, list):
                        ticks.extend(queued_message)
                    else:
                        ticks.append(queued_message)
                for tick in ticks:
                    if not isinstance(tick, dict):
                        continue
                    if tick.get("type") not in (None, "sf", "if"):
                        continue
                    diagnostics.inc("market_tick_messages")
                    symbol = tick.get("symbol") or tick.get("symbol_name")
                    price = tick.get("ltp")
                    if price is None:
                        price = tick.get("last_traded_price")
                    timestamp = _tick_timestamp(tick)
                    volume = tick.get("vol_traded_today")
                    if volume is None:
                        volume = tick.get("volume")
                    if not symbol or price is None or timestamp is None:
                        diagnostics.inc("malformed_ticks")
                        continue
                    try:
                        tick_epoch = candles._epoch(timestamp)
                        price_value = float(price)
                        tick_age = time.time() - tick_epoch
                        if tick_epoch < feed_live_cutover_epoch - 30:
                            diagnostics.inc("startup_stale_tick_discarded")
                            continue
                        if (symbol not in levels_by_symbol or not math.isfinite(price_value)
                                or price_value <= 0 or tick_age > 300 or tick_age < -30):
                            diagnostics.inc("invalid_or_stale_ticks")
                            continue
                        latest_prices[symbol] = (price_value, tick_epoch)
                        previous_candle = candles.current.get(symbol)
                        previous_bucket = previous_candle.get("time") if previous_candle else None
                        closed = candles.update(symbol, timestamp, price_value, volume)
                        diagnostics.inc("valid_tick_updates")
                    except (TypeError, ValueError, OverflowError):
                        diagnostics.inc("malformed_ticks")
                        continue
                    if closed is None:
                        current_candle = candles.current.get(symbol)
                        if previous_bucket is None:
                            diagnostics.inc("live_candles_started")
                        elif current_candle and current_candle.get("time") != previous_bucket:
                            diagnostics.inc("partial_or_gap_candles_discarded")
                        else:
                            diagnostics.inc("ticks_accumulated_in_open_candle")
                        continue
                    diagnostics.inc("completed_bars")
                    diagnostics.inc_symbol(symbol, "completed_bars")
                    # Keep the persistent warm-up cache current across Render
                    # restarts; only completed bars are ever written.
                    pending_candle_cache.append((
                        symbol, str(instrument_map[symbol].get("security_id") or ""), closed
                    ))
                    if not in_session():
                        diagnostics.inc("outside_session")
                        continue
                    if entry_cutoff_passed():
                        diagnostics.inc("after_entry_cutoff")
                        continue
                    rows = list(candles.history[symbol])
                    if len(rows) < 80:
                        diagnostics.inc("insufficient_candle_history")
                        diagnostics.inc_symbol(symbol, "insufficient_candle_history")
                        continue
                    if symbol not in levels_by_symbol:
                        diagnostics.inc("missing_valid_levels")
                        diagnostics.inc_symbol(symbol, "missing_valid_levels")
                        continue
                    frame = pd.DataFrame(rows).set_index("time")[
                        ["open", "high", "low", "close", "volume"]
                    ].astype(float)
                    if symbol not in restored_b_setup_symbols:
                        persisted_b = await asyncio.to_thread(db.load_setups_for_symbol, "4B", symbol)
                        restored_b = engine_b.restore_symbol_state(symbol, frame, persisted_b)
                        current_b_state = engine_b.export_symbol_state(symbol)
                        if current_b_state != persisted_b:
                            await asyncio.to_thread(db.save_setups_for_symbol, "4B", symbol, current_b_state)
                        saved_b_setup_state[symbol] = current_b_state
                        restored_b_setup_symbols.add(symbol)
                        if restored_b:
                            log.info("Restored %d active Engine B setups for %s", restored_b, symbol)
                    if symbol not in restored_setup_symbols:
                        persisted = await asyncio.to_thread(db.load_setups_for_symbol, "4A", symbol)
                        restored = engine_a.restore_symbol_state(symbol, frame, persisted)
                        current_state = engine_a.export_symbol_state(symbol)
                        if current_state != persisted:
                            await asyncio.to_thread(db.save_setups_for_symbol, "4A", symbol, current_state)
                        saved_setup_state[symbol] = current_state
                        restored_setup_symbols.add(symbol)
                        if restored:
                            log.info("Restored %d active Engine A setups for %s", restored, symbol)
                    frame = add_indicators(frame)
                    is_index = symbol.endswith("-INDEX")
                    # Gate only on fields the Group 4 engines actually consume.
                    # TOD RVOL is computed from raw completed-candle volume inside each engine.
                    required_indicators = [
                        "atr14", "adx14", "ema9", "ema21", "ema50",
                        "plus_di", "minus_di", "rsi14", "macd_hist",
                        "bb_width_percentile_100", "candle_body_pct", "close_position",
                        "atr14_expanding", "bb_width_expanding", "bb_squeeze_release",
                    ]
                    if not is_index:
                        required_indicators.append("vwap")
                    recent_indicators = frame.iloc[-2:][required_indicators]
                    if not all(math.isfinite(float(value)) for value in recent_indicators.to_numpy().ravel()):
                        diagnostics.inc("indicator_warmup_or_non_finite")
                        diagnostics.inc_symbol(symbol, "indicator_warmup_or_non_finite")
                        continue
                    engine_a_before = {
                        key: copy.deepcopy(setup) for key, setup in engine_a.active.items()
                        if key[0] == symbol
                    }
                    try:
                        signal_a = engine_a.evaluate(symbol, frame, levels_by_symbol[symbol])
                    except Exception:
                        for key in [key for key in engine_a.active if key[0] == symbol]:
                            engine_a.active.pop(key, None)
                        engine_a.active.update(engine_a_before)
                        engine_a.last_evaluated_bar.pop(symbol, None)
                        signal_a = None
                        engine_a.last_reasons = {"evaluation_error": 1}
                        diagnostics.inc("engine_a_evaluation_errors")
                        diagnostics.inc_symbol(symbol, "engine_a_evaluation_errors")
                        log.exception("Engine 4A evaluation failed for %s", symbol)
                    diagnostics.inc("engine_a_evaluations")
                    diagnostics.inc_symbol(symbol, "engine_a_evaluations")
                    diagnostics.inc("engine_a_no_setup" if signal_a is None else "engine_a_candidate")
                    if signal_a is None:
                        for reason, count in engine_a.last_reasons.items():
                            diagnostics.inc(f"engine_a_no_setup_reason_{reason}", count)
                            diagnostics.inc_symbol(symbol, f"engine_a_no_setup_reason_{reason}", count)
                    engine_b_before = {
                        key: copy.deepcopy(setup) for key, setup in engine_b.active.items()
                        if key[0] == symbol
                    }
                    try:
                        signal_b = engine_b.evaluate(symbol, frame, levels_by_symbol[symbol])
                    except Exception:
                        for key in [key for key in engine_b.active if key[0] == symbol]:
                            engine_b.active.pop(key, None)
                        engine_b.active.update(engine_b_before)
                        engine_b.last_evaluated_bar.pop(symbol, None)
                        signal_b = None
                        engine_b.last_reasons = {"evaluation_error": 1}
                        diagnostics.inc("engine_b_evaluation_errors")
                        diagnostics.inc_symbol(symbol, "engine_b_evaluation_errors")
                        log.exception("Engine 4B evaluation failed for %s", symbol)
                    diagnostics.inc("engine_b_evaluations")
                    diagnostics.inc_symbol(symbol, "engine_b_evaluations")
                    diagnostics.inc("engine_b_no_setup" if signal_b is None else "engine_b_candidate")
                    if signal_b is None:
                        for reason, count in engine_b.last_reasons.items():
                            diagnostics.inc(f"engine_b_no_setup_reason_{reason}", count)
                            diagnostics.inc_symbol(symbol, f"engine_b_no_setup_reason_{reason}", count)
                    signals = (signal_a, signal_b)
                    for signal in signals:
                        if not signal:
                            continue
                        signal["candidate_id"] = diagnostics.candidate_id(signal)
                        engine_key = f'engine_{signal["engine"].lower()}'
                        minimum_score = minimum_engine_score(signal["engine"], cfg.min_score)
                        if signal["score"] < minimum_score:
                            diagnostics.inc(f"{engine_key}_reject_score")
                            diagnostics.reject(signal, f"score {signal['score']} below minimum {minimum_score}")
                            continue
                        if signal["grade"] not in {"CONFIRMED", "HIGH_PRIORITY"}:
                            diagnostics.inc(f"{engine_key}_reject_grade")
                            diagnostics.reject(signal, f"grade {signal['grade']} is not CONFIRMED or HIGH_PRIORITY")
                            continue
                        diagnostics.inc(f"{engine_key}_qualified")
                        if all(k in signal for k in ("stop", "t1", "t2", "t3")):
                            risk = abs(float(signal["entry"]) - float(signal["stop"]))
                            rr = abs(float(signal["t2"]) - float(signal["entry"])) / risk if risk else 0
                            if not math.isfinite(risk) or risk <= 0 or rr < cfg.min_rr:
                                risk_plan, rejection = None, "strategy stop/target failed risk-reward validation"
                            else:
                                risk_plan, rejection = ({
                                    "stop": round(float(signal["stop"]), 2),
                                    "t1": round(float(signal["t1"]), 2),
                                    "t2": round(float(signal["t2"]), 2),
                                    "t3": round(float(signal["t3"]), 2),
                                    "risk": round(risk, 2), "rr_t2": round(rr, 2),
                                    "basis": "Group 4 underlying structure; signal-only",
                                }, None)
                        else:
                            risk_plan, rejection = _risk_payload(signal, cfg, frame)
                        if rejection:
                            diagnostics.inc(f"{engine_key}_reject_risk")
                            diagnostics.reject(signal, rejection)
                            diagnostics.inc(f"{engine_key}_risk_{rejection.split()[0].lower().replace('/', '_')}")
                            log.info("Signal rejected %s %s: %s",
                                     signal["engine"], symbol, rejection)
                            continue
                        diagnostics.inc(f"{engine_key}_risk_passed")
                        # Use a fresh underlying tick for strike selection, not the
                        # older completed-candle close. Fail closed when the spot is stale.
                        live_spot = latest_prices.get(symbol)
                        if live_spot is None or time.time() - live_spot[1] > 30:
                            diagnostics.inc(f"{engine_key}_reject_stale_underlying_spot")
                            diagnostics.reject(signal, "no underlying tick in the last 30s")
                            continue
                        diagnostics.inc(f"{engine_key}_spot_fresh")
                        # KotakOptionSelector applies the documented 3-second
                        # unique-request throttle internally; cached chains are
                        # reused immediately without delaying strategy evaluation.
                        try:
                            option = await asyncio.to_thread(
                                option_selector.select, symbol, signal["direction"],
                                live_spot[0], 5
                            )
                        except RateLimitedError as exc:
                            # Keep the feed and candles alive; the gate suppresses further requests.
                            diagnostics.inc(f"{engine_key}_option_rate_limited")
                            diagnostics.reject(signal, str(exc))
                            continue
                        except Exception as exc:
                            diagnostics.inc(f"{engine_key}_option_api_error")
                            diagnostics.reject(signal, f"option-chain error: {str(exc)[:200]}")
                            log.exception("Option-chain selection failed for %s", symbol)
                            if is_auth_error(message=str(exc)):
                                raise
                            continue
                        if option is None:
                            diagnostics.inc(f"{engine_key}_reject_option_liquidity")
                            diagnostics.reject(signal, f"no eligible option contract: {getattr(option_selector, 'last_rejections', {})}")
                            for reason, count in getattr(option_selector, "last_rejections", {}).items():
                                diagnostics.inc(f"{engine_key}_option_reject_{reason.lower().replace('/', '_').replace(' ', '_')}", count)
                            log.info("Signal rejected %s %s: option_rejections=%s",
                                     signal["engine"], symbol,
                                     getattr(option_selector, "last_rejections", {}))
                            continue
                        diagnostics.inc(f"{engine_key}_option_selected")
                        signal["risk_plan"] = risk_plan
                        signal["option"] = {
                            "symbol": option.symbol, "option_type": option.option_type,
                            "strike": option.strike, "expiry": option.expiry,
                            "bid": option.bid, "ask": option.ask, "ltp": option.ltp,
                            "volume": option.volume, "oi": option.oi,
                            "security_id": option.security_id, "lot_size": option.lot_size,
                        }
                        key = (f'G4:{signal["event_id"]}' if signal.get("event_id") else f'{signal["engine"]}:{symbol}:{signal["direction"]}:{signal["time"]}')
                        saved = await asyncio.to_thread(
                            db.save_signal_and_enqueue, key, signal,
                            enqueue=cfg.enable_telegram_alerts
                        )
                        if saved:
                            diagnostics.inc(f"{engine_key}_persisted")
                        else:
                            diagnostics.inc(f"{engine_key}_duplicate_signal_key")
                            diagnostics.reject(signal, "duplicate signal key; already persisted")
                        if saved and cfg.enable_telegram_alerts:
                            diagnostics.inc(f"{engine_key}_telegram_queued")
                            log.info("Signal queued for Telegram delivery candidate_id=%s key=%s",
                                     signal["candidate_id"], key)
                        elif saved and cfg.dry_run:
                            log.info("DRY_RUN validated signal candidate: %s", signal)
                    current_state = engine_a.export_symbol_state(symbol)
                    if current_state != saved_setup_state.get(symbol, []):
                        await asyncio.to_thread(db.save_setups_for_symbol, "4A", symbol, current_state)
                        saved_setup_state[symbol] = current_state
                    current_b_state = engine_b.export_symbol_state(symbol)
                    if current_b_state != saved_b_setup_state.get(symbol, []):
                        await asyncio.to_thread(db.save_setups_for_symbol, "4B", symbol, current_b_state)
                        saved_b_setup_state[symbol] = current_b_state
            except Exception as exc:
                diagnostics.inc("tick_processing_errors")
                log.exception("Tick processing failed")
                if find_rate_limit(exc) or is_auth_error(message=str(exc)):
                    raise
            finally:
                # One queue.get() was performed for every item in this batch.
                # Balance unfinished-task accounting for the complete batch.
                for _ in messages:
                    queue.task_done()
                if pending_candle_cache:
                    try:
                        await asyncio.to_thread(db.save_market_candles_batch, pending_candle_cache)
                        diagnostics.inc("candle_cache_batch_writes")
                        diagnostics.inc("candle_cache_bars_batched", len(pending_candle_cache))
                        for cached_symbol, _, _ in pending_candle_cache:
                            diagnostics.inc_symbol(cached_symbol, "candle_cache_persisted")
                    except Exception:
                        diagnostics.inc("candle_cache_batch_write_errors")
                        for cached_symbol, _, _ in pending_candle_cache:
                            diagnostics.inc_symbol(cached_symbol, "candle_cache_write_errors")
                        log.exception("Completed-candle cache batch persistence failed")
                        raise
            _flush_diagnostics_if_due()
    finally:
        # Cleanup is centralized so a feed-stop failure cannot skip outbox
        # cancellation/join and race asyncio executor shutdown.
        await _stop_feed_and_tasks(feed, outbox_task, startup_drain_task)


if __name__ == "__main__":
    asyncio.run(run())
