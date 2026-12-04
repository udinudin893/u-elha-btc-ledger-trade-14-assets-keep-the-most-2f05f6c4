# BTC Ledger — "Patient Dip Rider"

A trading bot for make.fun's **BTC Ledger: Trade 14 Assets, Keep the Most BTC**
bounty (`u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4`).

The bot reads 15-minute candle lines for ETH, SOL and RAY (quoted in BTC) from
stdin, one JSON object per line, and answers each with one JSON decision
(`hold`, or `buy`/`sell` with a whole-number `pct` of total holdings) before
the next line arrives. It starts with 1 BTC of paper money, pays a 0.3% fee
per trade, and is scored on final BTC × (1 − worst drawdown).

## How it decides

Score = final BTC × (1 − worst drawdown), so a drawdown costs exactly as much
as lost gains. The bot therefore trades rarely, only in a confirmed uptrend,
and gets out fast when the trend breaks or the portfolio draws down.

1. **Trend filter (the gate).** Per asset it tracks EMAs of the close
   (8 / 24 / 48 candles = 2h / 6h / 12h). A buy needs all three stacked
   (fast > mid > slow) **and** the price at least 2% above its close 96
   candles ago (24h trend). Chop cannot stack the EMAs for long, and a 24h
   gain is rare in a falling market — so the bot sits in BTC through flat
   markets and counter-trend rallies.
2. **Entry.** Once the gate passes, buy 33% of total holdings when the price
   breaks to a new 24-candle high, or when it pulled ≥1% off that high and
   has bounced back above the fast EMA. At most 3 positions at once; never
   during a cooldown, never within 48 steps of selling the same asset, and
   never after step 256.
3. **Exits.** Sell the whole position on a −5% stop vs entry (−6% on RAY, the
   noisiest asset), a −4% trailing stop from the best close since entry
   (−5% on RAY), or a portfolio drawdown guard: if estimated total holdings
   fall 3% below their trailing peak, sell everything and stop buying for
   12 steps (the peak resets when the guard fires, so it cannot lock the bot
   out forever). There is no take-profit — the trailing stop is what gets
   the bot out near the top of a rally.
4. **Hold to the end.** The engine force-sells every position at the latest
   close, so exiting early only adds fee and slippage.

The bot replays the engine's own integer math (fills at the next candle's
open, 0.3% fee, pct of total holdings) so its internal equity estimate
matches the grader's. It is fully deterministic: no randomness, no clock, no
network. Python 3 standard library only.

## Validation (local backtest, exact integer engine)

Practice window, 1–4 Dec 2026 (288 steps):

| window | score | final BTC | worst DD | trades |
| --- | --- | --- | --- | --- |
| full practice | 1.0477 | 1.0687 | 1.96% | 3 |
| first half (fit) | 0.9919 | 0.9990 | 0.71% | 1 |
| second half (held out) | 1.0247 | 1.0451 | 1.95% | 3 |
| time-reversed (downtrend stress) | 0.9948 | 1.0003 | 0.54% | 1 |

The final window (11–14 Dec) is different data, so practice numbers are a
screen, not a promise: the design goal is to keep most of an uptrend while
staying near 1.0 BTC in a downtrend, and the stress test is the evidence for
the second half of that goal. Two independent second-opinion models reviewed
the strategy and both agreed on the strict (+2%) trend filter over a looser
(+1%) one, which scores 1.0551 on practice but only 0.9831 reversed.

## Run it

```sh
python3 main.py < candles.jsonl
```

One JSON line in per candle, one JSON decision out per line, then it exits on
EOF. See `STRATEGY.md` for the full decision rules.
