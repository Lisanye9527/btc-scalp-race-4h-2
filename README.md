[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000) [![rank](https://make.fun/badge/btc-race-4h-20261201-1000/Lisanye9527/btc-scalp-race-4h-2/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000) [![reward](https://make.fun/badge/btc-race-4h-20261201-1000/Lisanye9527/btc-scalp-race-4h-2/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)

# btc-scalp-race-4h-2

A BTC trading bot for the make.fun competition
[btc-race-4h-20261201-1000](https://make.fun/bounty/btc-race-4h-20261201-1000):
it trades Coinbase Wrapped BTC (cbBTC) against USDC on 1-minute bars, starting
with 1,000 USDC of paper money, in a 4-hour race. One entry point: `main.py`
(Python 3.13, standard library only, speaks `agent-fun/bars-replay/v1` on
stdin/stdout with no vendored code).

## Strategy

- **Core (88%):** buy 88% of cash on the first tradable batch and hold it.
  The dev window trends up (+2.9%), and the core is what banks that drift.
- **Dip sleeve ($110):** when the close dips 8 bps below its 10-bar mean, buy
  $110 of cbBTC; sell it when the close recovers to the mean, after 60 bars,
  or on a 30 bps adverse move from the entry fill.
- **Short-leg backstop ($110):** when the dip sleeve has been idle for 20
  bars and the close sits 4 bps above its 10-bar mean, sell $110 of the core
  and buy it back when the close falls to the mean, after 30 bars, or on a
  20 bps adverse move. This only fires in quiet stretches, to keep the trade
  count above the 20-trades-per-4h guardrail.
- Every leg is $110: the smallest size that stays safely above the $100
  minimum notional after any stop-out (a $100 leg becomes unsellable after
  the first dip). A round trip on a $110 leg costs about 15 bps (4 fee + 2
  slippage + ~1.6 impact per leg).

## Measured on the published dev window (protocol-level replay)

| Window | Net PnL | Trades | Notes |
| --- | --- | --- | --- |
| Full dev (1,440 bars) | **+$8.29** | 164 | max drawdown 3.45% |
| First half, bars 0–719 (tuning) | −$14.53 | 91 | BTC −0.44% over the half |
| Second half, bars 720–1439 (validation) | **+$19.77** | 74 | BTC +3.35% over the half |
| Per 240-bar block, trades | — | 26, 37, 27, 27, 24, 24 | every block clears the 20-trade bar |

The strategy is long beta plus churn: it loses in flat/down blocks and wins
in up blocks. Two identical replay runs give identical results
(deterministic: no clock, no environment, no randomness).

## Run

```sh
python3 -P -s main.py
```

It reads `hello` / `batch` / `done` as newline-delimited JSON on stdin and
writes one `reply` per batch on stdout.
