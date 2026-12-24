"""Group 4 strategy engines: accepted breakout retest and failed-breakout traps.

Inputs are completed 5-minute OHLCV bars with the existing indicator columns.
This module deliberately has no broker, feed, database, or Telegram dependencies.
"""
from dataclasses import dataclass, asdict
import math
import pandas as pd

from .structure import confirmed_pivots
from .indicators import add_indicators


def _finite(*values):
    try:
        return all(math.isfinite(float(v)) for v in values)
    except (TypeError, ValueError, OverflowError):
        return False


def _directional_candle_quality(c, direction, min_body=0.45):
    body = getattr(c, "candle_body_pct", float("nan"))
    position = getattr(c, "close_position", float("nan"))
    if not _finite(body, position) or float(body) < min_body:
        return False
    return (float(position) >= 0.70 if direction == "LONG"
            else float(position) <= 0.30)


def _tod_rvol(df, index=-1, min_sessions=5):
    """Compare a bar only with the same 5-minute clock slot on prior sessions."""
    if not isinstance(df.index, pd.DatetimeIndex):
        return None
    stamp = df.index[index]
    prior = df.iloc[:index]
    if prior.empty:
        return None
    same_slot = prior[(prior.index.hour == stamp.hour) &
                      (prior.index.minute == stamp.minute)]
    if len(same_slot) < min_sessions:
        return None
    baseline = float(same_slot.volume.median())
    current = float(df.iloc[index].volume)
    if not _finite(baseline, current) or baseline <= 0:
        return None
    return current / baseline


def _participation(symbol, df):
    """Return RVOL only where genuine traded volume exists.

    Cash indices have no directly traded volume. Never manufacture a neutral
    RVOL value; index volume confirmation needs a validated breadth/futures feed.
    """
    return None if symbol.endswith("-INDEX") else _tod_rvol(df)


def _levels(df, supplied):
    """Only use levels known before the current bar; no current-bar pivots."""
    out = {}
    for name, value in (supplied or {}).items():
        if str(name).upper() in {"PDH", "PDL", "PDC", "PWH", "PWL", "ORH", "ORL"} and _finite(value) and float(value) > 0:
            out[str(name).upper()] = float(value)
    if isinstance(df.index, pd.DatetimeIndex) and len(df):
        stamp = df.index[-1]
        session = df[df.index.date == stamp.date()]
        opening = session[(session.index.hour == 9) & (session.index.minute >= 15) & (session.index.minute < 30)]
        if len(opening) == 3:
            out["ORH"] = float(opening.high.max())
            out["ORL"] = float(opening.low.min())
    # Confirmed intraday pivots: pivot is usable only after right-side bars exist.
    for pivot in confirmed_pivots(df, left=3, right=3):
        out["SWING_HIGH" if pivot.kind == "HIGH" else "SWING_LOW"] = pivot.price
    return out


def _fresh_breakout(current_close, previous_close, level, direction, atr):
    """Only arm the first completed close across a known boundary."""
    buffer = 0.05 * float(atr)
    if direction == "LONG":
        return float(previous_close) <= float(level) and float(current_close) > float(level) + buffer
    return float(previous_close) >= float(level) and float(current_close) < float(level) - buffer


def _higher_timeframe_bias(df):
    """Return latest fully completed 15m EMA trend; never use a partial bucket."""
    if not isinstance(df.index, pd.DatetimeIndex):
        return None
    raw = df[["open", "high", "low", "close", "volume"]].copy().sort_index()
    grouped = raw.resample("15min", label="right", closed="left",
                           origin="start_day", offset="15min")
    counts = grouped["close"].count()
    bars = grouped.agg({"open": "first", "high": "max", "low": "min",
                        "close": "last", "volume": "sum"})
    bars = bars.loc[counts.eq(3)].dropna(subset=["open", "high", "low", "close"])
    if len(bars) < 55:
        return None
    htf = add_indicators(bars)
    current, previous = htf.iloc[-1], htf.iloc[-2]
    if not _finite(current.ema9, current.ema21, current.ema50,
                   current.close, previous.ema21):
        return None
    rising = float(current.ema21) > float(previous.ema21)
    falling = float(current.ema21) < float(previous.ema21)
    if current.ema9 > current.ema21 > current.ema50 and current.close > current.ema21 and rising:
        return "LONG"
    if current.ema9 < current.ema21 < current.ema50 and current.close < current.ema21 and falling:
        return "SHORT"
    return "NEUTRAL"


def _grade(score):
    policy = "B" if score < 80 else "A" if score < 90 else "A+"
    pipeline = "REJECT" if score < 65 else "CONFIRMED" if score < 90 else "HIGH_PRIORITY"
    return pipeline, policy


def _score(parts):
    # Keep the original 100-point floor while making momentum an explicit,
    # independently auditable component for the 30-60 minute holding objective.
    weights = {"event_quality": 30, "trend_confirmation": 15,
               "momentum_confirmation": 10, "participation": 15,
               "volatility_regime": 10, "location_room": 15,
               "timing_data": 5}
    clean = {k: max(0.0, min(float(weights[k]), float(parts.get(k, 0))))
             for k in weights}
    return round(sum(clean.values())), clean


@dataclass
class Group4Setup:
    symbol: str
    direction: str
    level_name: str
    level: float
    breakout_at: str
    breakout_extreme: float
    status: str = "WAIT_RETEST"
    retest_at: str = ""
    retest_extreme: float = 0.0
    retest_trigger: float = 0.0
    failure_at: str = ""
    failure_extreme: float = 0.0
    failure_trigger: float = 0.0
    failure_rvol: float = 0.0
    retest_rvol: float = 0.0
    breakout_rvol: float = 0.0
    acceptance_bars: int = 0
    cooldown_remaining: int = 0
    age: int = 0
    event_id: str = ""
    last_evaluated_at: str = ""


class _Group4Base:
    engine = ""
    def __init__(self, max_setup_bars=8, max_extension_atr=1.0, cooldown_bars=3):
        self.max_setup_bars = int(max_setup_bars)
        self.max_extension_atr = float(max_extension_atr)
        self.cooldown_bars = int(cooldown_bars)
        if self.max_setup_bars < 1 or self.cooldown_bars < 1 or self.max_extension_atr <= 0:
            raise ValueError("Group 4 setup bars, cooldown bars and extension ATR must be positive")
        self.active = {}
        self.last_evaluated_bar = {}
        self.last_reasons = {}

    def export_symbol_state(self, symbol):
        rows = [{"level_name": s.level_name, **asdict(s)}
                for s in self.active.values() if s.symbol == symbol]
        return sorted(rows, key=lambda row: (row["level_name"], row["direction"], row["event_id"]))

    def restore_symbol_state(self, symbol, df, records):
        restored = 0
        known = {str(x) for x in df.index}
        for row in records or []:
            try:
                if row.get("symbol") != symbol or row.get("status") not in self.allowed_states:
                    continue
                # Setups are intraday state, not multi-session predictions. A
                # prior-session breakout must never be revived just because its
                # historical candle remains in the warm-up frame.
                breakout_stamp = pd.Timestamp(row.get("breakout_at"))
                if breakout_stamp.tzinfo is None and isinstance(df.index, pd.DatetimeIndex):
                    breakout_stamp = breakout_stamp.tz_localize(df.index.tz or "Asia/Kolkata")
                if (not isinstance(df.index, pd.DatetimeIndex) or df.empty
                        or breakout_stamp.date() != df.index[-1].date()):
                    continue
                if str(row.get("breakout_at")) not in known:
                    continue
                numeric = [float(row[k]) for k in ("level", "breakout_extreme")]
                if not _finite(*numeric) or min(numeric) <= 0:
                    continue
                setup = Group4Setup(**{k: row[k] for k in Group4Setup.__dataclass_fields__ if k in row})
                if setup.direction not in {"LONG", "SHORT"} or not setup.event_id:
                    continue
                optional_numbers = (setup.retest_extreme, setup.retest_trigger,
                                    setup.failure_extreme, setup.failure_trigger,
                                    setup.breakout_rvol, setup.retest_rvol, setup.failure_rvol)
                if not _finite(*optional_numbers):
                    continue
                if setup.status == "WAIT_CONTINUATION":
                    if str(setup.retest_at) not in known or min(setup.retest_extreme, setup.retest_trigger) <= 0:
                        continue
                if setup.status == "WAIT_FOLLOW":
                    if str(setup.failure_at) not in known or min(setup.failure_extreme, setup.failure_trigger) <= 0:
                        continue
                if setup.status == "COOLDOWN" and setup.cooldown_remaining < 1:
                    continue
                setup.age = (0 if setup.status == "COOLDOWN" else
                             max(0, len(df) - 1 - list(map(str, df.index)).index(setup.breakout_at)))
                if setup.status != "COOLDOWN" and setup.age > self.max_setup_bars:
                    continue
                self.active[(symbol, setup.level_name, setup.direction)] = setup
                if setup.last_evaluated_at == str(df.index[-1]):
                    self.last_evaluated_bar[symbol] = str(df.index[-1])
                restored += 1
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        return restored

    @property
    def allowed_states(self):
        return {"WAIT_RETEST", "WAIT_CONTINUATION", "WAIT_FAILURE", "WAIT_FOLLOW", "COOLDOWN"}

    @staticmethod
    def _bar_ok(c):
        return _finite(c.open, c.high, c.low, c.close, c.volume, c.atr14) and (
            min(float(c.open), float(c.high), float(c.low), float(c.close)) > 0
            and float(c.volume) >= 0 and float(c.atr14) > 0
            and float(c.high) >= max(float(c.open), float(c.close), float(c.low))
            and float(c.low) <= min(float(c.open), float(c.close), float(c.high)))

    def _candidate_levels(self, df, supplied):
        # The candidate is df.iloc[-1]; level discovery sees only earlier completed bars.
        levels = _levels(df.iloc[:-1], supplied)
        rows = []
        previous_atr = float(df.iloc[-2].atr14) if len(df) > 1 and _finite(df.iloc[-2].atr14) else 0.0
        tolerance = max(previous_atr * 0.10, 1e-6)
        for name, value in levels.items():
            # Resistance can break upward; support can break downward.
            direction = ("LONG" if name in {"PDH", "PWH", "ORH", "SWING_HIGH"}
                         else "SHORT" if name in {"PDL", "PWL", "ORL", "SWING_LOW"} else None)
            if direction is None:
                continue
            if any(existing_direction == direction and abs(existing_level - value) <= tolerance
                   for _, existing_level, existing_direction in rows):
                continue
            rows.append((name, value, direction))
        return rows

    def _common_score(self, df, direction, event_points, stop, rvol, levels, is_index=False,
                      require_htf_alignment=False, min_adx=None):
        c, p = df.iloc[-1], df.iloc[-2]
        bull = direction == "LONG"
        di_ok = (c.plus_di > c.minus_di) if bull else (c.minus_di > c.plus_di)
        raw_vwap = getattr(c, "vwap", float("nan"))
        vwap_valid = _finite(raw_vwap) and float(raw_vwap) > 0
        vwap_ok = ((float(c.close) > float(raw_vwap)) if bull else
                   (float(c.close) < float(raw_vwap))) if vwap_valid else False

        # Production frames contain EMA50. The fallback keeps the pure engine
        # usable with legacy fixtures; the live scanner separately fails closed
        # unless every new indicator is finite.
        ema50 = getattr(c, "ema50", float("nan"))
        ema_stack = ((c.ema9 > c.ema21 > ema50 and c.close > ema50) if bull else
                     (c.ema9 < c.ema21 < ema50 and c.close < ema50)) if _finite(ema50) else (
                     (c.ema9 > c.ema21) if bull else (c.ema9 < c.ema21))
        # Index feeds do not provide a trustworthy spot VWAP; do not award
        # full trend confirmation as though VWAP had aligned.
        trend = (15 if ema_stack and di_ok and vwap_ok
                 else 10 if ema_stack and di_ok else 6 if (ema_stack or vwap_ok or di_ok) else 0)

        rsi_now, rsi_prev = getattr(c, "rsi14", float("nan")), getattr(p, "rsi14", float("nan"))
        macd_now, macd_prev = getattr(c, "macd_hist", float("nan")), getattr(p, "macd_hist", float("nan"))
        rsi_ok = (_finite(rsi_now, rsi_prev) and
                  ((float(rsi_now) >= 55 and float(rsi_now) >= float(rsi_prev)) if bull else
                   (float(rsi_now) <= 45 and float(rsi_now) <= float(rsi_prev))))
        macd_ok = (_finite(macd_now, macd_prev) and
                   ((float(macd_now) > 0 and float(macd_now) >= float(macd_prev)) if bull else
                    (float(macd_now) < 0 and float(macd_now) <= float(macd_prev))))
        momentum = 10 if rsi_ok and macd_ok else 5 if rsi_ok or macd_ok else 0

        adx_rising = float(c.adx14) >= float(p.adx14)
        atr = float(c.atr14)
        extension = abs(float(c.close) - float(c.ema9)) / atr
        stop_distance = abs(float(c.close) - float(stop))
        risk = stop_distance
        next_levels = []
        for value in (levels or {}).values():
            if not _finite(value):
                continue
            value = float(value)
            if bull and value > float(c.close):
                next_levels.append(value)
            elif not bull and value < float(c.close):
                next_levels.append(value)
        next_level = min(next_levels) if bull and next_levels else max(next_levels) if next_levels else None
        # Unknown structure ahead is not evidence of clear target room.
        room_clear = (next_level is not None and
                      abs(next_level - float(c.close)) >= 2.2 * risk)
        htf_bias = _higher_timeframe_bias(df)
        htf_opposed = htf_bias in {"LONG", "SHORT"} and htf_bias != direction
        htf_misaligned = require_htf_alignment and htf_bias != direction
        adx_floor = 18.0 if min_adx is None else float(min_adx)
        adx_below_minimum = require_htf_alignment and (
            not _finite(c.adx14) or float(c.adx14) < adx_floor
        )

        participation = 15 if rvol is not None and rvol >= 1.5 else 10 if rvol is not None and rvol >= 1.0 else 0
        adx_points = 6 if float(c.adx14) >= 18 and adx_rising else 4 if float(c.adx14) >= 14 else 0
        atr_expanding = bool(getattr(c, "atr14_expanding", False))
        bb_expanding = bool(getattr(c, "bb_width_expanding", False))
        bb_squeeze_release = bool(getattr(c, "bb_squeeze_release", False))
        volatility_expansion = (4 if bb_squeeze_release else
                                3 if atr_expanding and bb_expanding else
                                2 if atr_expanding or bb_expanding else 0)
        regime = adx_points + volatility_expansion

        body_pct = getattr(c, "candle_body_pct", float("nan"))
        close_position = getattr(c, "close_position", float("nan"))
        candle_quality = (_finite(body_pct, close_position) and float(body_pct) >= 0.45 and
                          ((float(close_position) >= 0.70) if bull else
                           (float(close_position) <= 0.30)))
        location = 15 if stop_distance <= 1.25 * atr and extension <= self.max_extension_atr and room_clear else 0
        # Volume is scored once under participation, not again under timing.
        timing = 5 if extension <= self.max_extension_atr and candle_quality else (
            2 if extension <= self.max_extension_atr else 0)

        blockers = []
        if not _finite(extension, stop_distance) or extension > self.max_extension_atr:
            blockers.append("excessive_extension")
        if stop_distance > 1.25 * atr:
            blockers.append("excessive_stop_distance")
        if not candle_quality:
            blockers.append("weak_trigger_candle")
        if not room_clear:
            blockers.append("insufficient_or_unknown_target_room")
        if htf_misaligned:
            if htf_bias is None:
                blockers.append("missing_completed_15m_trend")
            elif htf_bias == "NEUTRAL":
                blockers.append("neutral_completed_15m_trend")
            else:
                blockers.append("opposed_completed_15m_trend")
        if adx_below_minimum:
            blockers.append("adx_below_minimum")
        if vwap_valid and not vwap_ok and not di_ok:
            blockers.append("vwap_and_di_opposition")
        score, parts = _score({
            "event_quality": event_points, "trend_confirmation": trend,
            "momentum_confirmation": momentum, "participation": participation,
            "volatility_regime": regime, "location_room": location,
            "timing_data": timing,
        })
        return score, parts, room_clear, blockers


class BreakoutRetestContinuation(_Group4Base):
    """Engine 4A: recorded breakout -> controlled retest -> later continuation."""
    engine = "4A"
    def evaluate(self, symbol, df, levels):
        reasons = {}
        def note(k): reasons[k] = reasons.get(k, 0) + 1
        if len(df) < 80 or not self._bar_ok(df.iloc[-1]) or not self._bar_ok(df.iloc[-2]):
            self.last_reasons = {"insufficient_or_invalid_completed_bars": 1}; return None
        bar_time = str(df.index[-1])
        if self.last_evaluated_bar.get(symbol) == bar_time:
            self.last_reasons = {"duplicate_completed_bar": 1}; return None
        self.last_evaluated_bar[symbol] = bar_time
        c, previous = df.iloc[-1], df.iloc[-2]
        atr = float(c.atr14)
        rvol = _participation(symbol, df)
        for key, s in list(self.active.items()):
            if key[0] != symbol: continue
            bar_time = str(df.index[-1])
            # A duplicate scanner delivery for the same completed candle must not
            # advance lifecycle state, expire setups, or create a second trigger.
            if s.last_evaluated_at == bar_time:
                continue
            s.last_evaluated_at = bar_time
            if s.status == "COOLDOWN":
                s.cooldown_remaining = max(0, int(s.cooldown_remaining) - 1)
                if s.cooldown_remaining == 0:
                    self.active.pop(key, None); note("cooldown_completed")
                else:
                    note("cooldown_active")
                continue
            s.age += 1
            if s.age > self.max_setup_bars:
                self.active.pop(key, None); note("setup_expired"); continue
            if s.status == "WAIT_RETEST":
                if s.direction == "LONG":
                    touched = float(c.low) <= s.level + .20 * atr
                    held = float(c.close) >= s.level - .10 * atr
                    failed = (float(c.close) < s.level - .25 * atr or
                              float(c.low) < s.level - .25 * atr)
                else:
                    touched = float(c.high) >= s.level - .20 * atr
                    held = float(c.close) <= s.level + .10 * atr
                    failed = (float(c.close) > s.level + .25 * atr or
                              float(c.high) > s.level + .25 * atr)
                if failed:
                    self.active.pop(key, None); note("retest_invalidated"); continue
                if touched and held:
                    s.status = "WAIT_CONTINUATION"; s.retest_at = str(df.index[-1])
                    s.retest_extreme = float(c.low if s.direction == "LONG" else c.high)
                    s.retest_trigger = float(c.high if s.direction == "LONG" else c.low)
                    s.retest_rvol = float(rvol or 0.0)
                    note("valid_retest")
                else: note("awaiting_retest")
                continue
            if s.status == "WAIT_CONTINUATION":
                trigger = (float(c.close) > s.retest_trigger if s.direction == "LONG"
                           else float(c.close) < s.retest_trigger)
                directional = float(c.close) > float(c.open) if s.direction == "LONG" else float(c.close) < float(c.open)
                invalidated = ((float(c.close) < s.level - .35 * atr or
                                float(c.low) < s.level - .35 * atr) if s.direction == "LONG"
                               else (float(c.close) > s.level + .35 * atr or
                                     float(c.high) > s.level + .35 * atr))
                if invalidated:
                    self.active.pop(key, None); note("retest_invalidated_after_touch"); continue
                if not (trigger and directional and _directional_candle_quality(c, s.direction)):
                    note("awaiting_continuation_or_candle_quality"); continue
                if rvol is None and not symbol.endswith("-INDEX"):
                    note("tod_rvol_history_insufficient"); continue
                if (rvol is not None and not symbol.endswith("-INDEX") and s.retest_rvol > 0
                        and rvol <= s.retest_rvol):
                    note("renewed_participation_missing"); continue
                sign = 1 if s.direction == "LONG" else -1
                stop = s.retest_extreme - sign*.15*atr
                risk = abs(float(c.close) - stop)
                stop_on_correct_side = (stop < float(c.close) if s.direction == "LONG"
                                        else stop > float(c.close))
                if not _finite(stop, risk) or risk <= 0 or not stop_on_correct_side:
                    self.active.pop(key, None); note("invalid_stop"); continue
                event_points = 30 if (s.breakout_rvol > 0 and s.retest_rvol < s.breakout_rvol) else 24
                scoring_levels = _levels(df.iloc[:-1], levels)
                score, parts, room_clear, blockers = self._common_score(
                    df, s.direction, event_points, stop, rvol, scoring_levels,
                    symbol.endswith("-INDEX"), require_htf_alignment=True, min_adx=18.0)
                if blockers:
                    self.active.pop(key, None)
                    for blocker in blockers: note(blocker)
                    continue
                grade, policy = _grade(score)
                s.status = "COOLDOWN"
                s.cooldown_remaining = self.cooldown_bars
                s.age = 0
                s.last_evaluated_at = str(df.index[-1])
                self.last_reasons = {"trigger_confirmed": 1}
                target_levels = [float(v) for v in scoring_levels.values() if _finite(v) and
                                 ((s.direction == "LONG" and float(v) > float(c.close)) or
                                  (s.direction == "SHORT" and float(v) < float(c.close)))]
                next_level = (min(target_levels) if s.direction == "LONG" and target_levels else
                              max(target_levels) if target_levels else None)
                t3 = float(c.close) + sign*3*risk
                if next_level is not None:
                    t3 = min(t3, next_level - .05*atr) if sign > 0 else max(t3, next_level + .05*atr)
                t2 = float(c.close) + sign*2*risk
                if (sign > 0 and t3 <= t2) or (sign < 0 and t3 >= t2):
                    self.active.pop(key, None); note("invalid_target_ladder"); continue
                return {"engine": "4A", "symbol": symbol, "direction": s.direction,
                        "level_name": s.level_name, "level": s.level, "entry": float(c.close),
                        "sweep_extreme": s.retest_extreme, "stop": stop,
                        "t1": float(c.close) + sign*risk, "t2": t2,
                        "t3": t3, "score": score, "grade": grade,
                        "grade_policy": policy, "components": parts, "time": str(df.index[-1]),
                        "event_id": s.event_id, "event_type": "accepted_breakout_retest",
                        "holding_window_minutes": "30-60", "review_after_minutes": 30,
                        "time_stop_minutes": 60, "time_stop_basis": "from manual fill",
                        "exit_on_structure_failure": True,
                        "management_note": "Signal-only; monitor manually. No position tracking or exit orders."}
        # Arm only on a fresh close beyond a pre-existing reference level.
        for name, level, direction in self._candidate_levels(df, levels):
            if (symbol, name, direction) in self.active: continue
            broke = _fresh_breakout(c.close, previous.close, level, direction, atr)
            if not broke: continue
            if not _directional_candle_quality(c, direction):
                note("breakout_candle_quality_missing"); continue
            if abs(float(c.close) - float(c.ema9)) / atr > self.max_extension_atr:
                note("breakout_overextended"); continue
            if rvol is None and not symbol.endswith("-INDEX"):
                note("tod_rvol_history_insufficient"); continue
            if rvol is not None and rvol < 1.0:
                note("breakout_participation_missing"); continue
            event_id = f"{symbol}|{name}|{level:.4f}|{df.index[-1]}"
            self.active[(symbol, name, direction)] = Group4Setup(
                symbol, direction, name, level, str(df.index[-1]),
                float(c.high if direction == "LONG" else c.low), event_id=event_id,
                breakout_rvol=float(rvol), last_evaluated_at=str(df.index[-1]))
            note("breakout_recorded")
        self.last_reasons = reasons or {"no_eligible_breakout_or_retest": 1}
        return None


class FailedBreakoutTrap(_Group4Base):
    """Engine 4B: breakout attempt -> close back through boundary -> follow-through."""
    engine = "4B"
    def evaluate(self, symbol, df, levels):
        reasons = {}
        def note(k): reasons[k] = reasons.get(k, 0) + 1
        if len(df) < 80 or not self._bar_ok(df.iloc[-1]) or not self._bar_ok(df.iloc[-2]):
            self.last_reasons = {"insufficient_or_invalid_completed_bars": 1}; return None
        bar_time = str(df.index[-1])
        if self.last_evaluated_bar.get(symbol) == bar_time:
            self.last_reasons = {"duplicate_completed_bar": 1}; return None
        self.last_evaluated_bar[symbol] = bar_time
        c, previous = df.iloc[-1], df.iloc[-2]
        atr = float(c.atr14); rvol = _participation(symbol, df)
        for key, s in list(self.active.items()):
            if key[0] != symbol: continue
            bar_time = str(df.index[-1])
            if s.last_evaluated_at == bar_time:
                continue
            s.last_evaluated_at = bar_time
            if s.status == "COOLDOWN":
                s.cooldown_remaining = max(0, int(s.cooldown_remaining) - 1)
                if s.cooldown_remaining == 0:
                    self.active.pop(key, None); note("cooldown_completed")
                else:
                    note("cooldown_active")
                continue
            s.age += 1
            if s.age > self.max_setup_bars:
                self.active.pop(key, None); note("setup_expired"); continue
            if s.status == "WAIT_FAILURE":
                failed = float(c.close) < s.level if s.direction == "LONG" else float(c.close) > s.level
                if failed:
                    s.status = "WAIT_FOLLOW"; s.failure_at = str(df.index[-1])
                    s.failure_extreme = float(c.high if s.direction == "LONG" else c.low)
                    s.failure_trigger = float(c.low if s.direction == "LONG" else c.high)
                    s.failure_rvol = float(rvol or 0.0)
                    note("failed_acceptance_recorded")
                else:
                    accepted = (float(c.close) > s.level + .10 * atr if s.direction == "LONG"
                                else float(c.close) < s.level - .10 * atr)
                    s.acceptance_bars = s.acceptance_bars + 1 if accepted else 0
                    if s.acceptance_bars >= 2:
                        self.active.pop(key, None); note("breakout_acceptance_confirmed")
                    else:
                        note("breakout_still_accepted")
                continue
            if s.status == "WAIT_FOLLOW":
                reaccepted = (float(c.close) >= s.level if s.direction == "LONG"
                              else float(c.close) <= s.level)
                if reaccepted:
                    self.active.pop(key, None); note("failed_breakout_reaccepted"); continue
                follow = float(c.close) < s.failure_trigger if s.direction == "LONG" else float(c.close) > s.failure_trigger
                directional = float(c.close) < float(c.open) if s.direction == "LONG" else float(c.close) > float(c.open)
                if not (follow and directional and _directional_candle_quality(c, "SHORT" if s.direction == "LONG" else "LONG")):
                    note("awaiting_follow_through_or_candle_quality"); continue
                direction = "SHORT" if s.direction == "LONG" else "LONG"
                if rvol is None and not symbol.endswith("-INDEX"):
                    note("tod_rvol_history_insufficient"); continue
                if rvol is not None and (rvol < 1.0 or
                        (s.failure_rvol > 0 and rvol < s.failure_rvol)):
                    note("reversal_participation_missing"); continue
                sign = 1 if direction == "LONG" else -1
                stop = s.failure_extreme - sign*.15*atr
                risk = abs(float(c.close) - stop)
                stop_on_correct_side = (stop < float(c.close) if direction == "LONG"
                                        else stop > float(c.close))
                if not _finite(stop, risk) or risk <= 0 or not stop_on_correct_side:
                    self.active.pop(key, None); note("invalid_stop"); continue
                scoring_levels = _levels(df.iloc[:-1], levels)
                event_points = 30 if s.breakout_rvol >= 1.5 else 24
                score, parts, room_clear, blockers = self._common_score(
                    df, direction, event_points, stop, rvol, scoring_levels, symbol.endswith("-INDEX"))
                if blockers:
                    self.active.pop(key, None)
                    for blocker in blockers: note(blocker)
                    continue
                grade, policy = _grade(score)
                s.status = "COOLDOWN"
                s.cooldown_remaining = self.cooldown_bars
                s.age = 0
                s.last_evaluated_at = str(df.index[-1])
                self.last_reasons = {"trigger_confirmed": 1}
                target_levels = [float(v) for v in scoring_levels.values() if _finite(v) and
                                 ((direction == "LONG" and float(v) > float(c.close)) or
                                  (direction == "SHORT" and float(v) < float(c.close)))]
                next_level = (min(target_levels) if direction == "LONG" and target_levels else
                              max(target_levels) if target_levels else None)
                t3 = float(c.close) + sign*3*risk
                if next_level is not None:
                    t3 = min(t3, next_level - .05*atr) if sign > 0 else max(t3, next_level + .05*atr)
                t2 = float(c.close) + sign*2*risk
                if (sign > 0 and t3 <= t2) or (sign < 0 and t3 >= t2):
                    self.active.pop(key, None); note("invalid_target_ladder"); continue
                return {"engine": "4B", "symbol": symbol, "direction": direction,
                        "level_name": s.level_name, "level": s.level, "entry": float(c.close),
                        "sweep_extreme": s.failure_extreme, "stop": stop,
                        "t1": float(c.close) + sign*risk, "t2": t2,
                        "t3": t3, "score": score, "grade": grade,
                        "grade_policy": policy, "components": parts, "time": str(df.index[-1]),
                        "event_id": s.event_id, "event_type": "failed_breakout_trap",
                        "holding_window_minutes": "30-60", "review_after_minutes": 30,
                        "time_stop_minutes": 60, "time_stop_basis": "from manual fill",
                        "exit_on_structure_failure": True,
                        "management_note": "Signal-only; monitor manually. No position tracking or exit orders."}
        for name, level, direction in self._candidate_levels(df, levels):
            key = (symbol, name, direction)
            if key in self.active: continue
            broke = _fresh_breakout(c.close, previous.close, level, direction, atr)
            if broke and abs(float(c.close) - float(c.ema9)) / atr > self.max_extension_atr:
                note("breakout_overextended"); continue
            if broke and rvol is not None and rvol >= 1.0:
                event_id = f"{symbol}|{name}|{level:.4f}|{df.index[-1]}"
                self.active[key] = Group4Setup(symbol, direction, name, level, str(df.index[-1]),
                    float(c.high if direction == "LONG" else c.low), status="WAIT_FAILURE",
                    event_id=event_id, breakout_rvol=float(rvol),
                    last_evaluated_at=str(df.index[-1]))
                note("breakout_attempt_recorded")
        self.last_reasons = reasons or {"no_failed_breakout": 1}
        return None
