from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
import hashlib


def _now():
    return datetime.now(timezone.utc).isoformat()


class SignalDiagnostics:
    """Counters explaining completed-candle signal decisions.

    `counts` is the 5-minute log interval. `totals`, timestamps and the bounded
    list of rejected candidates survive reset() and feed /diagnostics.
    """

    def __init__(self):
        self.started_at = datetime.now(timezone.utc)
        self.counts = Counter()
        self.totals = Counter()
        self.last_seen = {}
        self.rejections = deque(maxlen=100)
        self.by_symbol = defaultdict(Counter)

    def inc(self, key, amount=1):
        key = str(key)
        self.counts[key] += int(amount)
        self.totals[key] += int(amount)
        self.last_seen[key] = _now()

    def inc_symbol(self, symbol, key, amount=1):
        """Count per-symbol pipeline progress without changing strategy decisions."""
        if not symbol:
            return
        self.by_symbol[str(symbol)][str(key)] += int(amount)

    @staticmethod
    def candidate_id(signal):
        identity = "|".join(str(signal.get(key, "")) for key in
                            ("engine", "symbol", "direction", "time"))
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]

    def reject(self, signal, reason):
        self.rejections.append({
            "at": _now(), "candidate_id": signal.get("candidate_id") or self.candidate_id(signal),
            "symbol": signal.get("symbol"), "engine": signal.get("engine"),
            "direction": signal.get("direction"), "candle": signal.get("time"),
            "score": signal.get("score"), "reason": reason,
        })

    def published(self):
        return {
            "totals": dict(sorted(self.totals.items())),
            "last_seen": dict(self.last_seen),
            "recent_rejections": list(self.rejections),
            "per_symbol": {symbol: dict(sorted(counts.items()))
                           for symbol, counts in sorted(self.by_symbol.items())},
        }

    def snapshot(self):
        return {
            "started_at": self.started_at.isoformat(),
            "counts": dict(sorted(self.counts.items())),
        }

    def render(self):
        if not self.counts:
            return "no completed-candle evaluations in interval"
        return " ".join(f"{key}={value}" for key, value in sorted(self.counts.items()))

    def reset(self):
        self.counts.clear()
        self.started_at = datetime.now(timezone.utc)
