import pandas as pd

from bot.engines import PDHPDLReversal, SwingSweepCHOCH


def test_engine_a_exposes_no_sweep_reason_without_changing_candidate_result():
    index = pd.date_range("2026-12-21 09:15", periods=60, freq="5min")
    frame = pd.DataFrame({
        "open": [100.0] * 60,
        "high": [101.0] * 60,
        "low": [99.0] * 60,
        "close": [100.0] * 60,
        "atr14": [1.0] * 60,
    }, index=index)
    engine = PDHPDLReversal()

    result = engine.evaluate(
        "NSE:TEST-EQ",
        frame,
        {"PDL": 90.0, "PDH": 110.0, "PWL": 80.0, "PWH": 120.0},
        lambda *_args: {},
    )

    assert result is None
    assert engine.last_reasons == {"no_sweep": 6}


def test_engine_a_exposes_insufficient_history_reason():
    index = pd.date_range("2026-12-21 09:15", periods=20, freq="5min")
    frame = pd.DataFrame({"atr14": [1.0] * 20}, index=index)
    engine = PDHPDLReversal()

    assert engine.evaluate("NSE:TEST-EQ", frame, {}, lambda *_args: {}) is None
    assert engine.last_reasons == {"insufficient_history": 1}


def test_engine_b_exposes_insufficient_history_reason():
    index = pd.date_range("2026-12-21 09:15", periods=20, freq="5min")
    frame = pd.DataFrame({"atr14": [1.0] * 20}, index=index)
    engine = SwingSweepCHOCH()

    assert engine.evaluate("NSE:TEST-EQ", frame, lambda *_args: {}) is None
    assert engine.last_reasons == {"insufficient_history": 1}
