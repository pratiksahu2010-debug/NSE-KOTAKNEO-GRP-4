import pandas as pd

from bot.engines import PDHPDLReversal
from bot.scoring import ENGINE_A_WEIGHTS, score_engine_a, classify_engine_a, minimum_engine_score
from bot.evidence import indicator_evidence


def _frame(rows=60):
    index = pd.date_range("2026-12-21 09:15", periods=rows, freq="5min", tz="Asia/Kolkata")
    data = {
        "open": [100.0] * rows,
        "high": [101.0] * rows,
        "low": [99.5] * rows,
        "close": [100.0] * rows,
        "volume": [1000.0] * rows,
        "atr14": [1.0] * rows,
        "ema9": [100.2] * rows,
        "ema21": [100.1] * rows,
        "ema50": [99.8] * rows,
        "rsi14": [55.0] * rows,
        "adx14": [25.0] * rows,
        "plus_di": [30.0] * rows,
        "minus_di": [15.0] * rows,
        "vwap": [99.8] * rows,
        "rvol20": [1.5] * rows,
        "atr_pct": [0.5] * rows,
        "ema21_slope": [0.05] * rows,
        # MACD intentionally absent: Engine A must not depend on it.
    }
    return pd.DataFrame(data, index=index)


def _evidence(*_args, **_kwargs):
    return {
        "ema": 10, "vwap": 5, "rsi": 10, "adx_di": 5,
        "volume": 5, "volatility": 5,
    }


def test_engine_a_arms_on_quality_pdl_sweep_and_waits_for_later_break():
    frame = _frame()
    frame.iloc[-1, frame.columns.get_loc("open")] = 100.0
    frame.iloc[-1, frame.columns.get_loc("high")] = 100.45
    frame.iloc[-1, frame.columns.get_loc("low")] = 99.70
    frame.iloc[-1, frame.columns.get_loc("close")] = 100.35

    engine = PDHPDLReversal()
    levels = {"PDL": 100.0, "PDH": 110.0, "PWL": 95.0, "PWH": 115.0}

    assert engine.evaluate("NSE:TEST-EQ", frame, levels, _evidence) is None
    active = engine.export_symbol_state("NSE:TEST-EQ")
    assert len(active) == 1
    assert active[0]["level_name"] == "PDL"
    assert active[0]["sweep_score"] > 0
    assert active[0]["reclaim_score"] > 0

    next_frame = pd.concat([frame, frame.iloc[[-1]].copy()])
    next_frame.iloc[-1, next_frame.columns.get_loc("open")] = 100.40
    next_frame.iloc[-1, next_frame.columns.get_loc("high")] = 100.70
    next_frame.iloc[-1, next_frame.columns.get_loc("low")] = 100.30
    next_frame.iloc[-1, next_frame.columns.get_loc("close")] = 100.65
    next_frame.index = frame.index.append(
        pd.DatetimeIndex([frame.index[-1] + pd.Timedelta(minutes=5)])
    )

    signal = engine.evaluate("NSE:TEST-EQ", next_frame, levels, _evidence)
    assert signal is not None
    assert signal["engine"] == "A"
    assert signal["direction"] == "LONG"
    assert signal["level_name"] == "PDL"
    assert signal["score"] == sum(signal["components"].values())
    assert signal["score"] >= 90
    assert signal["grade"] == "HIGH_PRIORITY"
    assert "macd" not in signal["components"]
    assert engine.export_symbol_state("NSE:TEST-EQ") == []


def test_engine_a_rejects_touch_without_reclaim_or_weak_rejection_wick():
    frame = _frame()
    frame.iloc[-1, frame.columns.get_loc("low")] = 99.80
    frame.iloc[-1, frame.columns.get_loc("close")] = 99.95
    engine = PDHPDLReversal()

    assert engine.evaluate(
        "NSE:TEST-EQ", frame,
        {"PDL": 100.0, "PDH": 110.0}, _evidence
    ) is None
    assert engine.export_symbol_state("NSE:TEST-EQ") == []


def test_engine_a_opening_range_is_available_after_sixth_bar_completes():
    frame = _frame(7)
    engine = PDHPDLReversal()
    levels = engine._opening_range_levels(frame)
    assert "ORH" in levels and "ORL" in levels
    assert levels["ORH"] == 101.0
    assert levels["ORL"] == 99.5

    sixth_opening_bar = frame.iloc[:6].copy()
    levels_at_0945 = engine._opening_range_levels(sixth_opening_bar)
    assert levels_at_0945["ORH"] == 101.0
    assert levels_at_0945["ORL"] == 99.5


def test_engine_a_rejects_legacy_setup_payload_missing_quality_scores():
    frame = _frame()
    legacy = [{
        "level_name": "PDL",
        "symbol": "NSE:TEST-EQ",
        "direction": "LONG",
        "level": 100.0,
        "extreme": 99.7,
        "trigger": 100.5,
        "created_at": str(frame.index[-2]),
        "created_index": len(frame) - 2,
        "status": "WAIT_TRIGGER",
    }]
    engine = PDHPDLReversal()
    assert engine.restore_symbol_state("NSE:TEST-EQ", frame, legacy) == 0
    assert engine.export_symbol_state("NSE:TEST-EQ") == []


def test_engine_a_score_is_100_point_model_without_macd():
    score, parts = score_engine_a({
        "sweep": 20, "reclaim": 15, "structure": 15, "ema": 10,
        "vwap": 10, "rsi": 10, "adx_di": 8, "rvol": 7,
        "volatility": 5, "macd": 100,
    })
    assert score == 100
    assert sum(ENGINE_A_WEIGHTS.values()) == 100
    assert "macd" not in parts


def test_engine_a_indicator_evidence_does_not_require_macd_column():
    evidence = indicator_evidence(_frame(), "LONG", "A")
    assert evidence["macd"] == 0


def test_engine_a_selective_grade_thresholds():
    assert classify_engine_a(69) == "REJECT"
    assert classify_engine_a(70) == "WATCH"
    assert classify_engine_a(79) == "WATCH"
    assert classify_engine_a(80) == "CONFIRMED"
    assert classify_engine_a(89) == "CONFIRMED"
    assert classify_engine_a(90) == "HIGH_PRIORITY"


def test_engine_minimum_scores_enforce_selective_floor():
    assert minimum_engine_score("A", 75) == 80
    assert minimum_engine_score("A", 85) == 85
    assert minimum_engine_score("B", 75) == 80
