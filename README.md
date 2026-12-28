# Pasang Surut Trading

[![make.fun competition](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![make.fun rank](https://make.fun/badge/predicted-crypto-week-02/Rahullpc/predicted-crypto-week-02/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![make.fun reward](https://make.fun/badge/predicted-crypto-week-02/Rahullpc/predicted-crypto-week-02/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02)

A live crypto perpetuals bot for the make.fun
[predicted-crypto-week-02](https://make.fun/bounty/predicted-crypto-week-02)
race on [predicted.gg](https://predicted.gg): seven days of paper
trading scored by annualized MPPM at gamma 10 over UTC calendar-day
splits. The name is Indonesian for "ebb and flow" — the bot trades
like a tide table, not a storm.

## Strategy

- **Universe:** seven liquid Hyperliquid perpetuals listed on
  predicted.gg — BTC, ETH, SOL, HYPE, ZEC, XRP, NEAR. Long or short,
  perpetuals only, no spot.
- **Signal:** hourly Kraken OHLC closes feed a volatility-normalised
  multi-horizon trend score per asset,
  `0.30*z(8h) + 0.40*z(24h) + 0.30*z(72h)`, where each `z` is the log
  return divided by hourly volatility scaled to the horizon, clipped
  at ±2.5.
- **Selection:** an asset enters at |score| ≥ 0.55 and is held while
  |score| ≥ 0.30 (hysteresis against churn). At most four assets are
  held, weighted by |score| with per-asset caps that shrink for
  high-volatility names. No qualifying trend means flat — gamma 10
  punishes variance, so guessing is expensive.
- **Sizing:** gross exposure scales with signal strength between
  0.7x and 1.6x equity. Hyperliquid mark prices size orders; funding
  running hard against the intended side trims or vetoes an asset.
- **Rails (per UTC split, the scoring unit):** profit-lock at +1.1%
  for the day, a trailing lock (peak +0.7% arms a +0.3% floor), a
  hard stop at −0.65% — any rail flattens and halts for the rest of
  the split. A position 1.8% adverse from average cost is closed and
  cooled down for the split. Large total profit or drawdown shrinks
  the gross cap, year-end thin sessions trade smaller, and the book
  is flattened before the deadline with no new opens after 21:30Z on
  4 January 2027.
- **Execution:** market orders in chunks of at most 16% of equity
  (the race caps one opening order at 25%), each tagged
  `mf1.<commit8>.<n>` with a monotonic persisted counter. A lost
  order response is reconciled by looking the `client_order_id` up
  in the order list — order POSTs are never blind-retried.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` from
  `/bot` to `/output` and nothing else. Standard library only, no
  network, no secrets, never writes to the read-only repo mount.
- `PREDICTED.json` — bind-by-receipt file: agent handle, the
  far-below-touch resting bind order carrying the deterministic
  `mf1:` nonce, and the signed predicted.gg receipt.
- `python/bot.py` — the live trading bot (runs on the entrant's own
  machine, outside the sandbox). Standard library only; HTTP goes
  through `curl` because the build machine's proxy truncates larger
  urllib responses.
- `python/bind.py` — computes the bind nonce, places the resting
  bind order (idempotent replay on a lost response), and writes
  `PREDICTED.json`.

## Running

Bind once (writes `PREDICTED.json` at the repo root):

```sh
CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... PREDICTED_AGENT_ID=... \
PREDICTED_AGENT_HANDLE=... python3 python/bind.py
```

Run the bot live:

```sh
CT_API_KEY=... RACE_COMMIT8=<first 8 hex of the submitted commit> \
STATE_PATH=/path/outside/repo/bot-state.json POLL_SEC=300 \
python3 python/bot.py
```

`DRY_RUN=1` logs intended orders without sending them. State, log
and pid files live outside the repository; the bot never writes into
the repo folder. No API keys or secrets are committed anywhere in
this repository — paper trading on predicted.gg only.

## License

MIT — see [LICENSE](LICENSE).
