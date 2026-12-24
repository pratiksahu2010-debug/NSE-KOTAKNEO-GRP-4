import warnings

import numpy as np
import pandas as pd

from bot.indicators import add_indicators, rsi, adx_di


def test_flat_market_rsi_is_neutral_not_oversold():
    values = pd.Series([100.0] * 40)
    assert rsi(values).iloc[-1] == 50.0


def test_zero_directional_movement_has_zero_adx_after_warmup():
    index = pd.date_range("2026-11-02 09:15", periods=80, freq="5min", tz="Asia/Kolkata")
    frame = pd.DataFrame({
        "open": [100.0] * 80, "high": [101.0] * 80,
        "low": [99.0] * 80, "close": [100.0] * 80,
        "volume": [1000.0] * 80,
    }, index=index)
    adx, plus_di, minus_di = adx_di(frame)
    assert adx.iloc[-1] == 0.0
    assert plus_di.iloc[-1] == 0.0
    assert minus_di.iloc[-1] == 0.0


def test_indicator_output_has_expected_finite_fields_for_trending_series():
    index = pd.date_range("2026-11-02 09:15", periods=100, freq="5min", tz="Asia/Kolkata")
    close = np.linspace(100.0, 120.0, len(index))
    frame = pd.DataFrame({
        "open": close - 0.1, "high": close + 0.4,
        "low": close - 0.4, "close": close,
        "volume": np.full(len(index), 1000.0),
    }, index=index)
    result = add_indicators(frame)
    for name in ("ema9", "ema21", "ema50", "rsi14", "atr14", "adx14",
                 "plus_di", "minus_di", "vwap", "rvol20", "session_mean",
                 "bb_width", "bb_width_percentile_100", "candle_body_pct",
                 "close_position"):
        assert np.isfinite(float(result[name].iloc[-1])), name


def test_vwap_resets_at_new_session_and_rvol_uses_prior_bars():
    index = pd.DatetimeIndex([
        pd.Timestamp("2026-11-02 09:15", tz="Asia/Kolkata"),
        pd.Timestamp("2026-11-02 09:20", tz="Asia/Kolkata"),
        pd.Timestamp("2026-11-03 09:15", tz="Asia/Kolkata"),
    ])
    frame = pd.DataFrame({
        "open": [100.0, 100.0, 200.0], "high": [100.0, 100.0, 200.0],
        "low": [100.0, 100.0, 200.0], "close": [100.0, 100.0, 200.0],
        "volume": [10.0, 10.0, 20.0],
    }, index=index)
    result = add_indicators(frame)
    assert result["vwap"].iloc[2] == 200.0

    long_index = pd.date_range("2026-11-02 09:15", periods=30, freq="5min", tz="Asia/Kolkata")
    volumes = np.full(30, 100.0)
    volumes[-1] = 200.0
    long_frame = pd.DataFrame({
        "open": np.full(30, 100.0), "high": np.full(30, 101.0),
        "low": np.full(30, 99.0), "close": np.full(30, 100.0),
        "volume": volumes,
    }, index=long_index)
    assert add_indicators(long_frame)["rvol20"].iloc[-1] == 2.0


def test_fully_flat_market_produces_zero_adx_di_after_warmup():
    index = pd.date_range("2026-11-02 09:15", periods=80, freq="5min", tz="Asia/Kolkata")
    frame = pd.DataFrame({
        "open": [100.0] * 80, "high": [100.0] * 80,
        "low": [100.0] * 80, "close": [100.0] * 80,
        "volume": [0.0] * 80,
    }, index=index)
    adx, plus_di, minus_di = adx_di(frame)
    assert adx.iloc[-1] == 0.0
    assert plus_di.iloc[-1] == 0.0
    assert minus_di.iloc[-1] == 0.0


def test_short_horizon_indicators_are_causal_and_expansion_flags_are_boolean():
    index = pd.date_range("2026-11-02 09:15", periods=180, freq="5min", tz="Asia/Kolkata")
    close = np.linspace(100.0, 112.0, len(index))
    frame = pd.DataFrame({
        "open": close - 0.2, "high": close + 0.5,
        "low": close - 0.5, "close": close,
        "volume": np.full(len(index), 1200.0),
    }, index=index)
    result = add_indicators(frame)
    assert np.isfinite(float(result["bb_width_percentile_100"].iloc[-1]))
    assert isinstance(result["atr14_expanding"].iloc[-1], (bool, np.bool_))
    assert isinstance(result["bb_width_expanding"].iloc[-1], (bool, np.bool_))
    assert isinstance(result["bb_squeeze_release"].iloc[-1], (bool, np.bool_))
    assert 0.0 <= float(result["candle_body_pct"].iloc[-1]) <= 1.0
    assert 0.0 <= float(result["close_position"].iloc[-1]) <= 1.0


def test_bollinger_width_percentile_uses_trailing_window_only():
    index = pd.date_range("2026-11-02 09:15", periods=150, freq="5min", tz="Asia/Kolkata")
    close = np.linspace(100.0, 110.0, len(index))
    frame = pd.DataFrame({
        "open": close - 0.1, "high": close + 0.3,
        "low": close - 0.3, "close": close,
        "volume": np.full(len(index), 1000.0),
    }, index=index)
    first = add_indicators(frame)
    changed_future = frame.copy()
    changed_future.iloc[-1, changed_future.columns.get_loc("close")] *= 1.05
    second = add_indicators(changed_future)
    # Changing the final candle cannot alter the already-computed prior percentile.
    assert first["bb_width_percentile_100"].iloc[-2] == second["bb_width_percentile_100"].iloc[-2]



def test_squeeze_release_uses_previous_bar_without_deprecated_fillna_warning():
    index = pd.date_range("2026-11-02 09:15", periods=180, freq="5min", tz="Asia/Kolkata")
    close = np.linspace(100.0, 112.0, len(index))
    frame = pd.DataFrame({
        "open": close - 0.2, "high": close + 0.5,
        "low": close - 0.5, "close": close,
        "volume": np.full(len(index), 1200.0),
    }, index=index)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", FutureWarning)
        result = add_indicators(frame)

    assert not [warning for warning in caught if issubclass(warning.category, FutureWarning)]
    expected = result["bb_width_expanding"] & result["bb_squeeze"].shift(1).eq(True)
    expected.name = "bb_squeeze_release"
    pd.testing.assert_series_equal(result["bb_squeeze_release"], expected)
    assert result["bb_squeeze_release"].dtype == bool
