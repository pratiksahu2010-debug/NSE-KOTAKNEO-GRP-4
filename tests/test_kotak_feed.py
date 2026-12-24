import asyncio
import time

import pytest

from bot.kotak_feed import KotakFeed


def test_wait_until_subscribed_does_not_confuse_connected_with_subscribed():
    async def scenario():
        feed = KotakFeed(object(), [], asyncio.Queue())
        feed.connected.set()

        waiter = asyncio.create_task(feed.wait_until_subscribed(timeout=1, poll_interval=0.01))
        await asyncio.sleep(0.04)
        assert not waiter.done(), "connected must not be treated as subscription completion"

        feed.subscription_requested.set()
        result = await waiter
        assert result["subscription_requested"] is True

    asyncio.run(scenario())


def test_wait_until_subscribed_surfaces_sdk_error():
    async def scenario():
        feed = KotakFeed(object(), [], asyncio.Queue())
        feed.subscription_error = "SubscriptionError: broker rejected token"
        with pytest.raises(RuntimeError, match="broker rejected token"):
            await feed.wait_until_subscribed(timeout=0.2)

    asyncio.run(scenario())


def test_sfeed_uses_one_batched_stock_call_and_separate_index_call():
    async def scenario():
        class FakeWebSocket:
            def __init__(self):
                self.stock_calls = []
                self.index_calls = []
                self.trading_symbols = {f"nse_cm|{i}": f"S{i}-EQ" for i in range(98)}
                self.trading_symbols["nse_cm|Nifty 50"] = "NIFTY50-INDEX"
                self.trading_symbols["nse_cm|Nifty Bank"] = "NIFTYBANK-INDEX"
                self.subscription_count = 100

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def subscribe_scrips(self, tokens):
                self.stock_calls.append(list(tokens))

            async def subscribe_index(self, tokens):
                self.index_calls.append(list(tokens))

            def __aiter__(self):
                return self

            async def __anext__(self):
                await asyncio.sleep(3600)
                raise StopAsyncIteration

        class FakeClient:
            def __init__(self, websocket):
                self.websocket = websocket
                self.websocket_options = None

            def create_websocket(self, **kwargs):
                self.websocket_options = kwargs
                return self.websocket

        instruments = [
            {
                "symbol": f"NSE:S{i}-EQ",
                "security_id": str(i),
                "exchange_segment": "nse_cm",
                "instrument_type": "EQ",
            }
            for i in range(98)
        ]
        instruments.extend([
            {
                "symbol": "NSE:NIFTY50-INDEX",
                "security_id": "26000",
                "exchange_segment": "nse_cm",
                "instrument_type": "INDEX",
                "underlying": "NIFTY",
            },
            {
                "symbol": "NSE:NIFTYBANK-INDEX",
                "security_id": "26009",
                "exchange_segment": "nse_cm",
                "instrument_type": "INDEX",
                "underlying": "BANKNIFTY",
            },
        ])

        websocket = FakeWebSocket()
        feed = KotakFeed(FakeClient(websocket), instruments, asyncio.Queue())
        feed._loop = asyncio.get_running_loop()
        task = asyncio.create_task(feed._consume())
        try:
            metrics = await feed.wait_until_subscribed(timeout=1)
            assert len(websocket.stock_calls) == 1
            assert len(websocket.stock_calls[0]) == 98
            assert len(websocket.index_calls) == 1
            assert len(websocket.index_calls[0]) == 2
            assert metrics["subscription_ack_count"] == 100
            assert metrics["subscription_ack_status"] == "ack_received"
            assert metrics["subscription_ack_missing"] == []
            assert feed.client.websocket_options == {
                "reconnect_delay": 5,
                "max_reconnect_attempts": 5,
                "max_connect_retries": 3,
                "ping_interval": 20,
                "ack_wait_timeout": 5.0,
            }
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_feed_health_requires_a_real_first_tick():
    feed = KotakFeed(object(), [], asyncio.Queue())
    feed.connected.set()
    feed.subscription_ack_status = "ack_received"
    feed.subscription_ack_count = 100
    feed.last_tick_epoch = 1_800_000_000
    assert not feed.is_healthy(now=1_800_000_000)

    feed.first_tick_count = 1
    assert feed.is_healthy(now=1_800_000_000)


def test_epoch_accepts_sdk_iso_timestamp():
    from datetime import datetime, timezone

    stamp = datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc).isoformat()
    assert KotakFeed._epoch(stamp) == datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc).timestamp()


def test_feed_refuses_to_start_duplicate_worker():
    feed = KotakFeed(object(), [], asyncio.Queue())

    class AliveThread:
        def is_alive(self):
            return True

    feed._thread = AliveThread()
    with pytest.raises(RuntimeError, match="previous worker is alive"):
        feed.start(asyncio.new_event_loop())


def test_feed_metrics_track_queue_pressure_and_callback_dispatch_lag():
    import time

    async def scenario():
        queue = asyncio.Queue(maxsize=2)
        feed = KotakFeed(object(), [], queue)
        assert feed._reserve_pending()
        feed._put({"symbol": "TEST", "_callback_scheduled_monotonic": time.monotonic() - 0.02})

        metrics = feed.metrics()
        assert metrics["queue_size"] == 1
        assert metrics["queue_capacity"] == 2
        assert metrics["queue_high_watermark"] == 1
        assert metrics["pending_callbacks"] == 0
        assert metrics["pending_callbacks_high_watermark"] == 1
        assert metrics["last_callback_dispatch_lag_seconds"] >= 0.01
        assert metrics["max_callback_dispatch_lag_seconds"] >= metrics["last_callback_dispatch_lag_seconds"]

    asyncio.run(scenario())


def test_feed_metrics_report_per_symbol_receive_age():
    import time

    feed = KotakFeed(object(), [{"symbol": "NSE:TEST-EQ", "security_id": "1"}], asyncio.Queue())
    with feed._lock:
        feed._symbol_last_receive_monotonic["NSE:TEST-EQ"] = time.monotonic() - 1.0

    metrics = feed.metrics()
    assert metrics["symbol_tick_age_seconds"]["NSE:TEST-EQ"] >= 0.9


def test_feed_health_fails_closed_when_queue_backlog_is_stale():
    import time

    queue = asyncio.Queue(maxsize=10)
    feed = KotakFeed(object(), [], queue)
    feed.connected.set()
    feed.first_tick_count = 1
    feed.last_tick_epoch = time.time()
    queue.put_nowait({"symbol": "TEST", "_queued_monotonic": time.monotonic() - 8.0})

    metrics = feed.metrics()
    assert metrics["oldest_queue_age_seconds"] >= 7.9
    assert not feed.is_healthy(max_queue_age=5.0)


def test_feed_health_fails_closed_when_queue_size_exceeds_safe_bound():
    import time

    queue = asyncio.Queue(maxsize=10)
    feed = KotakFeed(object(), [], queue)
    feed.connected.set()
    feed.first_tick_count = 1
    feed.last_tick_epoch = time.time()
    for index in range(3):
        queue.put_nowait({"symbol": str(index), "_queued_monotonic": time.monotonic()})

    assert not feed.is_healthy(max_queue_size=2)


def test_feed_metrics_measure_queue_residence_time_and_strip_internal_metadata():
    import time

    feed = KotakFeed(object(), [], asyncio.Queue(maxsize=2))
    tick = {"symbol": "TEST", "_queued_monotonic": time.monotonic() - 0.02}
    wait = feed.record_dequeued(tick)

    assert wait >= 0.01
    assert "_queued_monotonic" not in tick
    metrics = feed.metrics()
    assert metrics["queue_dequeued_count"] == 1
    assert metrics["last_queue_wait_seconds"] >= 0.01
    assert metrics["max_queue_wait_seconds"] >= metrics["last_queue_wait_seconds"]


def test_queue_full_releases_pending_slot_and_records_drop():
    async def scenario():
        queue = asyncio.Queue(maxsize=1)
        queue.put_nowait({"symbol": "already-full"})
        feed = KotakFeed(object(), [], queue, max_pending_callbacks=1)
        assert feed._reserve_pending()
        feed._put({"symbol": "overflow"})

        metrics = feed.metrics()
        assert metrics["dropped_ticks"] == 1
        assert metrics["pending_callbacks"] == 0
        assert feed._reserve_pending(), "queue-full path must release the callback reservation"
        feed._release_pending()

    asyncio.run(scenario())



def test_feed_metrics_read_oldest_queue_item_without_scanning_backlog():
    from collections import deque

    class HeadOnlyDeque(deque):
        def __iter__(self):
            raise AssertionError("metrics must not scan or copy the full queue")

    queue = asyncio.Queue(maxsize=30000)
    feed = KotakFeed(object(), [], queue)
    now = time.monotonic()
    queue._queue = HeadOnlyDeque([
        {"symbol": "oldest", "_queued_monotonic": now - 7.0},
        *({"symbol": str(index), "_queued_monotonic": now - 6.0}
          for index in range(25000)),
    ])

    metrics = feed.metrics()

    assert metrics["queue_size"] == 25001
    assert metrics["oldest_queue_age_seconds"] >= 6.9
