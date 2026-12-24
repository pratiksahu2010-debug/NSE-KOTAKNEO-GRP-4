"""Walk-forward OHLCV backtest for active Group 4A/4B engines.

This evaluates underlying-price signals only. It does not model option premiums,
fills, brokerage, taxes, bid/ask spread or broker execution. Supply realistic
underlying slippage/costs with --cost-bps; never interpret this as option P&L.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

from bot.group4_engines import BreakoutRetestContinuation, FailedBreakoutTrap
from bot.indicators import add_indicators


HORIZONS = (6, 9, 12)  # 30, 45 and 60 minutes on completed 5-minute bars.


def _is_contiguous_same_session(window, expected_bars):
    """Require real, consecutive 5-minute bars from one trading date."""
    if len(window) != expected_bars or not isinstance(window.index, pd.DatetimeIndex):
        return False
    if window.index.has_duplicates or window.index.normalize().nunique() != 1:
        return False
    return bool((window.index.to_series().diff().dropna() == pd.Timedelta(minutes=5)).all())

def simulate_horizons(signal, future_bars, cost_bps=0.0):
    """Simulate stop-first exits and fixed-horizon closes in underlying R units.

    T2 is the single full-exit target for this comparison. T1/T3 are reported as
    path evidence only. If stop and T2 are both touched in one candle, stop wins.
    """
    signal_entry = float(signal["entry"])
    stop = float(signal["stop"])
    target = float(signal["t2"])
    direction = 1.0 if signal["direction"] == "LONG" else -1.0
    if future_bars.empty or not pd.notna(future_bars.iloc[0].open):
        return {"entry_skipped": True, "skip_reason": "no_next_bar_open"}
    # A live alert is emitted after the signal candle closes. Filling at that
    # already-known close is optimistic; use the next completed bar's open as
    # a conservative, reproducible execution proxy instead.
    entry = float(future_bars.iloc[0].open)
    risk = abs(entry - stop)
    if not all(pd.notna(v) for v in (signal_entry, entry, stop, target)):
        raise ValueError("signal and next-bar entry must contain finite prices")
    if risk <= 0 or direction * (entry - stop) <= 0:
        return {"entry_skipped": True, "skip_reason": "next_open_at_or_through_stop"}
    if direction * (target - entry) <= 0:
        return {"entry_skipped": True, "skip_reason": "next_open_at_or_beyond_t2"}
    if abs(target - entry) / risk < 2.0:
        return {"entry_skipped": True, "skip_reason": "next_open_reward_risk_below_2"}
    if float(cost_bps) < 0:
        raise ValueError("cost_bps must be non-negative")
    cost_r = entry * float(cost_bps) / 10000.0 / risk

    result = {"entry_price": entry, "signal_close": signal_entry, "entry_skipped": False}
    for bars in HORIZONS:
        window = future_bars.iloc[:bars]
        # Never count missing candles or a session/date boundary as elapsed
        # intraday holding time. An incomplete horizon is unavailable.
        if not _is_contiguous_same_session(window, bars):
            continue
        exit_reason = "time_exit"
        exit_price = float(window.iloc[-1].close)
        held = bars
        target1_hit = False
        target3_hit = False
        t1 = float(signal.get("t1", target))
        t3 = float(signal.get("t3", target))
        for offset, bar in enumerate(window.itertuples(), start=1):
            if direction > 0:
                stop_hit = float(bar.low) <= stop
                t2_hit = float(bar.high) >= target
                target1_hit = target1_hit or float(bar.high) >= t1
                target3_hit = target3_hit or float(bar.high) >= t3
            else:
                stop_hit = float(bar.high) >= stop
                t2_hit = float(bar.low) <= target
                target1_hit = target1_hit or float(bar.low) <= t1
                target3_hit = target3_hit or float(bar.low) <= t3
            if stop_hit:  # conservative tie-break if both barriers occur in one bar
                exit_reason, exit_price, held = "stop", stop, offset
                break
            if t2_hit:
                exit_reason, exit_price, held = "target2", target, offset
                break
        gross_r = direction * (exit_price - entry) / risk
        net_r = gross_r - cost_r
        minutes = bars * 5
        result[f"r_{minutes}m"] = round(net_r, 4)
        result[f"exit_{minutes}m"] = exit_reason
        result[f"bars_{minutes}m"] = held
        result[f"t1_touched_{minutes}m"] = target1_hit
        result[f"t3_touched_{minutes}m"] = target3_hit
    return result


def _levels_for_bar(raw, stamp):
    date = stamp.date()
    previous_sessions = raw[raw.index.date < date]
    levels = {}
    if not previous_sessions.empty:
        prior_date = previous_sessions.index[-1].date()
        prior_day = previous_sessions[previous_sessions.index.date == prior_date]
        levels["PDH"] = float(prior_day.high.max())
        levels["PDL"] = float(prior_day.low.min())
    week_start = stamp.normalize() - pd.Timedelta(days=stamp.weekday())
    previous_week = raw[(raw.index >= week_start - pd.Timedelta(days=7)) &
                        (raw.index < week_start)]
    if not previous_week.empty:
        levels["PWH"] = float(previous_week.high.max())
        levels["PWL"] = float(previous_week.low.min())
    return levels


def run_backtest(csv_path, symbol, output_path=None, cost_bps=0.0):
    raw = pd.read_csv(csv_path)
    required = {"open", "high", "low", "close", "volume"}
    missing = required - set(raw.columns)
    if missing:
        raise ValueError(f"CSV missing required OHLCV columns: {sorted(missing)}")
    time_col = "time" if "time" in raw.columns else "timestamp" if "timestamp" in raw.columns else None
    if not time_col:
        raise ValueError("CSV must contain a 'time' or 'timestamp' column")
    raw[time_col] = pd.to_datetime(raw[time_col], errors="raise")
    if raw[time_col].dt.tz is None:
        raw[time_col] = raw[time_col].dt.tz_localize("Asia/Kolkata")
    else:
        raw[time_col] = raw[time_col].dt.tz_convert("Asia/Kolkata")
    raw = raw.set_index(time_col).sort_index()
    raw = raw[~raw.index.duplicated(keep="last")]
    raw = raw[["open", "high", "low", "close", "volume"]].astype(float)
    if len(raw) < 165:
        raise ValueError("Need at least 165 completed 5-minute bars for warm-up")
    if (raw[["open", "high", "low", "close"]] <= 0).any().any() or (raw.volume < 0).any():
        raise ValueError("OHLC prices must be positive and volume non-negative")
    frame = add_indicators(raw)
    engines = {
        "4A": BreakoutRetestContinuation(),
        "4B": FailedBreakoutTrap(),
    }
    next_evaluation = {name: 165 for name in engines}
    records = []
    for index in range(164, len(frame) - 12):
        current = frame.iloc[:index + 1]
        stamp = current.index[-1]
        levels = _levels_for_bar(raw.iloc[:index], stamp)
        for name, engine in engines.items():
            if index < next_evaluation[name]:
                continue
            signal = engine.evaluate(symbol, current, levels)
            if signal is None:
                continue
            # Mirror the live scanner's Group 4 score/grade and minimum 2R gate.
            risk = abs(float(signal["entry"]) - float(signal["stop"]))
            reward = abs(float(signal["t2"]) - float(signal["entry"]))
            if (signal["score"] < 65 or
                    signal["grade"] not in {"CONFIRMED", "HIGH_PRIORITY"} or
                    risk <= 0 or reward / risk < 2.0):
                continue
            future = raw.iloc[index + 1:index + 13]
            # The first executable bar must immediately follow the signal bar.
            if future.empty or future.index[0] != stamp + pd.Timedelta(minutes=5):
                continue
            outcome = simulate_horizons(signal, future, cost_bps=cost_bps)
            if outcome.get("entry_skipped"):
                continue
            record = {
                "symbol": symbol, "engine": name, "direction": signal["direction"],
                "signal_time": stamp.isoformat(), "score": signal["score"],
                "signal_close": signal["entry"], "entry": outcome["entry_price"],
                "stop": signal["stop"], "t1": signal["t1"],
                "t2": signal["t2"], "t3": signal["t3"],
            }
            record.update(outcome)
            records.append(record)
            # Avoid overlapping simulated trades from the same engine/symbol.
            next_evaluation[name] = index + 13

    trades = pd.DataFrame(records)
    if output_path:
        trades.to_csv(output_path, index=False)
    summaries = []
    for name in ("4A", "4B"):
        subset = trades[trades.engine == name] if not trades.empty else trades
        for horizon in (30, 45, 60):
            key = f"r_{horizon}m"
            values = subset[key].dropna() if key in subset else pd.Series(dtype=float)
            if values.empty:
                summaries.append({"engine": name, "horizon_minutes": horizon,
                                  "trades": 0, "win_rate_pct": None,
                                  "expectancy_r": None, "average_win_r": None,
                                  "average_loss_r": None})
                continue
            wins, losses = values[values > 0], values[values < 0]
            summaries.append({
                "engine": name, "horizon_minutes": horizon, "trades": int(len(values)),
                "win_rate_pct": round(float((values > 0).mean() * 100), 2),
                "expectancy_r": round(float(values.mean()), 4),
                "average_win_r": round(float(wins.mean()), 4) if len(wins) else None,
                "average_loss_r": round(float(losses.mean()), 4) if len(losses) else None,
            })
    return trades, pd.DataFrame(summaries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", help="5-minute OHLCV CSV with time/timestamp column")
    parser.add_argument("--symbol", required=True, help="Exact engine symbol; append -INDEX for index feeds")
    parser.add_argument("--output", default="group4_backtest_trades.csv")
    parser.add_argument("--cost-bps", type=float, default=0.0,
                        help="Round-trip underlying cost/slippage in basis points")
    args = parser.parse_args()
    trades, summary = run_backtest(args.csv, args.symbol, args.output, args.cost_bps)
    print(summary.to_string(index=False))
    print(f"Saved {len(trades)} signal outcomes to {Path(args.output)}")
    print("Underlying OHLCV simulation only; not option-premium or broker-fill performance.")


if __name__ == "__main__":
    main()
