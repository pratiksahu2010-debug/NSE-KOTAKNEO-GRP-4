from dataclasses import dataclass, asdict
import math
from .scoring import score_setup, score_engine_a, score_engine_b, classify, classify_engine_a
from .structure import confirmed_pivots


@dataclass
class Setup:
    symbol: str
    direction: str
    level: float
    extreme: float
    trigger: float
    created_at: str
    created_index: int
    status: str = "WAIT_TRIGGER"
    sweep_score: float = 0.0
    reclaim_score: float = 0.0
    level_priority: float = 1.0


class PDHPDLReversal:
    """Engine A: selective intraday liquidity sweep/reclaim and confirmed reversal.

    Only completed bars are passed by the scanner. A setup is armed by a
    genuine sweep-and-reclaim candle, then requires a later close through that
    candle's opposite extreme. All level discovery uses information available
    at the current completed-bar index (no forward-looking pivots).
    """

    def __init__(self, max_wait_bars=6, swing_left=3, swing_right=3):
        self.active = {}
        self.max_wait_bars = int(max_wait_bars)
        self.swing_left = int(swing_left)
        self.swing_right = int(swing_right)
        self.last_reasons = {}

    def export_symbol_state(self, symbol):
        return [
            {"level_name": level_name, **asdict(setup)}
            for (setup_symbol, level_name, _), setup in self.active.items()
            if setup_symbol == symbol
        ]

    def restore_symbol_state(self, symbol, df, records):
        """Restore only complete, internally consistent setups still in the candle window."""
        restored = 0
        required = {"symbol", "direction", "level", "extreme", "trigger", "created_at",
                    "status", "sweep_score", "reclaim_score", "level_priority"}
        for record in records or []:
            try:
                if not isinstance(record, dict) or not required.issubset(record):
                    continue
                if str(record["symbol"]) != symbol or record["status"] != "WAIT_TRIGGER":
                    continue
                level_name = str(record["level_name"])
                created_at = str(record["created_at"])
                matches = [i for i, stamp in enumerate(df.index) if str(stamp) == created_at]
                if not matches:
                    continue
                direction = str(record["direction"])
                if direction not in {"LONG", "SHORT"}:
                    continue
                numeric = {name: float(record[name]) for name in
                           ("level", "extreme", "trigger", "sweep_score",
                            "reclaim_score", "level_priority")}
                if not all(math.isfinite(value) for value in numeric.values()):
                    continue
                if min(numeric["level"], numeric["extreme"], numeric["trigger"]) <= 0:
                    continue
                if not (0 < numeric["sweep_score"] <= 20 and
                        0 < numeric["reclaim_score"] <= 15 and 0 < numeric["level_priority"] <= 1):
                    continue
                if direction == "LONG" and numeric["trigger"] <= numeric["extreme"]:
                    continue
                if direction == "SHORT" and numeric["trigger"] >= numeric["extreme"]:
                    continue
                created_index = matches[-1]
                age = len(df) - 1 - created_index
                if age < 0 or age > self.max_wait_bars:
                    continue
                setup = Setup(symbol=symbol, direction=direction, level=numeric["level"],
                    extreme=numeric["extreme"], trigger=numeric["trigger"],
                    created_at=created_at, created_index=created_index, status="WAIT_TRIGGER",
                    sweep_score=numeric["sweep_score"], reclaim_score=numeric["reclaim_score"],
                    level_priority=numeric["level_priority"])
                self.active[(symbol, level_name, direction)] = setup
                restored += 1
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        return restored
    @staticmethod
    def _opening_range_levels(df):
        """Return 30-minute ORH/ORL only after all six opening bars are complete."""
        if len(df) < 6 or not hasattr(df.index, "date"):
            return {}
        stamp = df.index[-1]
        if (stamp.hour, stamp.minute) < (9, 40):
            return {}
        session = df[df.index.date == stamp.date()]
        opening = session[
            (session.index.hour == 9) &
            (session.index.minute >= 15) &
            (session.index.minute < 45)
        ]
        if len(opening) < 6:
            return {}
        return {"ORH": float(opening.high.max()), "ORL": float(opening.low.min())}

    def _candidate_levels(self, df, levels):
        # Level order is intentional: previous-day liquidity is primary;
        # opening range and recent confirmed swings are secondary; weekly
        # extremes are contextual and considered last.
        candidates = []
        for name, direction in (
            ("PDL", "LONG"), ("PDH", "SHORT"),
            ("ORL", "LONG"), ("ORH", "SHORT"),
        ):
            value = levels.get(name)
            if value is not None:
                try:
                    value = float(value)
                except (TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(value) and value > 0:
                    candidates.append((name, value, direction, 1.0 if name in {"PDL", "PDH"} else 0.9))

        pivots = confirmed_pivots(df, self.swing_left, self.swing_right)
        current_index = len(df) - 1
        recent = [p for p in pivots if 0 < current_index - p.index <= 48]
        for kind, direction in (("LOW", "LONG"), ("HIGH", "SHORT")):
            matching = [p for p in recent if p.kind == kind]
            for pivot in matching[-2:]:
                stamp = df.index[pivot.index]
                name = f"SWING_{kind}_{stamp.isoformat()}"
                candidates.append((name, float(pivot.price), direction, 0.85))

        for name, direction in (("PWL", "LONG"), ("PWH", "SHORT")):
            value = levels.get(name)
            if value is not None:
                try:
                    value = float(value)
                except (TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(value) and value > 0:
                    candidates.append((name, value, direction, 0.75))
        return candidates

    @staticmethod
    def _candle_quality(candle, direction, level, atr):
        high, low = float(candle.high), float(candle.low)
        open_, close = float(candle.open), float(candle.close)
        width = high - low
        if width <= 0 or atr <= 0:
            return None
        if direction == "LONG":
            depth_atr = (level - low) / atr
            wick = max(0.0, min(open_, close) - low)
            close_position = (close - low) / width
            directional_body = max(0.0, close - open_) / width
        else:
            depth_atr = (high - level) / atr
            wick = max(0.0, high - max(open_, close))
            close_position = (high - close) / width
            directional_body = max(0.0, open_ - close) / width
        wick_ratio = wick / width
        if not (0.05 <= depth_atr <= 0.75):
            return None
        # A sweep must reject the level with a meaningful wick and close back
        # through it, not merely touch it or finish at the candle midpoint.
        if wick_ratio < 0.20 or close_position < 0.60:
            return None
        depth_quality = max(0.0, 1.0 - abs(depth_atr - 0.30) / 0.45)
        wick_quality = min(1.0, wick_ratio / 0.50)
        close_quality = min(1.0, max(0.0, (close_position - 0.50) / 0.40))
        sweep_points = round(20 * (
            0.40 * depth_quality + 0.30 * wick_quality + 0.30 * close_quality
        ))
        reclaim_points = round(15 * (
            0.65 * close_quality + 0.35 * min(1.0, directional_body / 0.50)
        ))
        return depth_atr, sweep_points, reclaim_points

    def evaluate(self, symbol, df, levels, evidence_fn):
        reasons = {}

        def note(reason):
            reasons[reason] = reasons.get(reason, 0) + 1

        if len(df) < 60:
            self.last_reasons = {"insufficient_history": 1}
            return None
        c = df.iloc[-1]
        idx = len(df) - 1
        # Resolve setup age from stable timestamps, not rolling deque positions.
        for active_key, active_setup in list(self.active.items()):
            if active_key[0] != symbol:
                continue
            positions = [i for i, stamp in enumerate(df.index) if str(stamp) == active_setup.created_at]
            if not positions:
                self.active.pop(active_key, None)
                note("setup_expired_outside_history")
                continue
            active_setup.created_index = positions[-1]
            if idx - active_setup.created_index > self.max_wait_bars:
                self.active.pop(active_key, None)
                note("setup_expired")
        try:
            atr = float(c.atr14)
        except (AttributeError, TypeError, ValueError):
            atr = 0.0
        if not math.isfinite(atr) or atr <= 0:
            self.last_reasons = {"invalid_atr": 1}
            return None
        try:
            o, h, low, close = (float(c.open), float(c.high), float(c.low), float(c.close))
            if (not all(math.isfinite(v) and v > 0 for v in (o, h, low, close))
                    or h < max(o, close, low) or low > min(o, close, h)):
                self.last_reasons = {"invalid_ohlc": 1}
                return None
        except (AttributeError, TypeError, ValueError, OverflowError):
            self.last_reasons = {"invalid_ohlc": 1}
            return None

        dynamic_levels = dict(levels or {})
        dynamic_levels.update(self._opening_range_levels(df))
        candidates = self._candidate_levels(df, dynamic_levels)
        confirmed_signals = []

        for name, level, direction, priority in candidates:
            key = (symbol, name, direction)
            setup = self.active.get(key)
            if setup is None:
                if direction == "LONG":
                    swept = float(c.low) < level
                    reclaimed = float(c.close) > level
                else:
                    swept = float(c.high) > level
                    reclaimed = float(c.close) < level
                if not swept:
                    note("no_sweep")
                    continue
                if not reclaimed:
                    note("sweep_not_reclaimed")
                    continue
                quality = self._candle_quality(c, direction, level, atr)
                if quality is None:
                    note("sweep_rejection_quality_failed")
                    continue
                _, sweep_points, reclaim_points = quality
                trigger = float(c.high if direction == "LONG" else c.low)
                self.active[key] = Setup(
                    symbol=symbol,
                    direction=direction,
                    level=level,
                    extreme=float(c.low if direction == "LONG" else c.high),
                    trigger=trigger,
                    created_at=str(df.index[-1]),
                    created_index=idx,
                    sweep_score=float(sweep_points),
                    reclaim_score=float(reclaim_points),
                    level_priority=priority,
                )
                note("setup_armed")
                continue

            positions = [i for i, stamp in enumerate(df.index) if str(stamp) == setup.created_at]
            if not positions:
                self.active.pop(key, None)
                note("setup_expired_outside_history")
                continue
            setup.created_index = positions[-1]
            age = idx - setup.created_index
            if age <= 0:
                note("awaiting_later_confirmation")
                continue
            if age > self.max_wait_bars:
                self.active.pop(key, None)
                note("setup_expired")
                continue

            # Confirmation must be on a later completed candle and close beyond
            # the sweep candle's far edge. Require directional body as well.
            if direction == "LONG":
                structure_ok = float(c.close) > setup.trigger and float(c.close) > float(c.open)
            else:
                structure_ok = float(c.close) < setup.trigger and float(c.close) < float(c.open)
            if not structure_ok:
                note("structure_break_missing")
                continue

            ev = evidence_fn(df, direction, "A")
            bull = direction == "LONG"
            # Keep MACD out of Engine A's score. The shared evidence helper is
            # retained for Engine B compatibility.
            ema_points = float(ev.get("ema", 0))
            vwap_points = float(ev.get("vwap", 0)) * 2.0
            rsi_points = float(ev.get("rsi", 0))
            adx_points = float(ev.get("adx_di", 0)) * 1.6
            rvol_points = float(ev.get("volume", 0)) * 1.4
            volatility_points = float(ev.get("volatility", 0))
            # Require at least two independent momentum confirmations. This
            # prevents a wick/structure-only reversal from becoming an alert.
            momentum_checks = (
                ema_points >= 7.0,
                rsi_points >= 10.0,
                float(ev.get("adx_di", 0)) >= 3.0,
            )
            if sum(momentum_checks) < 2:
                # Retain the setup until expiry; momentum may confirm on a later bar.
                note("momentum_confirmation_missing")
                continue
            # Structure gets full points only after the later close-through.
            structure_points = 15.0
            # Weekly levels are contextual: preserve their lower priority in
            # the sweep/reclaim contribution without suppressing the setup.
            sweep_points = setup.sweep_score * setup.level_priority
            reclaim_points = setup.reclaim_score * setup.level_priority
            score, parts = score_engine_a({
                "sweep": sweep_points,
                "reclaim": reclaim_points,
                "structure": structure_points,
                "ema": ema_points,
                "vwap": vwap_points,
                "rsi": rsi_points,
                "adx_di": adx_points,
                "rvol": rvol_points,
                "volatility": volatility_points,
            })
            self.active.pop(key, None)
            confirmed_signals.append({
                "engine": "A", "symbol": symbol, "direction": direction,
                "level_name": name, "level": level, "entry": float(c.close),
                "sweep_extreme": setup.extreme, "trigger": setup.trigger,
                "score": score, "grade": classify_engine_a(score), "components": parts,
                "time": str(df.index[-1]),
                "_setup_created_at": setup.created_at,
            })

        if confirmed_signals:
            # Prefer the strongest valid confluence among all swept levels for
            # this bar. Do not let a lower-priority level hide a better candidate.
            selected = max(confirmed_signals, key=lambda item: (item["score"], item["level_name"]))
            event_time = selected.pop("_setup_created_at")
            for sibling_key, sibling in list(self.active.items()):
                if (sibling.symbol == symbol and sibling.direction == selected["direction"]
                        and sibling.created_at == event_time):
                    self.active.pop(sibling_key, None)
            self.last_reasons = {"trigger_confirmed": len(confirmed_signals)}
            return selected

        self.last_reasons = reasons or {"no_active_level": 1}
        return None



@dataclass
class MomentumSetup:
    symbol: str
    direction: str
    level: float
    breakout_extreme: float
    breakout_at: str
    breakout_index: int
    status: str = "WAIT_RETEST"
    retest_extreme: float = 0.0
    retest_trigger: float = 0.0
    retest_at: str = ""
    retest_index: int = -1


class SwingSweepCHOCH:
    """Engine B: selective 5m breakout -> retest -> continuation with 15m trend context.

    All inputs are completed 5-minute bars. A setup is never confirmed on its
    breakout candle: it must retest the broken range boundary, then close
    through the retest candle's extreme on a later bar. The 15-minute context
    is resampled from completed 5-minute bars, so no future bars are used.
    """

    def __init__(self, max_setup_age=6, range_bars=12, min_adx=18.0):
        self.max_setup_age = int(max_setup_age)
        self.range_bars = int(range_bars)
        self.min_adx = float(min_adx)
        self.active = {}
        self.last_reasons = {}

    def export_symbol_state(self, symbol):
        return [{"level_name": "RANGE_BREAKOUT_RETEST", **asdict(setup)}
                for key, setup in self.active.items() if key[0] == symbol]

    def restore_symbol_state(self, symbol, df, records):
        restored = 0
        required = {"symbol", "direction", "level", "breakout_extreme",
                    "breakout_at", "status", "retest_extreme", "retest_trigger",
                    "retest_at"}
        for item in records or []:
            try:
                if not isinstance(item, dict) or not required.issubset(item):
                    continue
                if item["symbol"] != symbol or item["direction"] not in {"LONG", "SHORT"}:
                    continue
                if item["status"] not in {"WAIT_RETEST", "WAIT_CONTINUATION"}:
                    continue
                vals = [float(item[k]) for k in ("level", "breakout_extreme",
                                                  "retest_extreme", "retest_trigger")]
                if not all(math.isfinite(v) for v in vals) or min(vals[:2]) <= 0:
                    continue
                if item["status"] == "WAIT_CONTINUATION" and min(vals[2:]) <= 0:
                    continue
                breakout_at = str(item["breakout_at"])
                matches = [i for i, stamp in enumerate(df.index) if str(stamp) == breakout_at]
                if not matches:
                    continue
                age = len(df) - 1 - matches[-1]
                if age < 0 or age > self.max_setup_age:
                    continue
                retest_at = str(item.get("retest_at") or "")
                retest_index = -1
                if item["status"] == "WAIT_CONTINUATION":
                    retest_matches = [i for i, stamp in enumerate(df.index) if str(stamp) == retest_at]
                    if not retest_matches or retest_matches[-1] <= matches[-1]:
                        continue
                    retest_index = retest_matches[-1]
                setup = MomentumSetup(
                    symbol=symbol, direction=item["direction"], level=vals[0],
                    breakout_extreme=vals[1], breakout_at=breakout_at,
                    breakout_index=matches[-1], status=item["status"],
                    retest_extreme=vals[2], retest_trigger=vals[3],
                    retest_at=retest_at, retest_index=retest_index,
                )
                self.active[(symbol, setup.direction)] = setup
                restored += 1
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        return restored

    @staticmethod
    def _completed_15m_context(df, is_index=False):
        """Build only full 3x5m-bar buckets; the latest bucket must be complete."""
        if not isinstance(df.index, __import__("pandas").DatetimeIndex):
            return None
        import pandas as pd
        raw = df[["open", "high", "low", "close", "volume"]].copy()
        grouped = raw.resample(
            "15min", label="right", closed="left", origin="start_day", offset="15min"
        )
        context = grouped.agg({
            "open": "first", "high": "max", "low": "min",
            "close": "last", "volume": "sum",
        })
        counts = grouped["close"].count()
        context = context[counts == 3].dropna()
        if len(context) < 55:
            return None
        from .indicators import add_indicators
        return add_indicators(context)

    @staticmethod
    def _valid_bar(c):
        try:
            o, h, low, close = (float(c.open), float(c.high), float(c.low), float(c.close))
            atr = float(c.atr14)
            return (all(math.isfinite(v) and v > 0 for v in (o, h, low, close, atr))
                    and atr > 0 and h >= max(o, low, close) and low <= min(o, h, close))
        except (AttributeError, TypeError, ValueError, OverflowError):
            return False

    @staticmethod
    def _trend_direction(context, is_index=False):
        c = context.iloc[-1]
        vwap_value = c.session_mean if is_index else c.vwap
        values = [float(c.close), float(c.ema9), float(c.ema21), float(c.ema50),
                  float(c.adx14), float(c.plus_di), float(c.minus_di), float(vwap_value)]
        if not all(math.isfinite(v) for v in values):
            return None
        if (c.ema9 > c.ema21 > c.ema50 and c.close > c.ema50
                and c.close > vwap_value and c.plus_di > c.minus_di):
            return "LONG"
        if (c.ema9 < c.ema21 < c.ema50 and c.close < c.ema50
                and c.close < vwap_value and c.minus_di > c.plus_di):
            return "SHORT"
        return None

    def _score(self, df, context, direction, level, retest_extreme, is_index=False):
        c, p = df.iloc[-1], df.iloc[-2]
        bull = direction == "LONG"
        ema_ok = (c.ema9 > c.ema21 > c.ema50) if bull else (c.ema9 < c.ema21 < c.ema50)
        vwap_value = c.session_mean if is_index else c.vwap
        vwap_ok = (c.close > vwap_value) if bull else (c.close < vwap_value)
        di_ok = (c.plus_di > c.minus_di) if bull else (c.minus_di > c.plus_di)
        macd_ok = (c.macd_hist > p.macd_hist) if bull else (c.macd_hist < p.macd_hist)
        rsi_ok = (c.rsi14 >= p.rsi14 and c.rsi14 >= 55) if bull else (c.rsi14 <= p.rsi14 and c.rsi14 <= 45)
        rvol = float(c.rvol20)
        adx = float(c.adx14)
        trend = 15 if self._trend_direction(context, is_index=is_index) == direction else 0
        ema = 10 if ema_ok else 0
        vwap = 10 if vwap_ok else 0
        adx_points = 10 if adx >= 22 and di_ok else 7 if adx >= self.min_adx and di_ok else 0
        macd = 6 if macd_ok else 0
        rsi = 5 if rsi_ok else 0
        volume = 3 if is_index else 5 if rvol >= 1.5 else 3 if rvol >= 1.2 else 0
        breakout = 15
        retest = 15
        structure = 15 if ((c.close > level) if bull else (c.close < level)) else 0
        parts = {
            "trend_15m": trend, "structure_hold": structure, "breakout_quality": breakout,
            "retest_quality": retest, "ema_alignment": ema, "vwap_alignment": vwap,
            "adx_di": adx_points, "macd_momentum": macd, "rsi_momentum": rsi,
            "relative_volume": volume,
        }
        return score_engine_b(parts)

    def evaluate(self, symbol, df, evidence_fn=None, is_index=False):
        reasons = {}
        def note(reason):
            reasons[reason] = reasons.get(reason, 0) + 1

        if len(df) < max(80, self.range_bars + 2):
            self.last_reasons = {"insufficient_history": 1}
            return None
        if not self._valid_bar(df.iloc[-1]) or not self._valid_bar(df.iloc[-2]):
            self.last_reasons = {"invalid_ohlc_or_atr": 1}
            return None
        try:
            current, previous = df.iloc[-1], df.iloc[-2]
            vwap_column = "session_mean" if is_index else "vwap"
            required = ["ema9", "ema21", "ema50", "adx14", "plus_di",
                        "minus_di", "macd_hist", "rsi14", vwap_column]
            if not is_index:
                required.append("rvol20")
            values = [float(row[column]) for row in (current, previous)
                      for column in required if column != "rvol20"]
            if not is_index:
                values.append(float(current.rvol20))
            if not all(math.isfinite(value) for value in values):
                self.last_reasons = {"non_finite_engine_b_indicators": 1}
                return None
        except (KeyError, TypeError, ValueError, OverflowError):
            self.last_reasons = {"missing_engine_b_indicators": 1}
            return None
        context = self._completed_15m_context(df, is_index=is_index)
        if context is None:
            self.last_reasons = {"insufficient_completed_15m_context": 1}
            return None
        trend = self._trend_direction(context, is_index=is_index)
        if trend is not None and float(context.iloc[-1].adx14) < self.min_adx:
            trend = None
            note("15m_adx_below_minimum")
        if trend is None:
            note("no_15m_directional_trend")
        c = df.iloc[-1]
        atr = float(c.atr14)
        idx = len(df) - 1

        # Expire or invalidate existing setups before considering new breakouts.
        for active_key, setup in list(self.active.items()):
            if active_key[0] != symbol:
                continue
            positions = [i for i, stamp in enumerate(df.index) if str(stamp) == setup.breakout_at]
            if not positions:
                self.active.pop(active_key, None)
                note("setup_expired_outside_history")
                continue
            setup.breakout_index = positions[-1]
            age = idx - setup.breakout_index
            if age <= 0:
                note("awaiting_later_bar")
                continue
            if age > self.max_setup_age:
                self.active.pop(active_key, None)
                note("setup_expired")
                continue
            if trend != setup.direction:
                self.active.pop(active_key, None)
                note("higher_timeframe_trend_lost")
                continue

            if setup.status == "WAIT_RETEST":
                if setup.direction == "LONG":
                    touched = float(c.low) <= setup.level + 0.15 * atr
                    held = float(c.low) >= setup.level - 0.35 * atr and float(c.close) > setup.level
                    candle_ok = float(c.close) > float(c.open)
                else:
                    touched = float(c.high) >= setup.level - 0.15 * atr
                    held = float(c.high) <= setup.level + 0.35 * atr and float(c.close) < setup.level
                    candle_ok = float(c.close) < float(c.open)
                failed = (float(c.close) < setup.level - 0.35 * atr
                          if setup.direction == "LONG"
                          else float(c.close) > setup.level + 0.35 * atr)
                if failed:
                    self.active.pop(active_key, None)
                    note("breakout_retest_failed")
                    continue
                if touched and held and candle_ok:
                    setup.status = "WAIT_CONTINUATION"
                    setup.retest_extreme = float(c.low if setup.direction == "LONG" else c.high)
                    setup.retest_trigger = float(c.high if setup.direction == "LONG" else c.low)
                    setup.retest_at = str(df.index[-1])
                    setup.retest_index = idx
                    note("retest_confirmed")
                else:
                    note("awaiting_valid_retest")
                continue

            retest_positions = [i for i, stamp in enumerate(df.index) if str(stamp) == setup.retest_at]
            if not retest_positions:
                self.active.pop(active_key, None)
                note("retest_candle_outside_history")
                continue
            setup.retest_index = retest_positions[-1]
            if idx <= setup.retest_index:
                note("awaiting_post_retest_confirmation")
                continue
            if setup.direction == "LONG":
                continuation = float(c.close) > setup.retest_trigger and float(c.close) > float(c.open)
            else:
                continuation = float(c.close) < setup.retest_trigger and float(c.close) < float(c.open)
            if not continuation:
                note("continuation_not_confirmed")
                continue
            bull = setup.direction == "LONG"
            ema_aligned = (c.ema9 > c.ema21 > c.ema50) if bull else (c.ema9 < c.ema21 < c.ema50)
            vwap_value = c.session_mean if is_index else c.vwap
            vwap_aligned = (c.close > vwap_value) if bull else (c.close < vwap_value)
            di_aligned = (c.plus_di > c.minus_di) if bull else (c.minus_di > c.plus_di)
            macd_aligned = (c.macd_hist > df.iloc[-2].macd_hist) if bull else (c.macd_hist < df.iloc[-2].macd_hist)
            rsi_aligned = (c.rsi14 >= df.iloc[-2].rsi14 and c.rsi14 >= 55) if bull else (c.rsi14 <= df.iloc[-2].rsi14 and c.rsi14 <= 45)
            if (float(c.adx14) < self.min_adx or not ema_aligned or not vwap_aligned
                    or not di_aligned or not macd_aligned or not rsi_aligned
                    or (not is_index and (not math.isfinite(float(c.rvol20)) or float(c.rvol20) < 1.2))):
                self.active.pop(active_key, None)
                note("continuation_momentum_gate_failed")
                continue
            extension = abs(float(c.close) - float(c.ema9)) / atr
            if not math.isfinite(extension) or extension > 0.75:
                self.active.pop(active_key, None)
                note("entry_overextended")
                continue
            score, parts = self._score(df, context, setup.direction, setup.level, setup.retest_extreme, is_index=is_index)
            self.active.pop(active_key, None)
            signal = {
                "engine": "B", "symbol": symbol, "direction": setup.direction,
                "level_name": "RANGE_BREAKOUT_RETEST", "level": setup.level,
                "entry": float(c.close), "sweep_extreme": setup.retest_extreme,
                "breakout_extreme": setup.breakout_extreme,
                "retest_trigger": setup.retest_trigger,
                "score": score, "grade": classify(score), "components": parts,
                "time": str(df.index[-1]), "holding_window_minutes": "30-60",
            }
            self.last_reasons = {"trigger_confirmed": 1}
            return signal

        if trend is None:
            self.last_reasons = reasons or {"no_15m_directional_trend": 1}
            return None
        if (symbol, trend) in self.active:
            self.last_reasons = reasons or {"active_setup_waiting": 1}
            return None

        prior = df.iloc[-(self.range_bars + 1):-1]
        if len(prior) != self.range_bars:
            self.last_reasons = {"insufficient_range_history": 1}
            return None
        range_high = float(prior.high.max())
        range_low = float(prior.low.min())
        if not all(math.isfinite(v) and v > 0 for v in (range_high, range_low)) or range_high <= range_low:
            self.last_reasons = {"invalid_consolidation_range": 1}
            return None
        range_width = range_high - range_low
        if not 0.5 * atr <= range_width <= 3.0 * atr:
            self.last_reasons = {"range_compression_failed": 1}
            return None
        o, h, low, close = map(float, (c.open, c.high, c.low, c.close))
        width = h - low
        body = abs(close - o)
        close_position = ((close - low) / width) if trend == "LONG" else ((h - close) / width)
        rvol = float(c.rvol20)
        level = range_high if trend == "LONG" else range_low
        broke = close > range_high if trend == "LONG" else close < range_low
        directional = close > o if trend == "LONG" else close < o
        if not broke:
            note("range_breakout_missing")
        elif not directional or body < 0.45 * atr or close_position < 0.75:
            note("breakout_candle_quality_failed")
        elif not is_index and (not math.isfinite(rvol) or rvol < 1.2):
            note("relative_volume_below_minimum")
        elif abs(close - float(c.ema9)) / atr > 0.75:
            note("breakout_overextended")
        else:
            self.active[(symbol, trend)] = MomentumSetup(
                symbol=symbol, direction=trend, level=level,
                breakout_extreme=low if trend == "LONG" else h,
                breakout_at=str(df.index[-1]), breakout_index=idx,
            )
            note("breakout_setup_armed")
        self.last_reasons = reasons or {"no_eligible_setup": 1}
        return None
