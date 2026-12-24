from dataclasses import asdict

import numpy as np
import pandas as pd
import pytest

from bot.scoring import minimum_engine_score
from bot.group4_engines import (
    BreakoutRetestContinuation,
    FailedBreakoutTrap,
    Group4Setup,
    _grade,
    _fresh_breakout,
    _tod_rvol,
)


def market_frame(days=6):
    rows = []
    stamps = []
    for day in pd.date_range("2026-11-02", periods=days, freq="B", tz="Asia/Kolkata"):
        for slot in range(75):
            stamp = day + pd.Timedelta(hours=9, minutes=15 + slot * 5)
            stamps.append(stamp)
            rows.append({
                "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0,
                "volume": 100.0, "atr14": 1.0, "ema9": 100.0, "ema21": 99.9,
                "vwap": 99.9, "adx14": 24.0, "plus_di": 25.0, "minus_di": 10.0,
                "ema50": 99.8, "rsi14": 58.0, "macd_hist": 0.10,
                "atr14_expanding": True, "bb_width_expanding": True,
                "bb_squeeze_release": True,
                "bb_width_percentile_100": 65.0, "candle_body_pct": 0.60,
                "close_position": 0.80,
            })
    frame = pd.DataFrame(rows, index=pd.DatetimeIndex(stamps))
    frame.index.name = "time"
    return frame


def test_tod_rvol_uses_prior_sessions_only():
    frame = market_frame()
    frame.iloc[-1, frame.columns.get_loc("volume")] = 250.0
    assert _tod_rvol(frame) == pytest.approx(2.5)


def test_tod_rvol_fails_closed_without_two_prior_sessions():
    frame = market_frame(days=2)
    assert _tod_rvol(frame) is None


def test_tod_rvol_requires_five_prior_sessions():
    frame = market_frame(days=6)
    frame.iloc[-1, frame.columns.get_loc("volume")] = 250.0
    assert _tod_rvol(frame) == pytest.approx(2.5)


def test_engine_4a_confirms_retest_then_separate_continuation():
    frame = market_frame()
    # Supply a genuinely rising completed 15m context for the strict 4A gate.
    trend = np.linspace(95.0, 102.0, len(frame))
    frame.loc[:, "close"] = trend
    frame.loc[:, "open"] = trend - 0.1
    frame.loc[:, "high"] = trend + 0.4
    frame.loc[:, "low"] = trend - 0.4
    frame.iloc[-2, frame.columns.get_loc("volume")] = 80.0
    frame.iloc[-1, frame.columns.get_loc("volume")] = 200.0
    frame.iloc[-1, frame.columns.get_loc("open")] = 101.2
    frame.iloc[-1, frame.columns.get_loc("high")] = 102.4
    frame.iloc[-1, frame.columns.get_loc("low")] = 101.0
    frame.iloc[-1, frame.columns.get_loc("close")] = 102.0
    frame.iloc[-1, frame.columns.get_loc("ema9")] = 101.7
    frame.iloc[-1, frame.columns.get_loc("ema21")] = 101.4
    frame.iloc[-1, frame.columns.get_loc("vwap")] = 101.0
    frame.iloc[-1, frame.columns.get_loc("plus_di")] = 30.0
    frame.iloc[-1, frame.columns.get_loc("minus_di")] = 10.0
    frame.iloc[-1, frame.columns.get_loc("adx14")] = 25.0
    frame.iloc[-2, frame.columns.get_loc("adx14")] = 24.0

    engine = BreakoutRetestContinuation(max_setup_bars=8, max_extension_atr=1.0)
    setup = Group4Setup(
        symbol="TEST", direction="LONG", level_name="PDH", level=100.5,
        breakout_at=str(frame.index[-3]), breakout_extreme=100.2,
        status="WAIT_CONTINUATION", retest_at=str(frame.index[-2]),
        retest_extreme=101.0, retest_trigger=101.5,
        breakout_rvol=1.5, retest_rvol=0.8, event_id="event-4a",
    )
    engine.active[("TEST", "PDH", "LONG")] = setup
    signal = engine.evaluate("TEST", frame, {"PDH": 100.5, "PDL": 90.0, "PWH": 110.0})
    assert signal is not None
    assert signal["engine"] == "4A"
    assert signal["direction"] == "LONG"
    assert signal["event_id"] == "event-4a"
    assert signal["stop"] < signal["entry"] < signal["t1"] < signal["t2"] < signal["t3"]
    assert signal["score"] >= 65
    assert signal["grade_policy"] in {"B", "A", "A+"}
    assert signal["components"]["momentum_confirmation"] == 10
    assert signal["holding_window_minutes"] == "30-60"
    assert signal["review_after_minutes"] == 30
    assert signal["time_stop_minutes"] == 60
    assert signal["time_stop_basis"] == "from manual fill"
    cooldown = engine.active[("TEST", "PDH", "LONG")]
    assert cooldown.status == "COOLDOWN"
    assert cooldown.cooldown_remaining == 3




def test_engine_4a_arms_only_on_fresh_breakout_close():
    frame = market_frame()
    frame.iloc[-1, frame.columns.get_loc("volume")] = 250.0
    frame.iloc[-1, frame.columns.get_loc("open")] = 100.4
    frame.iloc[-1, frame.columns.get_loc("high")] = 101.2
    frame.iloc[-1, frame.columns.get_loc("low")] = 100.3
    frame.iloc[-1, frame.columns.get_loc("close")] = 101.0
    engine = BreakoutRetestContinuation(max_setup_bars=8, max_extension_atr=1.0)
    assert engine.evaluate("TEST", frame, {"PDH": 100.5}) is None
    setups = engine.export_symbol_state("TEST")
    assert len(setups) == 1
    assert setups[0]["level_name"] == "PDH"
    assert setups[0]["breakout_extreme"] == 101.2
    engine.evaluate("TEST", frame, {"PDH": 100.5})
    assert len(engine.export_symbol_state("TEST")) == 1

    already_beyond = frame.copy()
    already_beyond.iloc[-2, already_beyond.columns.get_loc("close")] = 100.8
    engine2 = BreakoutRetestContinuation(max_setup_bars=8, max_extension_atr=1.0)
    engine2.evaluate("TEST", already_beyond, {"PDH": 100.5})
    assert engine2.export_symbol_state("TEST") == []



def test_engine_4a_records_controlled_retest_once_per_completed_candle():
    frame = market_frame()
    frame.iloc[-1, frame.columns.get_loc("volume")] = 80.0
    frame.iloc[-1, frame.columns.get_loc("open")] = 100.7
    frame.iloc[-1, frame.columns.get_loc("high")] = 101.0
    frame.iloc[-1, frame.columns.get_loc("low")] = 100.4
    frame.iloc[-1, frame.columns.get_loc("close")] = 100.6

    engine = BreakoutRetestContinuation(max_setup_bars=8, max_extension_atr=1.0)
    setup = Group4Setup(
        symbol="TEST", direction="LONG", level_name="PDH", level=100.5,
        breakout_at=str(frame.index[-3]), breakout_extreme=101.5,
        status="WAIT_RETEST", breakout_rvol=1.5, event_id="retest-event",
    )
    engine.active[("TEST", "PDH", "LONG")] = setup
    assert engine.evaluate("TEST", frame, {"PDH": 100.5}) is None
    assert setup.status == "WAIT_CONTINUATION"
    assert setup.retest_extreme == 100.4
    assert setup.retest_trigger == 101.0
    assert setup.retest_rvol == pytest.approx(0.8)
    age = setup.age
    engine.evaluate("TEST", frame, {"PDH": 100.5})
    assert setup.age == age
    assert setup.status == "WAIT_CONTINUATION"



def test_engine_4b_requires_close_back_through_and_separate_follow_through():
    frame = market_frame()
    # Failure candle is the penultimate 5m bar; follow-through is the last bar.
    failure = frame.iloc[:-1].copy()
    failure.iloc[-1, failure.columns.get_loc("volume")] = 250.0
    failure.iloc[-1, failure.columns.get_loc("open")] = 100.1
    failure.iloc[-1, failure.columns.get_loc("high")] = 100.2
    failure.iloc[-1, failure.columns.get_loc("low")] = 99.6
    failure.iloc[-1, failure.columns.get_loc("close")] = 99.8

    frame.iloc[-1, frame.columns.get_loc("volume")] = 250.0
    frame.iloc[-1, frame.columns.get_loc("open")] = 99.7
    frame.iloc[-1, frame.columns.get_loc("high")] = 99.9
    frame.iloc[-1, frame.columns.get_loc("low")] = 99.0
    frame.iloc[-1, frame.columns.get_loc("close")] = 99.2
    frame.iloc[-1, frame.columns.get_loc("ema9")] = 99.6
    frame.iloc[-1, frame.columns.get_loc("ema21")] = 99.8
    frame.iloc[-1, frame.columns.get_loc("vwap")] = 100.0
    frame.iloc[-1, frame.columns.get_loc("plus_di")] = 10.0
    frame.iloc[-1, frame.columns.get_loc("minus_di")] = 30.0
    frame.iloc[-1, frame.columns.get_loc("adx14")] = 25.0
    frame.iloc[-2, frame.columns.get_loc("adx14")] = 24.0
    frame.iloc[-1, frame.columns.get_loc("ema50")] = 100.2
    frame.iloc[-1, frame.columns.get_loc("rsi14")] = 42.0
    frame.iloc[-2, frame.columns.get_loc("rsi14")] = 44.0
    frame.iloc[-1, frame.columns.get_loc("macd_hist")] = -0.20
    frame.iloc[-2, frame.columns.get_loc("macd_hist")] = -0.10
    frame.iloc[-1, frame.columns.get_loc("close_position")] = 0.20

    engine = FailedBreakoutTrap(max_setup_bars=8, max_extension_atr=1.0)
    setup = Group4Setup(
        symbol="TEST", direction="LONG", level_name="PDH", level=100.0,
        breakout_at=str(frame.index[-3]), breakout_extreme=101.0,
        status="WAIT_FAILURE", failure_extreme=0.0,
        breakout_rvol=1.5, event_id="event-4b",
    )
    engine.active[("TEST", "PDH", "LONG")] = setup
    levels = {"PDH": 100.0, "PDL": 90.0, "PWL": 85.0}

    assert engine.evaluate("TEST", failure, levels) is None
    assert setup.status == "WAIT_FOLLOW"
    assert setup.failure_extreme == 100.2
    signal = engine.evaluate("TEST", frame, levels)
    assert signal is not None
    assert signal["engine"] == "4B"
    assert signal["direction"] == "SHORT"
    assert signal["event_id"] == "event-4b"
    assert signal["stop"] > signal["entry"] > signal["t1"] > signal["t2"] > signal["t3"]


def test_engine_4b_rejects_repeated_acceptance_outside_level():
    frame = market_frame()
    frame.iloc[-1, frame.columns.get_loc("volume")] = 150.0
    frame.iloc[-1, frame.columns.get_loc("open")] = 101.2
    frame.iloc[-1, frame.columns.get_loc("high")] = 101.8
    frame.iloc[-1, frame.columns.get_loc("low")] = 101.0
    frame.iloc[-1, frame.columns.get_loc("close")] = 101.5
    engine = FailedBreakoutTrap(max_setup_bars=8)
    setup = Group4Setup(
        symbol="TEST", direction="LONG", level_name="PDH", level=100.0,
        breakout_at=str(frame.index[-3]), breakout_extreme=101.0,
        status="WAIT_FAILURE", event_id="accepted-event",
    )
    engine.active[("TEST", "PDH", "LONG")] = setup
    engine.evaluate("TEST", frame, {"PDH": 100.0})
    assert setup.acceptance_bars == 1
    engine.evaluate("TEST", frame, {"PDH": 100.0})
    assert setup.acceptance_bars == 1  # duplicate delivery of same completed candle
    next_bar = frame.iloc[[-1]].copy()
    next_bar.index = pd.DatetimeIndex([frame.index[-1] + pd.Timedelta(minutes=5)])
    next_bar.loc[next_bar.index[0], "close"] = 101.6
    next_bar.loc[next_bar.index[0], "open"] = 101.2
    next_bar.loc[next_bar.index[0], "high"] = 101.8
    next_bar.loc[next_bar.index[0], "low"] = 101.0
    next_frame = pd.concat([frame, next_bar])
    engine.evaluate("TEST", next_frame, {"PDH": 100.0})
    assert ("TEST", "PDH", "LONG") not in engine.active


def test_restore_rejects_expired_or_malformed_state():
    frame = market_frame()
    engine = BreakoutRetestContinuation(max_setup_bars=3)
    row = asdict(Group4Setup(
        symbol="TEST", direction="LONG", level_name="PDH", level=100.0,
        breakout_at=str(frame.index[0]), breakout_extreme=99.0,
        status="WAIT_RETEST", event_id="old",
    ))
    assert engine.restore_symbol_state("TEST", frame, [row]) == 0




def test_group4_cooldown_is_persistable_and_counts_only_new_candles():
    frame = market_frame()
    engine = BreakoutRetestContinuation(max_setup_bars=8, cooldown_bars=2)
    setup = Group4Setup(
        symbol="TEST", direction="LONG", level_name="PDH", level=100.0,
        breakout_at=str(frame.index[-3]), breakout_extreme=101.0,
        status="COOLDOWN", cooldown_remaining=2, event_id="cooldown-event",
        last_evaluated_at=str(frame.index[-2]),
    )
    engine.active[("TEST", "PDH", "LONG")] = setup
    engine.evaluate("TEST", frame, {"PDH": 100.0})
    assert setup.cooldown_remaining == 1
    engine.evaluate("TEST", frame, {"PDH": 100.0})
    assert setup.cooldown_remaining == 1  # duplicate candle does not consume cooldown

    next_bar = frame.iloc[[-1]].copy()
    next_bar.index = pd.DatetimeIndex([frame.index[-1] + pd.Timedelta(minutes=5)])
    next_frame = pd.concat([frame, next_bar])
    engine.evaluate("TEST", next_frame, {"PDH": 100.0})
    assert engine.export_symbol_state("TEST") == []



def test_restore_accepts_valid_state_and_preserves_same_bar_idempotency():
    frame = market_frame()
    setup = Group4Setup(
        symbol="TEST", direction="LONG", level_name="PDH", level=100.0,
        breakout_at=str(frame.index[-2]), breakout_extreme=101.0,
        status="WAIT_RETEST", event_id="valid-event",
        last_evaluated_at=str(frame.index[-1]),
    )
    engine = BreakoutRetestContinuation(max_setup_bars=8)
    assert engine.restore_symbol_state("TEST", frame, [asdict(setup)]) == 1
    restored = engine.active[("TEST", "PDH", "LONG")]
    assert restored.age == 1
    engine.evaluate("TEST", frame, {"PDH": 100.0})
    assert restored.age == 1


def test_restore_rejects_continuation_state_without_its_retest_timestamp():
    frame = market_frame()
    setup = Group4Setup(
        symbol="TEST", direction="LONG", level_name="PDH", level=100.0,
        breakout_at=str(frame.index[-3]), breakout_extreme=101.0,
        status="WAIT_CONTINUATION", retest_at="",
        failure_at=str(frame.index[-1]), retest_extreme=100.0,
        retest_trigger=101.0, event_id="bad-state",
    )
    engine = BreakoutRetestContinuation(max_setup_bars=8)
    assert engine.restore_symbol_state("TEST", frame, [asdict(setup)]) == 0



@pytest.mark.parametrize(
    ("score", "pipeline", "policy"),
    [(64, "REJECT", "B"), (65, "CONFIRMED", "B"),
     (79, "CONFIRMED", "B"), (80, "CONFIRMED", "A"),
     (90, "HIGH_PRIORITY", "A+")],
)
def test_group4_grade_bands(score, pipeline, policy):
    assert _grade(score) == (pipeline, policy)


def test_group4_floor_honors_higher_configured_threshold():
    assert minimum_engine_score('4A', 50) == 65
    assert minimum_engine_score('4B', 75) == 75


def test_breakout_requires_a_fresh_close_across_the_level():
    assert _fresh_breakout(101.0, 100.0, 100.5, "LONG", 1.0)
    assert not _fresh_breakout(101.2, 101.0, 100.5, "LONG", 1.0)
    assert _fresh_breakout(99.0, 100.0, 99.5, "SHORT", 1.0)
    assert not _fresh_breakout(99.0, 99.0, 99.5, "SHORT", 1.0)


def test_candidate_level_aliases_are_deduplicated_and_candidate_bar_is_excluded():
    frame = market_frame()
    frame.iloc[-1, frame.columns.get_loc("high")] = 150.0
    engine = BreakoutRetestContinuation(max_extension_atr=1.0)
    rows = engine._candidate_levels(frame, {"PDH": 100.5, "PWH": 100.51})
    assert len([row for row in rows if row[2] == "LONG"]) == 1
    assert all(row[1] < 150.0 for row in rows)


def test_engine_4a_rejects_wrong_side_stop():
    frame = market_frame()
    frame.iloc[-1, frame.columns.get_loc("volume")] = 200.0
    frame.iloc[-1, frame.columns.get_loc("open")] = 101.2
    frame.iloc[-1, frame.columns.get_loc("high")] = 102.4
    frame.iloc[-1, frame.columns.get_loc("low")] = 101.0
    frame.iloc[-1, frame.columns.get_loc("close")] = 102.0
    frame.iloc[-1, frame.columns.get_loc("ema9")] = 101.7
    frame.iloc[-1, frame.columns.get_loc("ema21")] = 101.4
    frame.iloc[-1, frame.columns.get_loc("vwap")] = 101.0
    frame.iloc[-1, frame.columns.get_loc("plus_di")] = 30.0
    frame.iloc[-1, frame.columns.get_loc("minus_di")] = 10.0
    frame.iloc[-1, frame.columns.get_loc("adx14")] = 25.0
    frame.iloc[-2, frame.columns.get_loc("adx14")] = 24.0
    engine = BreakoutRetestContinuation(max_setup_bars=8, max_extension_atr=1.0)
    setup = Group4Setup(
        symbol="TEST", direction="LONG", level_name="PDH", level=100.5,
        breakout_at=str(frame.index[-3]), breakout_extreme=100.2,
        status="WAIT_CONTINUATION", retest_at=str(frame.index[-2]),
        retest_extreme=103.0, retest_trigger=101.5,
        breakout_rvol=1.5, retest_rvol=0.8, event_id="bad-stop",
    )
    engine.active[("TEST", "PDH", "LONG")] = setup
    assert engine.evaluate("TEST", frame, {"PDH": 100.5}) is None
    assert engine.last_reasons.get("invalid_stop") == 1


def test_structure_cap_cannot_invert_t3_below_t2():
    frame = market_frame()
    frame.iloc[-2, frame.columns.get_loc("volume")] = 80.0
    frame.iloc[-1, frame.columns.get_loc("volume")] = 200.0
    frame.iloc[-1, frame.columns.get_loc("open")] = 101.2
    frame.iloc[-1, frame.columns.get_loc("high")] = 102.4
    frame.iloc[-1, frame.columns.get_loc("low")] = 101.0
    frame.iloc[-1, frame.columns.get_loc("close")] = 102.0
    frame.iloc[-1, frame.columns.get_loc("ema9")] = 101.7
    frame.iloc[-1, frame.columns.get_loc("ema21")] = 101.4
    frame.iloc[-1, frame.columns.get_loc("vwap")] = 101.0
    frame.iloc[-1, frame.columns.get_loc("plus_di")] = 30.0
    frame.iloc[-1, frame.columns.get_loc("minus_di")] = 10.0
    frame.iloc[-1, frame.columns.get_loc("adx14")] = 25.0
    frame.iloc[-2, frame.columns.get_loc("adx14")] = 24.0
    engine = BreakoutRetestContinuation(max_setup_bars=8, max_extension_atr=1.0)
    setup = Group4Setup(
        symbol="TEST", direction="LONG", level_name="PDH", level=100.5,
        breakout_at=str(frame.index[-3]), breakout_extreme=100.2,
        status="WAIT_CONTINUATION", retest_at=str(frame.index[-2]),
        retest_extreme=101.85, retest_trigger=101.5,
        breakout_rvol=1.5, retest_rvol=0.8, event_id="bad-target",
    )
    engine.active[("TEST", "PDH", "LONG")] = setup
    signal = engine.evaluate("TEST", frame, {"PDH": 100.5, "PWH": 102.44})
    assert signal is None
    # The earlier structural-room blocker correctly rejects this before target construction.
    assert engine.last_reasons.get("insufficient_or_unknown_target_room") == 1



def test_group4_score_rewards_directional_rsi_macd_and_expansion():
    frame = market_frame()
    engine = BreakoutRetestContinuation()
    stop = 99.0
    aligned = frame.copy()
    aligned.iloc[-1, aligned.columns.get_loc("ema50")] = 99.0
    aligned.iloc[-1, aligned.columns.get_loc("rsi14")] = 60.0
    aligned.iloc[-2, aligned.columns.get_loc("rsi14")] = 57.0
    aligned.iloc[-1, aligned.columns.get_loc("macd_hist")] = 0.25
    aligned.iloc[-2, aligned.columns.get_loc("macd_hist")] = 0.10
    aligned.iloc[-1, aligned.columns.get_loc("close_position")] = 0.85
    score_aligned, parts_aligned, _, _ = engine._common_score(
        aligned, "LONG", 24, stop, 1.8, {"PWH": 120.0}
    )
    assert parts_aligned["momentum_confirmation"] == 10
    assert parts_aligned["volatility_regime"] == 10

    opposed = aligned.copy()
    opposed.iloc[-1, opposed.columns.get_loc("rsi14")] = 43.0
    opposed.iloc[-2, opposed.columns.get_loc("rsi14")] = 45.0
    opposed.iloc[-1, opposed.columns.get_loc("macd_hist")] = -0.2
    opposed.iloc[-2, opposed.columns.get_loc("macd_hist")] = -0.1
    score_opposed, parts_opposed, _, _ = engine._common_score(
        opposed, "LONG", 24, stop, 1.8, {"PWH": 120.0}
    )
    assert parts_opposed["momentum_confirmation"] == 0
    assert score_aligned > score_opposed



def test_index_has_no_synthetic_rvol_or_volume_score():
    from bot.group4_engines import _participation
    frame = market_frame()
    assert _participation("NIFTY-INDEX", frame) is None
    engine = BreakoutRetestContinuation()
    score, parts, _, _ = engine._common_score(
        frame, "LONG", 24, 99.0, None, {"PWH": 120.0}, is_index=True
    )
    assert parts["participation"] == 0
    assert parts["timing_data"] == 5


def test_missing_target_structure_is_not_treated_as_clear_room():
    frame = market_frame()
    engine = BreakoutRetestContinuation()
    _, _, room_clear, blockers = engine._common_score(
        frame, "LONG", 24, 99.0, 1.8, {"PDL": 90.0}
    )
    assert room_clear is False
    assert "insufficient_or_unknown_target_room" in blockers


def test_completed_15m_bias_uses_only_full_three_bar_buckets():
    from bot.group4_engines import _higher_timeframe_bias
    frame = market_frame()
    bias = _higher_timeframe_bias(frame)
    assert bias == "NEUTRAL"
    # An incomplete final 15m bucket must not be incorporated.
    truncated = frame.iloc[:-1].copy()
    assert _higher_timeframe_bias(truncated) == "NEUTRAL"



def test_completed_15m_bias_detects_direction_without_partial_bucket():
    from bot.group4_engines import _higher_timeframe_bias
    frame = market_frame()
    rising = np.linspace(100.0, 115.0, len(frame))
    frame.loc[:, "close"] = rising
    frame.loc[:, "open"] = rising - 0.1
    frame.loc[:, "high"] = rising + 0.2
    frame.loc[:, "low"] = rising - 0.2
    assert _higher_timeframe_bias(frame) == "LONG"

    falling = np.linspace(115.0, 100.0, len(frame))
    frame.loc[:, "close"] = falling
    frame.loc[:, "open"] = falling + 0.1
    frame.loc[:, "high"] = falling + 0.2
    frame.loc[:, "low"] = falling - 0.2
    assert _higher_timeframe_bias(frame) == "SHORT"



def test_restore_rejects_previous_session_setup_even_when_candle_is_retained():
    frame = market_frame(days=2)
    prior_session = frame.index[74]
    current_session = frame.index[-1]
    assert prior_session.date() != current_session.date()
    setup = Group4Setup(
        symbol="TEST", direction="LONG", level_name="PDH", level=100.0,
        breakout_at=str(prior_session), breakout_extreme=101.0,
        status="WAIT_RETEST", event_id="previous-session-event",
    )
    engine = BreakoutRetestContinuation(max_setup_bars=8)
    assert engine.restore_symbol_state("TEST", frame, [asdict(setup)]) == 0
    assert engine.export_symbol_state("TEST") == []


def test_engine_4a_requires_directionally_aligned_completed_15m_trend():
    frame = market_frame()
    engine = BreakoutRetestContinuation()
    _, _, _, blockers = engine._common_score(
        frame, "LONG", 24, 99.0, 1.8, {"PWH": 120.0},
        require_htf_alignment=True, min_adx=18.0,
    )
    assert "neutral_completed_15m_trend" in blockers

    short_history = market_frame(days=1)
    _, _, _, missing_blockers = engine._common_score(
        short_history, "LONG", 24, 99.0, 1.8, {"PWH": 120.0},
        require_htf_alignment=True, min_adx=18.0,
    )
    assert "missing_completed_15m_trend" in missing_blockers


def test_engine_4a_requires_minimum_adx_18_even_when_15m_trend_aligns():
    frame = market_frame()
    trend = np.linspace(95.0, 102.0, len(frame))
    frame.loc[:, "close"] = trend
    frame.loc[:, "open"] = trend - 0.1
    frame.loc[:, "high"] = trend + 0.4
    frame.loc[:, "low"] = trend - 0.4
    frame.iloc[-1, frame.columns.get_loc("adx14")] = 17.9
    frame.iloc[-2, frame.columns.get_loc("adx14")] = 17.0

    engine = BreakoutRetestContinuation()
    _, _, _, blockers = engine._common_score(
        frame, "LONG", 24, 99.0, 1.8, {"PWH": 120.0},
        require_htf_alignment=True, min_adx=18.0,
    )
    assert "adx_below_minimum" in blockers
    assert not any(reason.endswith("15m_trend") for reason in blockers)
