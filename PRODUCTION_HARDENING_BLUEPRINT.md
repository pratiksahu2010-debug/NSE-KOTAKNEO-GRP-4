# Production Hardening Blueprint — NSE F&O Kotak Neo Signal Bot

## Guardrails (must remain true)
- Signal-only. No order placement, modification, cancellation, or broker trading endpoints.
- Preserve the current 100-symbol universe (60 fixed + 40 dynamic).
- Preserve Engine A / Engine B logic, score thresholds, ADX weighting, 0.50 ATR extension limit, minimum 2.0 risk/reward, option liquidity/spread rules, entry cutoff, and existing PostgreSQL data.
- Keep `/ping` as HTTP 204 with an empty response body.
- Never fabricate ticks, timestamps, candles, option quotes, or test trade signals.
- Never lower filters to force an alert.

## P0 — Market-data and option-selection correctness
1. Keep the strict SFeed split between scrip and index subscriptions.
2. Verify all expected subscription acknowledgements and reject unexpected symbols.
3. Keep exchange timestamps only; reject invalid, non-finite, stale, and out-of-universe ticks.
4. Fail closed on dropped queue messages and discard partial candles after reconnect.
5. Normalize only documented option-chain response envelopes; classify broker no-data, API errors, invalid metadata, and malformed call/put arrays distinctly.
6. Preserve existing contract validation (official lot size, valid bid/ask/LTP, spread, volume and OI).

## P1 — Signal decision trace
1. Count received/validated market ticks, candle starts, discarded partial/gap bars, completed bars, evaluations, candidates, score/grade rejects, risk rejects, stale spot rejects, option API failures, liquidity rejects, persisted signals and duplicate keys separately.
2. Flush diagnostic intervals even when the queue is idle; include feed tick count, symbol coverage, queue depth, dropped messages and latest-spot coverage.
3. Retain bounded recent rejection evidence with symbol, engine, direction, candle, score and exact reason.
4. Add a deterministic candidate correlation key from engine/symbol/direction/candle so logs can be joined across stages.
5. Never change strategy or risk thresholds without a separate evidence-backed review.

## P1 — Telegram outbox
1. Verify bot/chat configuration with read-only getMe/getChat calls.
2. Persist signal and outbox row atomically and retain unique signal-key deduplication.
3. Claim with row locking, retry transient failures with bounded backoff, and expire stale trade alerts.
4. Record Telegram's returned message ID and last delivery outcome.
5. Treat delivery as at-least-once: a process crash after Telegram accepts a message but before DB commit can still create a duplicate. Do not claim exactly-once delivery.

## P1 — Runtime lifecycle and health
1. Maintain one scanner lease owner; stop evaluation immediately if lease renewal becomes unsafe.
2. Reconnect with bounded backoff; verify fresh subscription acknowledgement and live ticks before resuming.
3. Expose per-symbol coverage/freshness, completed-candle progress, scanner lease age, strategy rejection counters, outbox state and Telegram verification.
4. Keep /ping empty; do not send Telegram messages from health/keepalive routes.

## P2 — Verification
- Unit tests: documented and malformed option-chain schemas, broker no-data, rate limits, contract validation, reconnect/ack lifecycle, stale ticks, dropped queue, lease handover, outbox retry/deduplication, Telegram API response validation.
- CI: run the full suite and compile/import checks.
- Render: verify live deploy SHA, startup, lease owner, feed reconnect/ack/tick coverage, real completed candles, live option-chain selection and Telegram delivery.
- A market-closed check can validate service/database/auth configuration but cannot certify live ticks, live option selection or alert delivery.

## Current implementation status
- Existing production baseline is retained.
- Implemented in this change: stricter Kotak option-chain/expiry response validation and explicit no-data/error classification; malformed contract-row guards; stable candidate IDs; decision-stage and engine no-setup reason counters; Telegram send acknowledgement validation; additive persistence of Telegram message IDs; safer WebSocket stop when its worker loop has already closed.
- Added regression tests for option-chain response shapes, engine no-setup reasons, candidate correlation IDs, Telegram verification/send acknowledgements, outbox acknowledgement/retry, and WebSocket shutdown.
- Additional runtime observability now counts tick ingestion and candle state transitions, flushes diagnostics on schedule even during queue-idle intervals, and reports safe outbox exception detail with token/DSN redaction.
- Remaining acceptance work: full feed reconnect/lease-handover stress matrix, outbox crash-window behavior, live-market end-to-end checks and Render verification after merge. This document is not a claim that every live condition has already passed.
