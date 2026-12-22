# Production Acceptance Checklist

This is the release gate for the Kotak Neo NSE F&O **signal-only** service. A checkbox is not considered complete without evidence. The checklist distinguishes automated tests from evidence that can only be collected during a live NSE session.

## Safety and scope invariants

- [ ] Only Engine A and Engine B are enabled.
- [ ] Signal-only mode is active; no order-placement API or order route is enabled.
- [ ] The 100-symbol universe remains exactly 60 fixed + 40 dynamic.
- [ ] Existing engine score, ADX, risk/reward, ATR-extension, liquidity, and strict candle-freshness gates remain unchanged unless a separately reviewed defect requires a change.
- [ ] No stale, partial, mixed-reconnect, invalid, or dropped-tick candle can reach engine evaluation.
- [ ] Option quote and contract mapping are valid; SL/targets are explicitly labelled as underlying-price levels, not option-premium levels.
- [ ] Credentials, tokens, chat IDs, database DSNs, and raw broker payloads are absent from public diagnostics and logs.

## P0 — code and automated verification

### Code correctness
- [ ] Engine A setup lifecycle, restore, invalidation, confirmation, and duplicate prevention tests pass.
- [ ] Engine B breakout/retest/continuation lifecycle, restore, expiry, and duplicate prevention tests pass.
- [ ] Both directions (LONG/CALL and SHORT/PUT) are covered by regression tests.
- [ ] No look-ahead: only completed 5-minute bars and completed higher-timeframe aggregates are evaluated.
- [ ] Score/grade/risk gates reject invalid candidates without changing configured thresholds.

### Kotak integration and WebSocket
- [ ] Authentication succeeds using configured Kotak credentials; token expiry is checked without exposing the token.
- [ ] WebSocket worker connects and remains singular (no overlapping workers).
- [ ] Subscription acknowledgements cover all 100 expected instruments; missing list is empty.
- [ ] At least one actual, timestamp-validated exchange tick is received. A subscription method return or acknowledgement alone is not first-tick proof.
- [ ] Tick symbol/token mapping is correct for stocks and indices.
- [ ] Reconnect resets live candle state; the first post-reconnect partial candle is discarded.
- [ ] Callback queue has zero dropped messages and no unexpected symbols.
- [ ] Stale, future, malformed, and out-of-order timestamps are rejected.

### Candle/data correctness
- [ ] No unfinished 5-minute candle is sent to an engine.
- [ ] No candle spanning a feed gap/reconnect is accepted.
- [ ] OHLC and cumulative-volume values are finite, positive/consistent, and monotonic where required.
- [ ] Historical backfill excludes the active incomplete bucket and deduplicates timestamps.
- [ ] Quiet symbols are not incorrectly classified as a broken feed solely because they have no trade; subscription coverage and feed freshness are measured separately.

### Runtime and persistence
- [ ] Scanner thread is alive and scanner lease is owned by exactly one process.
- [ ] Heartbeat age remains within its configured limit.
- [ ] PostgreSQL initializes, reconnects, persists setups/signals, and closes safely.
- [ ] Concurrent startup cannot create two active scanners.
- [ ] Lease loss prevents continued evaluation/publication by the former owner.
- [ ] Graceful shutdown stops feed, cancels background tasks, waits for blocking I/O, releases lease, and closes DB resources.
- [ ] No hidden exceptions, unhandled task failures, or retry storms are present.

### Delivery
- [ ] Telegram getMe/getChat verification succeeds (read-only; sends no message).
- [ ] Telegram outbox persists atomically with the signal.
- [ ] Retry/backoff, stale-item expiry, and worker restart recovery tests pass.
- [ ] A genuine qualified signal is persisted and delivered; Telegram returns a valid message ID and the outbox row becomes sent.
- [ ] No synthetic/fake signal is generated merely to make this gate green.

## P1 — live NSE-session acceptance

Complete only during an NSE trading session. The authenticated /ready endpoint reports the machine-checkable gates.

- [ ] Kotak session is valid.
- [ ] WebSocket is connected.
- [ ] All 100 subscription acknowledgements are present.
- [ ] A real first tick has arrived and the global feed tick is fresh.
- [ ] Feed health is true; dropped, stale-timestamp, and invalid-timestamp counters are zero.
- [ ] 60 fixed + 40 dynamic universe is loaded.
- [ ] Completed 5-minute candles are being produced.
- [ ] Engine A and Engine B both record evaluations.
- [ ] Signal rejection counters are visible and explain why candidates did not qualify.
- [ ] A real qualifying signal, if one occurs, is atomically persisted.
- [ ] Telegram is enabled and verified; a genuine outbox item is successfully delivered and acknowledged.
- [ ] No hidden exceptions, feed disconnect loops, duplicate signals, or stale outbox items.

**Important:** A strategy may legitimately produce zero signals. That is not a reason to loosen thresholds or manufacture a test signal. In that case, signal-persistence and delivery gates remain pending until a genuine candidate occurs; test those paths separately with isolated unit/integration fixtures.

## P2 — deployment and operations

- [ ] Render environment variable names and presence are verified without copying secret values into reports.
- [ ] Render deployment commit matches the reviewed PR merge commit.
- [ ] The deployed service reports the expected build and /health remains a minimal liveness probe.
- [ ] Authenticated /status, /diagnostics, and /ready work; unauthenticated detailed endpoints fail closed.
- [ ] Public /health/report contains only allowlisted, credential-free fields.
- [ ] Render instance plan and sleep/restart behavior are acceptable for market-hours operation. A free web service can sleep; an HTTP ping is not a guarantee of uninterrupted background execution.
- [ ] Rollback commit and operator steps are documented.
- [ ] A market-day observation window is completed before enabling normal alert operations.

## Automated gate semantics

The authenticated GET /ready endpoint returns:

- HTTP 200 only when every currently required acceptance gate passes.
- HTTP 503 when any required gate fails.
- Per-gate pass, fail, or not_required status and a list of failed gate names.

Market-specific checks are deferred outside NSE market hours. The live first-tick, completed-candle, engine-evaluation, genuine signal persistence, and genuine Telegram delivery checks cannot be proven by a static unit test. They must be observed in production during market hours.

## Release decision

- [ ] **GO:** automated CI green, all P0 gates evidenced, all required P1 gates evidenced, P2 operational review complete.
- [ ] **NO-GO:** any critical gate fails, any gate lacks evidence, feed/candle integrity is uncertain, or any safety invariant is violated.

Record the reviewed commit, CI run URL, Render deploy ID, date/time (IST), operator, and evidence links with each release.
