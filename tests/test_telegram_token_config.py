from bot.config import _telegram_token_from_env
from bot.telegram import Telegram


def test_telegram_token_normalizes_quotes_and_bot_api_prefix():
    assert _telegram_token_from_env(' "bot123456:AbCd_123" ') == "123456:AbCd_123"
    assert _telegram_token_from_env("123456:AbCd_123") == "123456:AbCd_123"


def test_telegram_token_normalization_does_not_change_token_body():
    token = "123456:bot_AbCd"
    assert _telegram_token_from_env(token) == token


class _Response:
    status_code = 401

    @staticmethod
    def json():
        return {"ok": False, "description": "Unauthorized"}


class _Session:
    @staticmethod
    def get(*args, **kwargs):
        return _Response()


def test_telegram_401_is_actionable_and_does_not_expose_token():
    token = "123456:secret_token_value"
    telegram = Telegram(token, "987654")
    telegram.session = _Session()

    result = telegram.verify()

    assert result["ok"] is False
    assert "HTTP 401" in result["error"]
    assert "BotFather" in result["error"]
    assert token not in result["error"]
