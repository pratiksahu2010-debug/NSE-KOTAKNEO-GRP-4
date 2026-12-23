# Group 4 — 30–60 Minute Optimisation

## Scope and safety

This change keeps the live bot signal-only. It does not place, modify, or cancel orders and does not track a manually opened broker position. The 30/45/60-minute plan is guidance measured from the user's actual fill, not from alert time. Stops and targets are expressed on the underlying, not the option premium.

The existing 4A accepted-breakout/retest and 4B failed-breakout/trap state machines, level validation, event lifecycle, minimum score floor (65), minimum 2.0R-to-T2 validation, option liquidity checks, entry cutoff, and feed freshness gates remain in place. No filter was lowered.

## Added 5-minute indicator evidence

- EMA 9/21/50 stack and price position relative to EMA50.
- RSI(14): directional level (55/45) and direction of change.
- MACD histogram: sign and improvement in the signal direction.
- Bollinger Bands (20, 2): width and trailing 100-bar width percentile (40-bar minimum warm-up).
- Bollinger squeeze: width percentile at or below 20; squeeze release means width expands after the prior completed bar was in a squeeze.
- ATR(14) expansion: current ATR exceeds its value two completed bars earlier.
- Candle body percentage and close position within the candle range.

The Group 4 score remains 100 points: event quality 30, trend 15, momentum 10, participation 15, volatility regime 10, location/reward room 15, and timing/data 5. RSI/MACD and volatility evidence contribute to score rather than becoming independent hard gates. The existing 65 score/grade and 2R risk gates are not relaxed. The live scanner now fails closed when the new required indicator values are missing or non-finite.

Time-of-day RVOL uses the median volume from the same 5-minute clock slot over at least five prior sessions; a shorter sample is treated as unavailable and stock setups fail closed rather than using a weak baseline. Cash indices have no directly traded spot volume, so the engine never assigns them synthetic RVOL or participation points. Index setups can proceed without volume points, but a validated constituent-breadth or index-futures volume feed would be needed for true participation confirmation.

A completed 15-minute EMA 9/21/50 trend is calculated only from buckets containing all three completed 5-minute bars. A clearly opposed 15-minute trend blocks the setup; neutral 15-minute structure does not add a directional bonus. Missing or incomplete 15-minute buckets are never treated as bullish/bearish confirmation.

Target-room validation now requires an actual known support/resistance level in the trade direction with at least 2.2R of room; no known level is not treated as proof of open space. The retest invalidation buffer is tightened to 0.25 ATR. Breakout, continuation and failed-breakout follow-through candles must have at least 45% body and close in the directional outer 30% of the range. RVOL contributes only to participation, not again to timing.

## Manual holding plan included in alerts

- Intended holding window: 30–60 minutes.
- Review continuation after 30 minutes.
- Maximum planned holding time: 60 minutes from actual manual fill, if still open.
- Exit earlier if the underlying stop or setup structure fails.
- After T1, reassess continuation and risk; targets are not guaranteed.

No automatic position tracking or exit order is implemented. The signal alert states this explicitly.

## Walk-forward underlying backtest

Run from the repository root:

```bash
python scripts/backtest_group4.py path/to/5m_ohlcv.csv --symbol NSE:RELIANCE-EQ --output group4_trades.csv --cost-bps 10
```

Input CSV must contain `time` or `timestamp`, `open`, `high`, `low`, `close`, and `volume`. Timestamps without an offset are interpreted as Asia/Kolkata. At least 165 completed 5-minute bars are required.

The harness:
- Calculates indicators only from trailing/current completed bars.
- Uses previous-session and previous-completed-week levels.
- Runs the active 4A and 4B engines independently.
- Mirrors the live 65-point score/grade and 2R-to-T2 gates.
- Avoids overlapping simulated trades per engine/symbol.
- Reports 30, 45, and 60-minute outcomes in underlying R multiples.
- Uses conservative stop-first handling when stop and T2 are both touched in one 5-minute candle.
- Supports a round-trip underlying cost/slippage assumption in basis points.

### Important limitations

This is an underlying OHLCV research harness, not an option-premium backtest. It does not model option Greeks, IV changes, expiry decay, option bid/ask spread, liquidity, partial fills, taxes, or broker execution. A backtest result is not evidence of live profitability. Use at least six months of clean data, split chronologically into development and untouched out-of-sample periods, and compare the old baseline against this branch on identical symbols, dates, costs, and execution assumptions. Do not merge threshold changes based only on in-sample win rate; require positive out-of-sample expectancy, acceptable drawdown, and a credible 30–60-minute exit distribution.

## Verification status

Unit tests are added for indicator calculations, causal Bollinger percentile, momentum scoring, squeeze/volatility flags, manual alert guidance, and conservative backtest exits. The GitHub Actions suite must pass before merge. Historical performance remains pending until real 5-minute OHLCV data is supplied and evaluated; no win-rate or profitability claim is made here.
