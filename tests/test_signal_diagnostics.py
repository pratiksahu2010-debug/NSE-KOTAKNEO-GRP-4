from bot.diagnostics import SignalDiagnostics


def test_signal_diagnostics_counts_and_resets():
    diagnostics = SignalDiagnostics()
    diagnostics.inc("engine_a_evaluations")
    diagnostics.inc("engine_a_evaluations")
    diagnostics.inc("engine_a_reject_score")
    snapshot = diagnostics.snapshot()
    assert snapshot["counts"] == {
        "engine_a_evaluations": 2,
        "engine_a_reject_score": 1,
    }
    assert "engine_a_evaluations=2" in diagnostics.render()
    diagnostics.reset()
    assert diagnostics.snapshot()["counts"] == {}
    assert diagnostics.render() == "no completed-candle evaluations in interval"


def test_candidate_id_is_stable_and_unique_per_candle():
    diagnostics = SignalDiagnostics()
    signal = {"engine": "A", "symbol": "NSE:TEST-EQ", "direction": "LONG", "time": "2026-12-21T10:00"}
    first = diagnostics.candidate_id(signal)
    assert first == diagnostics.candidate_id(signal)
    assert first != diagnostics.candidate_id({**signal, "time": "2026-12-21T10:05"})
    diagnostics.reject(signal, "test rejection")
    assert diagnostics.published()["recent_rejections"][-1]["candidate_id"] == first
