from datetime import datetime
from zoneinfo import ZoneInfo

from bot.candles import CandleBuilder
from bot.diagnostics import SignalDiagnostics


IST = ZoneInfo("Asia/Kolkata")


def test_candle_snapshot_reports_open_and_completed_bars_without_finalizing():
    builder = CandleBuilder(max_history=10)
    first = datetime(2026, 12, 24, 9, 15, 5, tzinfo=IST)
    next_bucket = datetime(2026, 12, 24, 9, 20, 20, tzinfo=IST)

    assert builder.update("RELIANCE", first, 100.0, 1000) is None
    closed = builder.update("RELIANCE", next_bucket, 101.0, 1010)

    assert closed is not None
    assert closed["time"] == first.replace(minute=15, second=0, microsecond=0)
    state = builder.snapshot()["RELIANCE"]
    assert state["history_bars"] == 1
    assert state["open_bucket"] == next_bucket.replace(minute=20, second=0, microsecond=0).isoformat()
    assert state["open_bucket_partial"] is True
    assert state["last_completed_epoch"] == closed["time"].timestamp()
    assert len(builder.history["RELIANCE"]) == 1


def test_symbol_diagnostics_are_separate_and_published():
    diagnostics = SignalDiagnostics()
    diagnostics.inc_symbol("RELIANCE", "completed_bars")
    diagnostics.inc_symbol("RELIANCE", "engine_a_evaluations")
    diagnostics.inc_symbol("HDFCBANK", "completed_bars", 2)

    published = diagnostics.published()
    assert published["per_symbol"]["RELIANCE"] == {
        "completed_bars": 1,
        "engine_a_evaluations": 1,
    }
    assert published["per_symbol"]["HDFCBANK"]["completed_bars"] == 2
    assert diagnostics.snapshot()["counts"] == {}
