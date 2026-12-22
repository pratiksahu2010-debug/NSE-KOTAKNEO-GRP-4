"""Kotak Neo v3 session manager with safe in-process reuse and proactive refresh.

The SDK's access_token constructor does not restore the authenticated edit token,
session id, data-center or feed URLs. Persisted JWTs are therefore expiry/rotation
markers only; a new process must perform the official TOTP + MPIN flow.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from datetime import datetime, timezone

import pyotp

log = logging.getLogger("nse-fno.kotak-auth")

DEFAULT_REFRESH_WINDOW_SECONDS = 300


def _jwt_expiry(token: str) -> datetime:
    parts = str(token).split(".")
    if len(parts) != 3:
        raise RuntimeError("Kotak returned a malformed session token")
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    claims = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    expiry = datetime.fromtimestamp(float(claims["exp"]), timezone.utc)
    if expiry <= datetime.now(timezone.utc):
        raise RuntimeError("Kotak returned an expired session token")
    return expiry


class KotakTokenManager:
    """Maintain one authenticated SDK client and refresh before JWT expiry."""

    def __init__(self, consumer_key, mobile_number, ucc, mpin, totp_secret,
                 store=None, client_factory=None,
                 refresh_window_seconds=DEFAULT_REFRESH_WINDOW_SECONDS):
        self.consumer_key = str(consumer_key or "").strip()
        self.mobile_number = str(mobile_number or "").strip()
        self.ucc = str(ucc or "").strip().upper()
        self.mpin = str(mpin or "").strip()
        self.totp_secret = str(totp_secret or "").replace(" ", "").strip()
        self.store = store
        self.client_factory = client_factory
        self.refresh_window_seconds = max(30, int(refresh_window_seconds))
        self.client = None
        self.token = None
        self.expires_at = None
        self._lock = threading.RLock()

    def configured(self):
        return all((self.consumer_key, self.mobile_number, self.ucc,
                    self.mpin, self.totp_secret))

    def ensure_session(self, force_refresh=False):
        # The scanner currently calls this from a worker thread. The lock also
        # prevents concurrent callers from submitting duplicate TOTP logins.
        with self._lock:
            return self._ensure_session_locked(force_refresh=force_refresh)

    def _ensure_session_locked(self, force_refresh=False):
        if not self.configured():
            raise RuntimeError(
                "Set KOTAK_CONSUMER_KEY, KOTAK_MOBILE_NUMBER, KOTAK_UCC, "
                "KOTAK_MPIN and KOTAK_TOTP_SECRET in Render"
            )
        if not re.fullmatch("[A-Z0-9]+", self.ucc):
            raise RuntimeError(
                "KOTAK_UCC must contain only letters and numbers; copy the Client Code from Kotak Neo Profile"
            )

        remaining = (
            (self.expires_at - datetime.now(timezone.utc)).total_seconds()
            if self.expires_at else 0
        )
        if (not force_refresh and self.client is not None and self.token
                and remaining > self.refresh_window_seconds):
            return self.token

        try:
            if self.client_factory is None:
                from neo_api_client import NeoAPI
                factory = NeoAPI
            else:
                factory = self.client_factory
            client = factory(
                consumer_key=self.consumer_key, environment="prod", timeout=20.0
            )
            totp = pyotp.TOTP(self.totp_secret)
            # Avoid submitting a code that is about to roll over.
            if totp.interval - (int(time.time()) % totp.interval) < 5:
                time.sleep(5)
            login = client.totp_login(
                mobile_number=self.mobile_number, ucc=self.ucc, totp=totp.now()
            )
            if not isinstance(login, dict) or not isinstance(login.get("data"), dict):
                raise RuntimeError("Kotak TOTP login returned an invalid response")
            if str(login["data"].get("status", "")).lower() != "success":
                raise RuntimeError("Kotak TOTP login was not successful")
            validated = client.totp_validate(mpin=self.mpin)
            data = validated.get("data") if isinstance(validated, dict) else None
            token = str((data or {}).get("token") or "").strip()
            if not data or str(data.get("status", "")).lower() != "success" or not token:
                raise RuntimeError("Kotak MPIN validation did not return a trade session")
            expiry = _jwt_expiry(token)

            # Publish the new client/session only after both authentication
            # steps and JWT validation have succeeded.
            if self.store is not None:
                self.store.save_kotak_access_token(token, expiry)
            self.client, self.token, self.expires_at = client, token, expiry
            log.info(
                "Kotak Neo session authenticated; expiry=%s; refresh_window_seconds=%d",
                expiry.isoformat(), self.refresh_window_seconds,
            )
            return token
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(
                f"Kotak Neo authentication failed ({type(exc).__name__})"
            ) from None

    def ensure_token(self, force_refresh=False):
        return self.ensure_session(force_refresh=force_refresh)

    def get_client(self):
        self.ensure_session()
        return self.client
