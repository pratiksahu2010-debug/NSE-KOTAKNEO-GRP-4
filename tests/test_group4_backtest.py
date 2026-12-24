import pandas as pd
import pytest

from scripts.backtest_group4 import simulate_horizons


def _signal(direction="LONG"):
    if direction == "LONG":
        return {"direction": direction, "entry": 100.0, "stop": 99.0,
                "t1": 101.0, "t2": 102.0, "t3": 103.0}
    return {"direction": direction, "entry": 100.0, "stop": 101.0,
            "t1": 99.0, "t2": 98.0, "t3": 97.0}


def _future(open_=100.0, high=100.5, low=99.5, close=100.0):
    index = pd.date_range("2026-12-01 10:00", periods=12, freq="5min",
                          tz="Asia/Kolkata")
    return pd.DataFrame({
        "open": [open_] * 12, "high": [high] * 12,
        "low": [low] * 12, "close": [close] * 12,
        "volume": [1000.0] * 12,
    }, index=index)


def test_backtest_uses_conservative_stop_first_when_stop_and_t2_hit_same_bar():
    future = _future(high=102.2, low=98.8, close=101.0)
    result = simulate_horizons(_signal(), future)
    assert result["r_30m"] == pytest.approx(-1.0)
    assert result["r_45m"] == pytest.approx(-1.0)
    assert result["r_60m"] == pytest.approx(-1.0)
    assert result["exit_30m"] == "stop"


def test_backtest_records_t2_exit_and_round_trip_costs():
    future = _future(high=102.2, low=99.5, close=101.5)
    result = simulate_horizons(_signal(), future, cost_bps=10)
    assert result["r_30m"] == pytest.approx(1.9)
    assert result["exit_60m"] == "target2"


def test_backtest_marks_open_trade_at_30_45_and_60_minute_closes():
    future = _future(high=101.2, low=99.5, close=101.0)
    result = simulate_horizons(_signal(), future)
    assert result["r_30m"] == pytest.approx(1.0)
    assert result["r_45m"] == pytest.approx(1.0)
    assert result["r_60m"] == pytest.approx(1.0)
    assert result["exit_60m"] == "time_exit"


def test_backtest_handles_put_direction_symmetrically():
    future = _future(high=100.5, low=97.8, close=98.5)
    result = simulate_horizons(_signal("SHORT"), future)
    assert result["r_30m"] == pytest.approx(2.0)
    assert result["exit_30m"] == "target2"



def test_backtest_enters_at_next_bar_open_and_recomputes_actual_fill_risk():
    future = _future(open_=99.8, high=101.2, low=99.5, close=101.0)
    result = simulate_horizons(_signal(), future)
    assert result["entry_price"] == pytest.approx(99.8)
    assert result["signal_close"] == pytest.approx(100.0)
    assert result["r_30m"] == pytest.approx(1.5)


@pytest.mark.parametrize(
    "open_, reason",
    [
        (98.5, "next_open_at_or_through_stop"),
        (102.5, "next_open_at_or_beyond_t2"),
        (100.5, "next_open_reward_risk_below_2"),
    ],
)
def test_backtest_skips_next_open_that_invalidates_published_trade(open_, reason):
    result = simulate_horizons(_signal(), _future(open_=open_))
    assert result["entry_skipped"] is True
    assert result["skip_reason"] == reason


def test_backtest_rejects_negative_cost_assumption():
    with pytest.raises(ValueError, match="cost_bps"):
        simulate_horizons(_signal(), _future(), cost_bps=-1)


def test_backtest_does_not_count_overnight_session_boundary_as_intraday_time():
    future = _future()
    future.index = list(future.index[:9]) + list(
        pd.date_range("2026-12-02 09:15", periods=3, freq="5min", tz="Asia/Kolkata")
    )
    result = simulate_horizons(_signal(), future)
    assert "r_30m" not in result
    assert "r__45m" not in result
    assert "r_60m" not in result


def test_backtest_does_not_count_missing_five_minute_candles_as_elapsed_time():
    future = _future().drop(_future().index[2])
    result = simulate_horizons(_signal(), future)
    assert "r_30m" not in result
    assert "r_45m" not in result
    assert "r_60m" not in result


def test_backtest_keeps_valid_shorter_horizon_when_longer_window_is_incomplete():
    future = _future().iloc[:6].copy()
    result = simulate_horizons(_signal(), future)
    assert "r_30m" in result
    assert "r_45m" not in result
