import asyncio

import main
from bot.telegram import Telegram


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


def sample_signal():
    return {
        "direction": "LONG", "symbol": "NSE:TEST-EQ", "engine": "A",
        "score": 85, "grade": "CONFIRMED", "entry": 100.0, "level": 99.0,
        "time": "2026-12-21T10:00:00+05:30",
        "candidate_id": "a1b2c3d4e5f60718", "option": {}, "risk_plan": {},
    }


def test_telegram_verify_reports_malformed_json_shape():
    telegram = Telegram("token", "chat")

    class FakeGetSession:
        def get(self, url, params, timeout):
            return FakeResponse(["unexpected", "payload"])

    telegram.session = FakeGetSession()
    result = telegram.verify()

    assert result["ok"] is False
    assert "invalid JSON response" in result["error"]


def test_outbox_delivery_persists_telegram_message_id():
    class FakeDb:
        def __init__(self):
            self.sent = None
            self.retried = None

        def claim_outbox(self):
            return {"id": 9, "attempts": 1, "payload": sample_signal()}

        def mark_outbox_sent(self, outbox_id, telegram_message_id):
            self.sent = (outbox_id, telegram_message_id)

        def retry_outbox(self, *args):
            self.retried = args

    class FakeTelegram:
        def send(self, payload):
            return 731

    db = FakeDb()
    asyncio.run(main._deliver_pending(db, FakeTelegram()))

    assert db.sent == (9, 731)
    assert db.retried is None


def test_outbox_delivery_retries_when_telegram_send_fails():
    class FakeDb:
        def __init__(self):
            self.retried = None

        def claim_outbox(self):
            return {"id": 10, "attempts": 2, "payload": sample_signal()}

        def mark_outbox_sent(self, *args):
            raise AssertionError("failed Telegram send must not mark outbox sent")

        def retry_outbox(self, *args):
            self.retried = args

    class FailedTelegram:
        def send(self, payload):
            raise RuntimeError("simulated transport error")

    db = FakeDb()
    asyncio.run(main._deliver_pending(db, FailedTelegram()))

    assert db.retried is not None
    assert db.retried[0] == 10
    assert "simulated transport error" in db.retried[2]



def test_outbox_blocking_worker_finishes_before_cancellation_returns():
    import threading

    async def scenario():
        started = threading.Event()
        finished = threading.Event()

        def blocking_call():
            started.set()
            # Deterministic handoff: cancellation must not return while this
            # worker is still using resources owned by the scanner process.
            finished.wait(timeout=2)
            finished.set()
            return 42

        task = asyncio.create_task(main._await_thread_call(blocking_call))
        while not started.is_set():
            await asyncio.sleep(0.001)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        finished.set()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert finished.is_set()

    asyncio.run(scenario())
