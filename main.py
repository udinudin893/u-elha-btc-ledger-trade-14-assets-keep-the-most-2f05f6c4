"""BTC Ledger bot — "Patient Dip Rider".

Strategy (from the competition brief + rules only):
  * The score is final BTC x (1 - worst drawdown), so drawdown is as costly
    as lost gains. The bot therefore trades rarely, only in a confirmed
    uptrend, and exits fast when the trend breaks or the portfolio draws down.
  * Per asset (ETH, SOL, RAY quoted in BTC) it tracks fast/mid/slow EMAs of
    the close (8 / 24 / 48 candles = 2h / 6h / 12h).
  * BUY (33% of total holdings) only when the trend is fully aligned
    (fast EMA > mid EMA > slow EMA) AND the price is at least 2% above its
    close 96 candles ago (24h trend) AND either it breaks to a new
    24-candle high or it pulled >=1% off that high and has bounced back
    above the fast EMA. Chop cannot stack the EMAs this way for long, and a
    24h gain is rare in a falling market, so the bot sits in BTC through
    flat markets and counter-trend rallies and only deploys when a real
    trend is underway. At most 3 positions at once; never during a cooldown,
    never within 48 steps of selling the same asset, and never after step 256.
  * SELL the whole position when any of these fires: -5% stop vs entry
    (-6% on RAY, the noisiest asset), -4% trailing from the best close
    since entry (-5% on RAY), or a portfolio drawdown guard: if estimated
    total holdings fall 3% below their trailing peak, sell everything and
    stop buying for 12 steps (the peak resets when the guard fires, so it
    cannot lock the bot out forever). There is no take-profit: the trailing
    stop is what gets the bot out near the top of a rally.
  * HOLD to the end: the engine force-sells every position at the latest
    close, so exiting early only adds fee and slippage.
  * The bot replays the engine's own integer math (fills at the next
    candle's open, 0.3% fee, pct of total holdings) so its internal equity
    estimate matches the grader's. No randomness, no network, stdlib only.
"""

import json
import sys

ASSETS = ("ETH", "SOL", "RAY")
SCALE = 10 ** 12
START_BTC = 10 ** 12

# --- strategy parameters (round numbers, chosen for robustness) ---
FAST_N = 8        # fast EMA, candles
MID_N = 24        # mid EMA, candles
SLOW_N = 48       # slow EMA, candles
WARMUP = 48       # steps before any buy (need slow EMA to settle)
BUY_PCT = 33      # % of total holdings per buy
MAX_POS = 3       # max concurrent positions
STOP_LOSS = {"ETH": 0.95, "SOL": 0.95, "RAY": 0.94}  # sell if close < entry * stop
TAKE_PROFIT = {"ETH": 1.99, "SOL": 1.99, "RAY": 1.99}  # sell if close > entry * tp
TRAIL = {"ETH": 0.96, "SOL": 0.96, "RAY": 0.95}  # sell if close < peak * trail
DD_GUARD = 0.97   # sell all if equity < peak * DD_GUARD; peak resets on fire
COOLDOWN = 12     # steps with no buys after the guard fires
BREAKOUT_N = 24   # lookback for breakout highs
EXIT_STEP = 288   # steps are 0..287, so this never fires: hold to the end
ENTRY_CUTOFF = 256  # no new buys after this step (too close to the end)
REBUY_DELAY = 48  # steps after selling an asset before buying it again
TREND_N = 96      # long-trend lookback, candles (24h)
TREND_MIN = 1.02  # entry needs close > close TREND_N ago * TREND_MIN


def ema_alpha(n):
    return 2.0 / (n + 1)


class AssetState:
    def __init__(self):
        self.closes = []          # close prices (pBTC ints), oldest first
        self.ema_fast = None
        self.ema_mid = None
        self.ema_slow = None
        self.qty = 0              # position, 1e-12 units
        self.entry = None         # fill price of the position (pBTC)
        self.peak = None          # best close since entry (pBTC)
        self.pending = None       # (kind, pct, e_dec, step) or None
        self.last_close = None
        self.last_open = None
        self.last_sell_step = -10 ** 9  # step of the last sell decision

    def update(self, close):
        self.closes.append(close)
        self.last_close = close
        if self.ema_fast is None:
            self.ema_fast = float(close)
            self.ema_mid = float(close)
            self.ema_slow = float(close)
        else:
            a = ema_alpha(FAST_N)
            self.ema_fast = a * close + (1 - a) * self.ema_fast
            a = ema_alpha(MID_N)
            self.ema_mid = a * close + (1 - a) * self.ema_mid
            a = ema_alpha(SLOW_N)
            self.ema_slow = a * close + (1 - a) * self.ema_slow
        if self.qty and (self.peak is None or close > self.peak):
            self.peak = close


class Bot:
    def __init__(self):
        self.btc = START_BTC
        self.assets = {a: AssetState() for a in ASSETS}
        self.step = -1            # index of the step being answered
        self.cur_t = None
        self.peak_equity = START_BTC
        self.cooldown = 0

    def equity(self):
        e = self.btc
        for a in ASSETS:
            st = self.assets[a]
            if st.qty and st.last_close:
                e += st.qty * st.last_close // SCALE
        return e

    def positions(self):
        return sum(1 for a in ASSETS if self.assets[a].qty > 0)

    def apply_pending(self, asset, line):
        """Apply (or discard) this asset's pending order using this line's open."""
        st = self.assets[asset]
        if st.pending is None:
            return
        kind, pct, e_dec, pstep = st.pending
        st.pending = None
        if self.step > pstep + 1:
            return  # asset had no candle at the next step: order never filled
        op = int(line["open"])
        if kind == "buy":
            spend = e_dec * pct // 100
            if spend > self.btc:
                return
            qty = (spend * 9970 // 10000) * SCALE // op
            if qty <= 0:
                return
            self.btc -= spend
            st.qty += qty
            st.entry = op
            st.peak = op
        else:  # sell
            if st.qty <= 0:
                return
            amt = (e_dec * pct // 100) * SCALE // st.last_close
            qty = min(amt, st.qty)
            if qty <= 0:
                return
            proceeds = (qty * op // SCALE) * 9970 // 10000
            self.btc += proceeds
            st.qty -= qty
            if st.qty == 0:
                st.entry = None
                st.peak = None

    def decide(self, line):
        asset = line["asset"]
        st = self.assets[asset]
        t = int(line["t"])
        if self.cur_t is None or t != self.cur_t:
            self.cur_t = t
            self.step += 1
            if self.cooldown > 0:
                self.cooldown -= 1
        close = int(line["close"])
        # A pending order for this asset fills at this line's open.
        self.apply_pending(asset, line)
        st.update(close)

        # --- portfolio drawdown guard: fires on a FRESH 2% drop from the
        # trailing peak, then resets the peak so it cannot lock the bot out
        # forever (equity in BTC can never climb back above an old peak). ---
        e = self.equity()
        if e > self.peak_equity:
            self.peak_equity = e
        guard = False
        if e < self.peak_equity * DD_GUARD and self.positions() > 0:
            guard = True
            self.cooldown = COOLDOWN
            self.peak_equity = e  # reset: guard again only on a new drop

        if st.qty > 0:
            # --- exits: price-based stops only. No EMA exit: an entry taken
            # on a pullback sits below the slow EMA by construction, so an
            # EMA exit would sell it on the next candle. ---
            sell = False
            if guard:
                sell = True
            elif close < st.entry * STOP_LOSS[asset]:
                sell = True
            elif close > st.entry * TAKE_PROFIT[asset]:
                sell = True
            elif st.peak is not None and close < st.peak * TRAIL[asset]:
                sell = True
            elif self.step >= EXIT_STEP:
                sell = True
            if sell:
                st.pending = ("sell", 100, e, self.step)
                st.last_sell_step = self.step
                return {"action": "sell", "pct": 100}
            return {"action": "hold"}

        # --- entries ---
        if st.pending is not None:
            return {"action": "hold"}
        if self.step < WARMUP or self.cooldown > 0:
            return {"action": "hold"}
        if self.step - st.last_sell_step < REBUY_DELAY:
            return {"action": "hold"}
        if self.positions() >= MAX_POS:
            return {"action": "hold"}
        if st.ema_mid is None or st.ema_slow is None:
            return {"action": "hold"}
        regime_up = st.ema_mid > st.ema_slow
        if not regime_up:
            return {"action": "hold"}
        # Full trend alignment: fast > mid > slow. A real trend is underway;
        # chop cannot stack the EMAs this way for long.
        aligned = st.ema_fast > st.ema_mid > st.ema_slow
        if not aligned:
            return {"action": "hold"}
        # Long trend: the price must be up over the last 24h. This is what
        # keeps the bot out of flat markets and counter-trend rallies in a
        # falling market: a 24h gain is rare there, common in a real uptrend.
        if len(st.closes) <= TREND_N:
            return {"action": "hold"}
        if close <= st.closes[-TREND_N - 1] * TREND_MIN:
            return {"action": "hold"}
        if self.step >= ENTRY_CUTOFF:
            return {"action": "hold"}
        prev = st.closes[-2] if len(st.closes) >= 2 else None
        # Dip buy: price pulled >=1% off its 24-candle high, then recovered
        # back above the fast EMA and ticked up. Buy the bounce, not the fall.
        dip_buy = False
        if len(st.closes) > BREAKOUT_N and prev is not None:
            hi = max(st.closes[-BREAKOUT_N - 1:-1])
            dip_buy = (
                close < hi * 0.99
                and close > st.ema_fast
                and close > prev
            )
        # Breakout buy: new 24-candle high with the EMAs stacked.
        breakout = False
        if len(st.closes) > BREAKOUT_N:
            hi = max(st.closes[-BREAKOUT_N - 1:-1])
            breakout = close >= hi
        if dip_buy or breakout:
            st.pending = ("buy", BUY_PCT, e, self.step)
            return {"action": "buy", "pct": BUY_PCT}
        return {"action": "hold"}


def main():
    bot = Bot()
    out = sys.stdout
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            line = json.loads(raw)
            dec = bot.decide(line)
        except Exception:
            dec = {"action": "hold"}
        out.write(json.dumps(dec) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
