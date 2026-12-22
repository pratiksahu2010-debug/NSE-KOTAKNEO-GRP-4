import base64
import json
import time
from datetime import datetime, timezone

import pytest

from bot.kotak_auth import KotakTokenManager


def _token(expires_in=3600):
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": time.time() + expires_in}).encode()
    ).decode().rstrip("=")
    return f"header.{payload}.signature"


class FakeStore:
    def __init__(self):
        self.saved = []

    def save_kotak_access_token(self, token, expires_at):
        self.saved.append((token, expires_at))


class FakeClient:
    def __init__(self, token):
        self.token = token
        self.login_calls = 0
        self.validate_calls = 0

    def totp_login(self, **kwargs):
        self.login_calls += 1
        return {"data": {"status": "success"}}

    def totp_validate(self, **kwargs):
        self.validate_calls += 1
        return {"data": {"status": "success", "token": self.token}}


def _manager(factory, store=None):
    return KotakTokenManager(
        "consumer", "+919999999999", "ABCD1234", "123456", "JBSWY3DPEHPK3PXP",
        store=store, client_factory=factory,
    )


def test_session_is_reused_in_process_until_refresh_window():
    store = FakeStore()
    clients = []

    def factory(**kwargs):
        client = FakeClient(_token())
        clients.append(client)
        return client

    manager = _manager(factory, store)
    first = manager.ensure_token()
    second = manager.ensure_token()

    assert first == second
    assert len(clients) == 1
    assert clients[0].login_calls == 1
    assert clients[0].validate_calls == 1
    assert len(store.saved) == 1


def test_session_refreshes_before_expiry_and_persists_new_token():
    store = FakeStore()
    tokens = iter([_token(), _token(expires_in=7200)])
    clients = []

    def factory(**kwargs):
        client = FakeClient(next(tokens))
        clients.append(client)
        return client

    manager = _manager(factory, store)
    first = manager.ensure_token()
    manager.expires_at = datetime.fromtimestamp(
        time.time() + 120, timezone.utc
    )
    second = manager.ensure_token()

    assert first != second
    assert len(clients) == 2
    assert len(store.saved) == 2
    assert manager.client is clients[1]


def test_force_refresh_creates_new_authenticated_client():
    clients = []

    def factory(**kwargs):
        client = FakeClient(_token())
        clients.append(client)
        return client

    manager = _manager(factory)
    manager.ensure_token()
    manager.ensure_token(force_refresh=True)

    assert len(clients) == 2
    assert manager.client is clients[1]


def test_invalid_credentials_fail_before_network_call():
    called = []

    def factory(**kwargs):
        called.append(True)
        return FakeClient(_token())

    manager = KotakTokenManager("", "", "", "", "", client_factory=factory)

    with pytest.raises(RuntimeError, match="KOTAK_CONSUMER_KEY"):
        manager.ensure_token()

    assert called == []
