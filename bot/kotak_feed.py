"""Kotak Neo v3 async SFeed bridged to the scanner's bounded asyncio queue."""
from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
from datetime import datetime, timezone

log = logging.getLogger("nse-fno.kotak-feed")


def _filter_sdk_logs_early():
    """Drop disabled SDK log records before structlog formats them.

    The SDK logs every SFeed packet at INFO. Without this, each tick runs the whole
    processor chain (timestamp, censoring) only to be discarded by the level check.
    """
    try:
        import structlog
        processors = list(structlog.get_config()["processors"])
        if structlog.stdlib.filter_by_level not in processors:
            structlog.configure(processors=[structlog.stdlib.filter_by_level, *processors])
    except Exception:
        log.warning("Could not enable early SDK log filtering", exc_info=True)


class KotakFeed:
    def __init__(self, client, instruments, queue, max_pending_callbacks=32768):
        self.client = client
        self.instruments = list(instruments)
        self.queue = queue
        self._symbol_by_token = {str(x["security_id"]): x["symbol"] for x in self.instruments}
        # Kotak accepts both numeric cash-master tokens and display names for indices.
        for item in self.instruments:
            if item.get("instrument_type") == "INDEX":
                underlying = str(item.get("underlying", "")).upper()
                aliases = {
                    "NIFTY": ("Nifty 50", "NIFTY 50"),
                    "BANKNIFTY": ("Nifty Bank", "NIFTY BANK"),
                }.get(underlying, ())
                for alias in aliases:
                    self._symbol_by_token[alias] = item["symbol"]
        self._expected_symbols = {x["symbol"] for x in self.instruments}
        self.connected = threading.Event()
        self.subscription_requested = threading.Event()
        self.subscription_ack_count = 0
        self.subscription_ack_status = None
        self.subscription_ack_missing = []
        self._expected_subscription_keys = set()
        self.first_tick_count = 0
        self.subscription_error = None
        self.dropped_ticks = 0
        self.stale_timestamp_count = 0
        self.invalid_timestamp_count = 0
        self.tick_count = 0
        self.last_tick_monotonic = None
        self.last_tick_epoch = None
        self.last_subscription_ok_epoch = None
        self.reconnect_count = 0
        self.gap_count = 0
        self.last_disconnect_reason = None
        self._symbol_tick_counts = {}
        self._symbol_last_tick_epoch = {}
        self._symbol_last_receive_monotonic = {}
        self._last_callback_dispatch_lag_seconds = None
        self._max_callback_dispatch_lag_seconds = 0.0
        self._last_queue_wait_seconds = None
        self._max_queue_wait_seconds = 0.0
        self._queue_dequeued_count = 0
        self._pending_callbacks = 0
        self._pending_callbacks_high_watermark = 0
        self._queue_high_watermark = 0
        self._unexpected_symbols = set()
        self._lock = threading.Lock()
        self._pending = threading.BoundedSemaphore(max(1, int(max_pending_callbacks)))
        self._loop = None
        self._feed_loop = None
        self._feed_task = None
        self._thread = None
        self._stop = threading.Event()
        self._ws = None

    @staticmethod
    def _epoch(value):
        if isinstance(value, (int, float)):
            return float(value) / 1000 if float(value) > 10_000_000_000 else float(value)
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.timestamp()

    @staticmethod
    def _exchange_timestamp_is_fresh(epoch, now=None, max_age_seconds=30.0, future_tolerance_seconds=30.0):
        """Validate exchange time; never replace an invalid/stale stamp with receipt time."""
        try:
            value = float(epoch)
        except (TypeError, ValueError, OverflowError):
            return False
        if not math.isfinite(value) or value <= 0:
            return False
        now = time.time() if now is None else float(now)
        age = now - value
        return -float(future_tolerance_seconds) <= age <= float(max_age_seconds)

    def _record_drop(self):
        with self._lock:
            self.dropped_ticks += 1
            count = self.dropped_ticks
        if count == 1 or count % 1000 == 0:
            log.error("Kotak SFeed queue overloaded; dropped_ticks=%d", count)

    def _reserve_pending(self):
        if not self._pending.acquire(blocking=False):
            return False
        with self._lock:
            self._pending_callbacks += 1
            self._pending_callbacks_high_watermark = max(
                self._pending_callbacks_high_watermark, self._pending_callbacks
            )
        return True

    def _release_pending(self):
        with self._lock:
            self._pending_callbacks = max(0, self._pending_callbacks - 1)
        self._pending.release()

    def _put(self, tick):
        try:
            scheduled = tick.pop("_callback_scheduled_monotonic", None)
            if scheduled is not None:
                lag = max(0.0, time.monotonic() - scheduled)
                with self._lock:
                    self._last_callback_dispatch_lag_seconds = lag
                    self._max_callback_dispatch_lag_seconds = max(
                        self._max_callback_dispatch_lag_seconds, lag
                    )
            tick["_queued_monotonic"] = time.monotonic()
            self.queue.put_nowait(tick)
            with self._lock:
                self._queue_high_watermark = max(self._queue_high_watermark, self.queue.qsize())
        except asyncio.QueueFull:
            self._record_drop()
        finally:
            self._release_pending()

    def record_dequeued(self, tick):
        """Record queue residence time and remove internal timing metadata."""
        if not isinstance(tick, dict):
            return None
        queued = tick.pop("_queued_monotonic", None)
        if queued is None:
            return None
        wait = max(0.0, time.monotonic() - queued)
        with self._lock:
            self._last_queue_wait_seconds = wait
            self._max_queue_wait_seconds = max(self._max_queue_wait_seconds, wait)
            self._queue_dequeued_count += 1
        return wait

    async def _consume(self):
        from neo_api_client.websocket.feed import WsToken, SFeedScrip, SFeedScripLite, SFeedIndex
        stock_tokens = []
        index_tokens = []
        expected_ack_keys = set()
        index_names = {
            "NIFTY": "Nifty 50",
            "BANKNIFTY": "Nifty Bank",
        }
        for item in self.instruments:
            segment = str(item.get("exchange_segment") or "nse_cm")
            if str(item.get("instrument_type", "")).upper() == "INDEX":
                underlying = str(item.get("underlying") or "").upper()
                index_name = index_names.get(underlying)
                if not index_name:
                    raise RuntimeError(
                        f"Unsupported Kotak index subscription for {item.get('symbol')}: "
                        f"underlying={underlying or 'missing'}"
                    )
                index_tokens.append(WsToken(segment, index_name))
                expected_ack_keys.add(f"{segment}|{index_name}".lower())
            else:
                token = str(item["security_id"])
                stock_tokens.append(WsToken(segment, token))
                expected_ack_keys.add(f"{segment}|{token}".lower())
        with self._lock:
            self._expected_subscription_keys = set(expected_ack_keys)
        _filter_sdk_logs_early()
        # Let the official SDK own transport recovery. v3.0.15 fixes SFeed
        # reconnect exhaustion, failed-resubscribe socket leaks, and close-vs-
        # reconnect races. The scanner watchdog remains the outer safety net.
        async with self.client.create_websocket(
            reconnect_delay=5,
            max_reconnect_attempts=5,
            max_connect_retries=3,
            ping_interval=20,
            ack_wait_timeout=5.0,
        ) as ws:
            self._ws = ws
            # The SDK reconnects silently; record it so partial candles are discarded.
            ws.on_disconnect = self._on_sdk_disconnect
            self.connected.set()
            # SFeed batches all tokens in one frame; 100 is below the 3,000-token cap.
            if stock_tokens:
                await ws.subscribe_scrips(stock_tokens)
            if index_tokens:
                # Kotak SFeed has a distinct subscribeIndices event and SFeedIndex
                # message type. Keep this separate from ordinary touch-line scrips.
                subscribe_index = getattr(ws, "subscribe_index", None)
                if not callable(subscribe_index):
                    raise RuntimeError("Installed Kotak SDK lacks SFeed subscribe_index support")
                await subscribe_index(index_tokens)
            # SDK subscribe methods wait for the server acknowledgement (up to ack_wait_timeout).
            trading_symbols = getattr(ws, "trading_symbols", {}) or {}
            ack_keys = {str(key).strip().lower() for key in trading_symbols} if isinstance(trading_symbols, dict) else set()
            ack_missing = sorted(expected_ack_keys - ack_keys)
            ack_count = len(ack_keys & expected_ack_keys)
            subscription_count = getattr(ws, "subscription_count", None)
            with self._lock:
                self.subscription_ack_count = ack_count
                self.subscription_ack_missing = ack_missing
                self.subscription_ack_status = "ack_received" if not ack_missing else "ack_partial"
            self.subscription_requested.set()
            log.info("Kotak SFeed subscription calls completed: stocks=%d indices=%d ack_symbols=%d/%d missing=%d subscription_count=%s",
                     len(stock_tokens), len(index_tokens), ack_count, len(expected_ack_keys),
                     len(ack_missing), subscription_count)
            if ack_missing:
                raise RuntimeError(f"Kotak SFeed subscription acknowledgement incomplete: {len(ack_missing)}/{len(expected_ack_keys)} missing; first={ack_missing[:5]}")
            async for message in ws:
                if self._stop.is_set():
                    break
                if not isinstance(message, (SFeedScrip, SFeedScripLite, SFeedIndex)):
                    continue
                token = str(getattr(message, "instrument_token", "") or "")
                keys = [token,
                        str(getattr(message, "trading_symbol", "") or ""),
                        str(getattr(message, "name", "") or "")]
                if isinstance(message, SFeedIndex):
                    # Index tokens can collide with equity tokens; match by name first.
                    keys = keys[1:] + keys[:1]
                symbol = next((self._symbol_by_token[k] for k in keys
                               if k in self._symbol_by_token), None)
                if not symbol:
                    with self._lock:
                        self._unexpected_symbols.add(token or "unknown")
                    continue
                raw_price = getattr(message, "last_traded_price", None)
                try:
                    price = float(raw_price)
                except (TypeError, ValueError, OverflowError):
                    continue
                if not math.isfinite(price) or price <= 0:
                    continue
                # Exchange timestamps are preferred; receipt time is not substituted
                # when the SDK message does not carry a valid exchange timestamp.
                raw_ts = (getattr(message, "last_update_time", None)
                          or getattr(message, "last_trade_time", None))
                if raw_ts is None:
                    # Do not manufacture exchange freshness from local receipt time.
                    continue
                try:
                    epoch = self._epoch(raw_ts)
                except (TypeError, ValueError, OverflowError, OSError):
                    continue
                if not math.isfinite(epoch) or epoch <= 0:
                    with self._lock:
                        self.invalid_timestamp_count += 1
                    continue
                if not self._exchange_timestamp_is_fresh(epoch):
                    with self._lock:
                        self.stale_timestamp_count += 1
                    continue
                tick = {
                    "type": "sf", "symbol": symbol, "ltp": float(price),
                    "volume": getattr(message, "volume_traded_today", None),
                    "timestamp": epoch, "exch_feed_time": epoch,
                    "_callback_scheduled_monotonic": time.monotonic(),
                }
                with self._lock:
                    self.tick_count += 1
                    self.last_tick_epoch = epoch
                    self.last_tick_monotonic = time.monotonic()
                    self._symbol_tick_counts[symbol] = self._symbol_tick_counts.get(symbol, 0) + 1
                    self._symbol_last_tick_epoch[symbol] = epoch
                    self._symbol_last_receive_monotonic[symbol] = self.last_tick_monotonic
                    if self.first_tick_count == 0:
                        self.first_tick_count = 1
                        self.last_subscription_ok_epoch = epoch
                if not self._reserve_pending():
                    self._record_drop()
                    continue
                try:
                    self._loop.call_soon_threadsafe(self._put, tick)
                except RuntimeError:
                    self._release_pending()
                    self._record_drop()
            if not self._stop.is_set():
                # Iteration ends only when the SDK has given up reconnecting.
                self.last_disconnect_reason = "SFeed stream ended: SDK reconnect attempts exhausted"
                log.error(self.last_disconnect_reason)
        self.connected.clear()

    def _on_sdk_disconnect(self):
        if not self._stop.is_set():
            with self._lock:
                self.gap_count += 1

    def _runner(self):
        loop = asyncio.new_event_loop()
        self._feed_loop = loop
        asyncio.set_event_loop(loop)
        try:
            self._feed_task = loop.create_task(self._consume())
            loop.run_until_complete(self._feed_task)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if not self._stop.is_set():
                self.subscription_error = f"{type(exc).__name__}: {str(exc)[:180]}"
                self.last_disconnect_reason = self.subscription_error
                log.exception("Kotak SFeed stopped: %s", self.subscription_error)
        finally:
            self.connected.clear()
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()
            self._feed_loop = None
            self._feed_task = None
            self._ws = None

    async def wait_until_subscribed(self, timeout=45, poll_interval=0.05):
        """Wait for SDK subscribe calls to finish, or surface the real failure."""
        deadline = time.monotonic() + max(0.1, float(timeout))
        while True:
            if self.subscription_error:
                raise RuntimeError(f"Kotak SFeed startup failed: {self.subscription_error}")
            if self.subscription_requested.is_set():
                metrics = self.metrics()
                if metrics["subscription_ack_missing"]:
                    raise RuntimeError(
                        "Kotak SFeed subscription acknowledgement incomplete: "
                        f"{len(metrics['subscription_ack_missing'])} symbols missing"
                    )
                return metrics
            thread = self._thread
            if thread is not None and not thread.is_alive() and not self.connected.is_set():
                raise RuntimeError("Kotak SFeed worker exited before subscriptions completed")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stage = "subscription acknowledgement" if self.connected.is_set() else "WebSocket connection"
                raise TimeoutError(f"Timed out waiting for Kotak SFeed {stage} after {timeout}s")
            await asyncio.sleep(min(float(poll_interval), remaining))

    def start(self, loop):
        if self._thread is not None and self._thread.is_alive():
            raise RuntimeError("Refusing to start a second Kotak WebSocket worker while the previous worker is alive")
        self._loop = loop
        self._stop.clear()
        self._thread = threading.Thread(target=self._runner, name="kotak-sfeed", daemon=True)
        self._thread.start()

    def restart(self, loop):
        self.stop()
        with self._lock:
            self.reconnect_count += 1
            self.subscription_ack_count = 0
            self.subscription_ack_status = None
            self.subscription_ack_missing = []
            self.first_tick_count = 0
            self.subscription_error = None
            self.last_tick_epoch = None
            self.last_tick_monotonic = None
            self._symbol_tick_counts.clear()
            self._symbol_last_tick_epoch.clear()
            self._symbol_last_receive_monotonic.clear()
            self._last_callback_dispatch_lag_seconds = None
            self._max_callback_dispatch_lag_seconds = 0.0
            # Keep pressure high-watermarks across reconnects; callbacks already
            # scheduled on the scanner loop must still release their slots.
            self._unexpected_symbols.clear()
        self.subscription_requested.clear()
        self.start(loop)

    def stop(self):
        self._stop.set()
        self.connected.clear()
        loop, task = self._feed_loop, self._feed_task
        if loop and task and not task.done():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                # A worker can finish and close its private event loop just
                # before stop() observes the stale loop/task references.
                log.debug("Kotak SFeed event loop already closed during stop")
        if self._thread and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=15)
            if self._thread.is_alive():
                raise RuntimeError("Kotak WebSocket worker did not stop within 15s; refusing unsafe reconnect")

    def metrics(self):
        with self._lock:
            observed = set(self._symbol_tick_counts)
            # asyncio.Queue stores queued items in a deque. Reading its current
            # entries here is observational only; queue mutation remains on the
            # scanner event loop. This exposes the age of the oldest pending tick.
            # asyncio.Queue is FIFO, and _queued_monotonic is assigned immediately
            # before each enqueue. The head is therefore the oldest pending tick.
            # Inspecting only the head keeps this hot-path metric O(1); copying and
            # scanning the full queue here made every scanner loop more expensive
            # precisely when the queue was under pressure.
            queued_items = getattr(self.queue, "_queue", ())
            oldest_item = queued_items[0] if queued_items else None
            now_mono = time.monotonic()
            oldest_queued_at = (
                oldest_item.get("_queued_monotonic")
                if isinstance(oldest_item, dict) else None
            )
            oldest_queue_age = (max(0.0, now_mono - oldest_queued_at)
                                if oldest_queued_at is not None else 0.0)
            return {
                "tick_count": self.tick_count,
                "last_tick_monotonic": self.last_tick_monotonic,
                "last_tick_epoch": self.last_tick_epoch,
                "last_subscription_ok_epoch": self.last_subscription_ok_epoch,
                "dropped_ticks": self.dropped_ticks,
                "stale_timestamp_count": self.stale_timestamp_count,
                "invalid_timestamp_count": self.invalid_timestamp_count,
                "queue_size": self.queue.qsize(),
                "oldest_queue_age_seconds": oldest_queue_age,
                "expected_symbols": len(self._expected_symbols),
                "symbols_seen": len(observed),
                "symbols_missing": sorted(self._expected_symbols - observed),
                "symbol_tick_counts": dict(self._symbol_tick_counts),
                "symbol_last_tick_epoch": dict(self._symbol_last_tick_epoch),
                "symbol_tick_age_seconds": {
                    symbol: max(0.0, time.monotonic() - received)
                    for symbol, received in self._symbol_last_receive_monotonic.items()
                },
                "pending_callbacks": self._pending_callbacks,
                "pending_callbacks_high_watermark": self._pending_callbacks_high_watermark,
                "queue_high_watermark": self._queue_high_watermark,
                "queue_capacity": self.queue.maxsize,
                "last_callback_dispatch_lag_seconds": self._last_callback_dispatch_lag_seconds,
                "max_callback_dispatch_lag_seconds": self._max_callback_dispatch_lag_seconds,
                "last_queue_wait_seconds": self._last_queue_wait_seconds,
                "max_queue_wait_seconds": self._max_queue_wait_seconds,
                "queue_dequeued_count": self._queue_dequeued_count,
                "unexpected_symbols": sorted(self._unexpected_symbols),
                "subscription_requested": self.subscription_requested.is_set(),
                "subscription_ack_count": self.subscription_ack_count,
                "subscription_ack_status": self.subscription_ack_status,
                "subscription_ack_missing": list(self.subscription_ack_missing),
                "first_tick_count": self.first_tick_count,
                "subscription_status": ("first_tick_received" if self.first_tick_count else
                                        "subscription_call_completed" if self.subscription_requested.is_set() else None),
                "first_tick_epoch": self.last_subscription_ok_epoch,
                "subscription_error": self.subscription_error,
                "reconnect_count": self.reconnect_count,
                "gap_count": self.gap_count,
                "last_disconnect_reason": self.last_disconnect_reason,
            }

    def is_healthy(self, max_tick_age=120, max_queue_age=5.0,
                   max_queue_size=2500, now=None):
        now = time.time() if now is None else now
        metrics = self.metrics()
        with self._lock:
            return bool(self.connected.is_set() and self.first_tick_count > 0
                        and self.last_tick_epoch is not None and now - self.last_tick_epoch <= max_tick_age
                        and self.dropped_ticks == 0
                        and metrics["oldest_queue_age_seconds"] <= max_queue_age
                        and metrics["queue_size"] <= max_queue_size)
