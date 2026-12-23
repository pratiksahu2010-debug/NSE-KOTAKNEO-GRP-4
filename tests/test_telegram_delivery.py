import pytest

from bot.telegram import Telegram


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def post(self, url, json, timeout):
        self.calls.append((url, json, timeout))
        return FakeResponse(self.payload)


def sample_signal():
    return {
        "direction": "LONG",
        "symbol": "NSE:TEST-EQ",
        "engine": "A",
        "score": 85,
        "grade": "CONFIRMED",
        "entry": 100.0,
        "level": 99.0,
        "time": "2026-12-21T10:00:00+05:30",
        "candidate_id": "a1b2c3d4e5f60718",
        "option": {},
        "risk_plan": {},
    }


def test_telegram_send_returns_acknowledged_message_id():
    telegram = Telegram("token", "chat")
    telegram.session = FakeSession({
        "ok": True,
        "result": {"message_id": 731, "chat": {"id": 1}},
    })

    message_id = telegram.send(sample_signal())

    assert message_id == 731
    assert "Candidate ID: a1b2c3d4e5f60718" in telegram.session.calls[0][1]["text"]


def test_telegram_send_rejects_success_payload_without_message_id():
    telegram = Telegram("token", "chat")
    telegram.session = FakeSession({"ok": True, "result": {}})

    with pytest.raises(RuntimeError, match="message_id"):
        telegram.send(sample_signal())


def test_telegram_send_surfaces_broker_rejection_without_leaking_token():
    telegram = Telegram("secret-token", "chat")
    telegram.session = FakeSession({"ok": False, "description": "chat not found"})

    with pytest.raises(RuntimeError, match="chat not found") as error:
        telegram.send(sample_signal())

    assert "secret-token" not in str(error.value)


def test_telegram_signal_includes_manual_holding_window_and_time_stop():
    signal = sample_signal()
    signal.update({
        "holding_window_minutes": "30-60",
        "review_after_minutes": 30,
        "time_stop_minutes": 60,
        "time_stop_basis": "from manual fill",
    })
    telegram = Telegram("token", "chat")
    telegram.session = FakeSession({
        "ok": True, "result": {"message_id": 732, "chat": {"id": 1}},
    })
    telegram.send(signal)
    message = telegram.session.calls[0][1]["text"]
    assert "Holding objective: 30-60 minutes" in message
    assert "Review after: 30 minutes" in message
    assert "Time stop: 60 minutes from your actual fill" in message
    assert "no position is monitored" in message
