import requests
from collections.abc import Mapping


class Telegram:
    def __init__(self, token, chat):
        self.token, self.chat = (token or "").strip(), (chat or "").strip()
        self.session = requests.Session()

    def verify(self):
        """Check token and chat with read-only calls (getMe/getChat). Sends no message."""
        if not self.token or not self.chat:
            return {"ok": False, "error": "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set"}
        for method, params in (("getMe", {}), ("getChat", {"chat_id": self.chat})):
            try:
                response = self.session.get(
                    f"https://api.telegram.org/bot{self.token}/{method}", params=params, timeout=10)
                payload = response.json()
            except (requests.RequestException, ValueError):
                return {"ok": False, "error": f"{method}: transport failure (details redacted)"}
            if not isinstance(payload, Mapping) or payload.get("ok") is not True:
                if method == "getMe" and getattr(response, "status_code", None) == 401:
                    detail = ("HTTP 401: Telegram rejected the bot token. Check the current BotFather token; "
                              "the token must not include the API URL's literal 'bot' prefix.")
                else:
                    detail = payload.get("description", "rejected") if isinstance(payload, Mapping) else "invalid JSON response"
                return {"ok": False, "error": f"{method}: {detail}"}
        return {"ok": True, "error": None}

    def send(self, signal):
        if not self.token or not self.chat:
            raise RuntimeError("Telegram credentials are not configured")
        side = "BUY CALL" if signal["direction"] == "LONG" else "BUY PUT"
        plan = signal.get("risk_plan") or {}
        option = signal.get("option") or {}
        lines = [
            "NSE F&O — BREAKOUT SIGNAL",
            f"Signal: {side}",
            f"Underlying: {signal['symbol']}",
            f"Engine: {signal['engine']} | 5M | Score: {signal['score']}/100 ({signal['grade']})",
            f"Candidate ID: {signal.get('candidate_id', 'n/a')}",
            f"Underlying entry: {signal['entry']:.2f}",
            f"Level: {signal['level']:.2f}",
        ]
        if option:
            lines.extend([
                f"Option: {option['symbol']} ({option['option_type']})",
                f"Expiry: {option['expiry']} | Strike: {option['strike']:.2f} | Lot: {option['lot_size']}",
                f"Option bid/ask: {option['bid']:.2f}/{option['ask']:.2f} | LTP: {option['ltp']:.2f}",
            ])
        if plan:
            lines.extend([
                f"Underlying SL: {plan['stop']:.2f}",
                f"Underlying T1/T2/T3: {plan['t1']:.2f} / {plan['t2']:.2f} / {plan['t3']:.2f}",
                f"Underlying risk: {plan['risk']:.2f}",
            ])
        if signal.get("holding_window_minutes"):
            lines.extend([
                f"Holding objective: {signal['holding_window_minutes']} minutes",
                f"Review after: {int(signal.get('review_after_minutes', 30))} minutes",
                f"Time stop: {int(signal.get('time_stop_minutes', 60))} minutes from your actual fill",
                "Exit earlier if the underlying stop or setup structure fails.",
                "After T1, reassess continuation and risk; targets are not guaranteed.",
            ])
        lines.extend([f"Time: {signal['time']}", "Signal only. No orders are placed; no position is monitored."])
        try:
            response = self.session.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={"chat_id": self.chat, "text": "\n".join(lines)},
                timeout=12,
            )
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException:
            # requests exceptions include the full URL, which contains the bot token.
            raise RuntimeError("Telegram transport failure (details redacted)") from None
        if not isinstance(payload, Mapping) or payload.get("ok") is not True:
            detail = payload.get("description", "unknown error") if isinstance(payload, Mapping) else "invalid JSON response"
            raise RuntimeError(f"Telegram rejected message: {detail}")
        result = payload.get("result")
        message_id = result.get("message_id") if isinstance(result, Mapping) else None
        if type(message_id) is not int or message_id <= 0:
            raise RuntimeError("Telegram response did not include a valid message_id")
        return message_id
