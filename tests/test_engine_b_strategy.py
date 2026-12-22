import pandas as pd

from bot.engines import SwingSweepCHOCH
from bot.indicators import add_indicators
from bot.scoring import ENGINE_B_WEIGHTS, minimum_engine_score, score_engine_b


def _trend_frame(rows=180):
    idx = pd.date_range("2026-12-21 09:15", periods=rows, freq="5min", tz="Asia/Kolkata")
    close = [100.0 + i * 0.10 for i in range(rows)]
    return pd.DataFrame({
        "open": [v - 0.04 for v in close],
        "high": [v + 0.20 for v in close],
        "low": [v - 0.20 for v in close],
        "close": close,
        "volume": [1000.0] * rows,
    }, index=idx)


def _with_indicators(frame):
    result = add_indicators(frame)
    # Use a deterministic high-volume breakout/retest fixture.
    result.loc[result.index[-1], "volume"] = 2200.0
    return add_indicators(result[["open", "high", "low", "close", "volume"]])


def test_engine_b_score_is_independent_100_point_model():
    score, parts = score_engine_b({key: 999 for key in ENGINE_B_WEIGHTS})
    assert score == 100
    assert sum(ENGINE_B_WEIGHTS.values()) == 100
    assert sum(parts.values()) == 100
    assert minimum_engine_score("B", 75) == 80


def test_engine_b_requires_full_completed_15m_bars():
    frame = _trend_frame(180)
    engine = SwingSweepCHOCH()
    context = engine._completed_15m_context(frame)
    assert context is not None
    # An extra partial 5m bar must not be included in the 15m context.
    partial = pd.concat([frame, frame.iloc[[-1]].set_axis(
        [frame.index[-1] + pd.Timedelta(minutes=5)]
    )])
    context_partial = engine._completed_15m_context(partial)
    assert context_partial is not None
    assert context_partial.index[-1] == context.index[-1]


def test_engine_b_setup_state_round_trip_and_corrupt_state_rejection():
    frame = _trend_frame(180)
    engine = SwingSweepCHOCH()
    stamp = str(frame.index[-2])
    record = {
        "symbol": "NSE:TEST-EQ", "direction": "LONG", "level": 117.0,
        "breakout_extreme": 116.8, "breakout_at": stamp, "breakout_index": 178,
        "status": "WAIT_RETEST", "retest_extreme": 0.0, "retest_trigger": 0.0,
        "retest_at": "", "retest_index": -1,
    }
    assert engine.restore_symbol_state("NSE:TEST-EQ", frame, [record]) == 1
    assert engine.export_symbol_state("NSE:TEST-EQ")[0]["level_name"] == "RANGE_BREAKOUT_RETEST"
    assert len(engine.export_symbol_state("NSE:TEST-EQ")) == 1
    bad = dict(record, level=float("nan"))
    other = SwingSweepCHOCH()
    assert other.restore_symbol_state("NSE:TEST-EQ", frame, [bad]) == 0


def test_engine_b_rejects_non_finite_market_data():
    frame = add_indicators(_trend_frame(180))
    frame.iloc[-1, frame.columns.get_loc("high")] = float("nan")
    engine = SwingSweepCHOCH()
    assert engine.evaluate("NSE:TEST-EQ", frame) is None
    assert engine.last_reasons == {"invalid_ohlc_or_atr": 1}


def test_engine_b_requires_breakout_then_retest_then_later_continuation():
    base = _trend_frame(180)
    # A short, tight pause leaves the higher-timeframe trend intact.
    for i in range(30):
        pos = len(base) - 30 + i
        base.iloc[pos, base.columns.get_loc("open")] = 117.86
        base.iloc[pos, base.columns.get_loc("high")] = 118.05
        base.iloc[pos, base.columns.get_loc("low")] = 117.82
        base.iloc[pos, base.columns.get_loc("close")] = 117.98
    engine = SwingSweepCHOCH()

    def append_bar(frame, stamp, o, h, low, close, volume=2200):
        row = pd.DataFrame({
            "open": [o], "high": [h], "low": [low],
            "close": [close], "volume": [volume],
        }, index=[stamp])
        return pd.concat([frame, row])

    breakout_at = base.index[-1] + pd.Timedelta(minutes=5)
    breakout = append_bar(base, breakout_at, 118.00, 118.30, 117.95, 118.22)
    breakout = add_indicators(breakout)
    assert engine.evaluate("NSE:TEST-EQ", breakout) is None
    assert engine.last_reasons.get("breakout_setup_armed") == 1

    retest_at = breakout_at + pd.Timedelta(minutes=5)
    retest = append_bar(breakout[["open", "high", "low", "close", "volume"]],
                        retest_at, 118.12, 118.24, 118.00, 118.20)
    retest = add_indicators(retest)
    assert engine.evaluate("NSE:TEST-EQ", retest) is None
    assert engine.last_reasons.get("retest_confirmed") == 1

    continuation_at = retest_at + pd.Timedelta(minutes=5)
    continuation = append_bar(retest[["open", "high", "low", "close", "volume"]],
                              continuation_at, 118.20, 118.34, 118.15, 118.31)
    continuation = add_indicators(continuation)
    signal = engine.evaluate("NSE:TEST-EQ", continuation)
    assert signal is not None
    assert signal["engine"] == "B"
    assert signal["direction"] == "LONG"
    assert signal["level_name"] == "RANGE_BREAKOUT_RETEST"
    assert signal["holding_window_minutes"] == "30-60"
    assert signal["score"] == sum(signal["components"].values())


def test_engine_b_short_breakout_retest_continuation_path():
    idx = pd.date_range("2026-12-21 09:15", periods=180, freq="5min", tz="Asia/Kolkata")
    close = [150.0 - i * 0.10 for i in range(180)]
    base = pd.DataFrame({
        "open": [v + 0.04 for v in close],
        "high": [v + 0.20 for v in close],
        "low": [v - 0.20 for v in close],
        "close": close,
        "volume": [1000.0] * 180,
    }, index=idx)
    for i in range(30):
        pos = len(base) - 30 + i
        base.iloc[pos, base.columns.get_loc("open")] = 132.14
        base.iloc[pos, base.columns.get_loc("high")] = 132.18
        base.iloc[pos, base.columns.get_loc("low")] = 131.95
        base.iloc[pos, base.columns.get_loc("close")] = 132.02
    engine = SwingSweepCHOCH()

    def append_bar(frame, stamp, o, h, low, close, volume=2200):
        row = pd.DataFrame({
            "open": [o], "high": [h], "low": [low],
            "close": [close], "volume": [volume],
        }, index=[stamp])
        return pd.concat([frame, row])

    breakout_at = base.index[-1] + pd.Timedelta(minutes=5)
    breakout = add_indicators(append_bar(base, breakout_at, 132.00, 132.05, 131.70, 131.78))
    assert engine.evaluate("NSE:TEST-EQ", breakout) is None
    assert engine.last_reasons.get("breakout_setup_armed") == 1

    retest_at = breakout_at + pd.Timedelta(minutes=5)
    retest = add_indicators(append_bar(
        breakout[["open", "high", "low", "close", "volume"]],
        retest_at, 131.88, 132.00, 131.76, 131.80,
    ))
    assert engine.evaluate("NSE:TEST-EQ", retest) is None
    assert engine.last_reasons.get("retest_confirmed") == 1

    continuation_at = retest_at + pd.Timedelta(minutes=5)
    continuation = add_indicators(append_bar(
        retest[["open", "high", "low", "close", "volume"]],
        continuation_at, 131.80, 131.88, 131.65, 131.71,
    ))
    signal = engine.evaluate("NSE:TEST-EQ", continuation)
    assert signal is not None
    assert signal["engine"] == "B"
    assert signal["direction"] == "SHORT"
    assert signal["score"] >= 80
