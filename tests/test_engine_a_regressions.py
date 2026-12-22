import pandas as pd
from bot.engines import PDHPDLReversal

def _frame(rows=500):
    idx = pd.date_range("2026-12-21 09:15", periods=rows, freq="5min", tz="Asia/Kolkata")
    data = {
        "open": [100.0] * rows, "high": [101.0] * rows,
        "low": [99.5] * rows, "close": [100.0] * rows,
        "volume": [1000.0] * rows, "atr14": [1.0] * rows,
    }
    return pd.DataFrame(data, index=idx)

def _evidence(*args, **kwargs):
    return {"ema": 10, "vwap": 5, "rsi": 10, "adx_di": 5, "volume": 5, "volatility": 5}

def _sweep(frame):
    frame.iloc[-1, frame.columns.get_loc("high")] = 100.45
    frame.iloc[-1, frame.columns.get_loc("low")] = 99.70
    frame.iloc[-1, frame.columns.get_loc("close")] = 100.35
    return frame

def _confirm(frame):
    row = frame.iloc[[-1]].copy()
    row.index = pd.DatetimeIndex([frame.index[-1] + pd.Timedelta(minutes=5)])
    row.iloc[0, row.columns.get_loc("open")] = 100.40
    row.iloc[0, row.columns.get_loc("high")] = 100.70
    row.iloc[0, row.columns.get_loc("low")] = 100.30
    row.iloc[0, row.columns.get_loc("close")] = 100.65
    return row

def test_setup_confirms_after_500_bar_deque_rolls():
    frame = _sweep(_frame())
    engine = PDHPDLReversal()
    assert engine.evaluate("X", frame, {"PDL": 100.0}, _evidence) is None
    rolled = pd.concat([frame.iloc[1:], _confirm(frame)])
    signal = engine.evaluate("X", rolled, {"PDL": 100.0}, _evidence)
    assert signal and signal["direction"] == "LONG"

def test_same_sweep_event_cannot_emit_sibling_level_signals():
    frame = _sweep(_frame(60))
    engine = PDHPDLReversal()
    levels = {"PDL": 100.0, "PWL": 100.0}
    assert engine.evaluate("X", frame, levels, _evidence) is None
    assert len(engine.export_symbol_state("X")) == 2
    later = pd.concat([frame, _confirm(frame)])
    assert engine.evaluate("X", later, levels, _evidence) is not None
    assert engine.export_symbol_state("X") == []

def test_corrupt_legacy_setup_without_quality_is_not_restored():
    frame = _frame(60)
    record = {"level_name": "PDL", "symbol": "X", "direction": "LONG",
              "level": 100.0, "extreme": 99.7, "trigger": 100.5,
              "created_at": str(frame.index[-2]), "status": "WAIT_TRIGGER"}
    engine = PDHPDLReversal()
    assert engine.restore_symbol_state("X", frame, [record]) == 0

def test_sixth_opening_bar_is_available_when_completed():
    frame = _frame(6)
    engine = PDHPDLReversal()
    levels = engine._opening_range_levels(frame)
    assert levels == {"ORH": 101.0, "ORL": 99.5}

def test_invalid_level_is_ignored_and_invalid_ohlc_fails_closed():
    frame = _frame(60)
    engine = PDHPDLReversal()
    assert engine.evaluate("X", frame, {"PDL": float("nan")}, _evidence) is None
    frame.iloc[-1, frame.columns.get_loc("high")] = 90.0
    assert engine.evaluate("X", frame, {"PDL": 100.0}, _evidence) is None
    assert engine.last_reasons == {"invalid_ohlc": 1}
