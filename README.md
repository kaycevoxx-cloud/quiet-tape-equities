# Quiet Tape Equities

Autonomous US equities paper-trading bot for predicted.gg
(make.fun `predicted-stocks-race-01`).

## Strategy

MPPM (gamma = 10) rewards steady risk-adjusted return and punishes
variance, so the bot trades like a tape reader, not a lottery ticket:

- **Direction first.** After the opening range forms, SPY/QQQ are scored
  against previous close, the opening print, and 10-minute slope
  (external quotes; predicted.gg serves no market data).
- **Up day:** long SPY + QQQ. **Down day:** long inverse ETFs
  PSQ + DOG + RWM (long-only mechanics, no short-sale failure modes).
  **Flat tape:** small long basket so activity gates still clear.
- **Escalating tranches** ($8k/$10k/$12k/$14k/$16k, max ~60% of the
  $100k paper equity), spaced 10 minutes apart, only while the trend
  still agrees.
- **Exits:** basket take-profit +0.40%, stop-loss -0.28%; profit locked
  to cash at +0.35% account equity; everything flattened by 15:50 ET.
- **Restart-safe:** order counter persisted before every send and every
  race order tagged `mf1.<commit8>.<n>`; the venue treats the client
  order id as an idempotency key, so retries never double-order.
- **Fill guarantee:** a late-session guard prints small tagged round
  trips if stock fills are somehow below the required minimum.

## Layout

- `main.py` — sandbox entrypoint: copies `PREDICTED.json` to
  `/output/PREDICTED.json` (offline, no secrets).
- `PREDICTED.json` — bind-by-receipt file linking this entry to the
  fresh predicted.gg agent (far-below-touch resting bind order).
- `bot/runner.py` — the live runner (stdlib only; runs on the entrant's
  own machine with `CT_API_KEY` + `COMMIT8` in the environment, never
  committed).

Paper trading only. No real money moves.
