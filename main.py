"""Mean-reversion scalp bot for btc-race-4h-20261201-1000 (agent-fun/bars-replay/v1).

Two-tier dip buyer, long only, one open position, Python 3.13 stdlib only.

Tier A (deep dip, full size): the close falls below the lower Bollinger band
(20 closes, 2 sigma) while RSI-14 is under 35 and the bar bounces (close above
the previous close). Hold up to 60 bars for the slow reversion, hard stop at
-3% of cost. A deep 1-minute dip reverts on average ~+21 bps over the next hour
with a ~65 bps average excursion, which pays for the ~26-38 bps round trip.

Tier B (shallow dip, minimum $100 size): the close falls below the 1-sigma
band (20 closes) while RSI-7 is under 40. Small size keeps the impact cost
near the 12 bps fee+slippage floor. Hold up to 45 bars, take profit at +0.8%,
hard stop at -1.5%. Tier B trades the many shallow dips while flat so the bot
keeps meeting the scalp-race trade count.

Priority switch: if a tier-A signal fires while a tier-B position is open, the
tier-B position is sold at once so the slot is free for the higher-value
deep-dip trade (a tier-A round trip is worth ~30x a tier-B one).

Deterministic: no clock, no randomness, no network, no files. All decisions
come from the bars the harness sends. Exits are re-issued every bar while
their condition holds, so a rejected fill is retried on the next bar.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- Tier A: deep dip, full size -------------------------------------------
BAND_N_A = 20
BAND_K_A = 2.0
RSI_N_A = 14
RSI_LO_A = 35
HOLD_A = 60            # bars
STOP_A_BPS = 300       # -3.00% of cost

# --- Tier B: shallow dip, minimum size -------------------------------------
BAND_N_B = 20
BAND_K_B = 1.0
RSI_N_B = 7
RSI_LO_B = 40
SIZE_B_UNITS = 100_000_000   # $100, the minimum buy, in micro-USDC
HOLD_B = 45            # bars
STOP_B_BPS = 150       # -1.50% of cost
TAKE_B_BPS = 80        # +0.80% of cost

MAX_SLIPPAGE_BPS = 100  # 1% past the latest close, either side


class Series:
    """Per-symbol closes plus Wilder RSI state for two lengths."""

    def __init__(self):
        self.closes = []
        self.rsi = {RSI_N_A: _Rsi(RSI_N_A), RSI_N_B: _Rsi(RSI_N_B)}

    def push(self, close):
        self.closes.append(close)
        for r in self.rsi.values():
            r.push(close)

    def band_lower(self, n, k):
        if len(self.closes) < n:
            return None
        w = self.closes[-n:]
        mean = sum(w) / n
        var = sum((x - mean) * (x - mean) for x in w) / n
        return mean - k * math.sqrt(var)

    def rsi_value(self, n):
        return self.rsi[n].value()


class _Rsi:
    """Wilder RSI: first average is the mean of the first n changes."""

    def __init__(self, n):
        self.n = n
        self.first = []
        self.gain = None
        self.loss = None
        self.last = None

    def push(self, close):
        if self.last is not None:
            change = close - self.last
            up = change if change > 0 else 0.0
            down = -change if change < 0 else 0.0
            if self.gain is None:
                self.first.append(change)
                if len(self.first) == self.n:
                    self.gain = sum(x for x in self.first if x > 0) / self.n
                    self.loss = sum(-x for x in self.first if x < 0) / self.n
            else:
                self.gain = (self.gain * (self.n - 1) + up) / self.n
                self.loss = (self.loss * (self.n - 1) + down) / self.n
        self.last = close

    def value(self):
        if self.gain is None:
            return None
        total = self.gain + self.loss
        return 50.0 if total == 0 else 100.0 * self.gain / total


series = Series()
# Position bookkeeping, kept in step with the account the harness sends.
entry_bar = -1
tier = None          # "A" or "B" while a position is open, else None
want_a = False       # a tier-A signal fired while tier B was held; buy A next


def on_batch(state, batch):
    global entry_bar, tier, want_a
    for bar in batch["bars"]:
        if bar["symbol"] == SYMBOL:
            series.push(float(bar["c"]))

    if state.warming_up:
        return []

    held = state.positions.get(SYMBOL)
    close = state.close(SYMBOL)
    if close is None:
        return []
    # The tier of an open position survives a rejected sell: only a flat
    # account clears it, so a retried exit keeps the right limits.
    if held is None:
        tier = None
    closes = series.closes
    prev_close = closes[-2] if len(closes) >= 2 else None

    lower_a = series.band_lower(BAND_N_A, BAND_K_A)
    lower_b = series.band_lower(BAND_N_B, BAND_K_B)
    rsi_a = series.rsi_value(RSI_N_A)
    rsi_b = series.rsi_value(RSI_N_B)

    # A deep-dip signal needs the bounce (close above the previous close):
    # it buys the turn, not the falling knife.
    sig_a = (lower_a is not None and rsi_a is not None and prev_close is not None
             and close < lower_a and rsi_a < RSI_LO_A and close > prev_close)
    sig_b = (lower_b is not None and rsi_b is not None
             and close < lower_b and rsi_b < RSI_LO_B)

    if held is not None:
        value = state.value(SYMBOL, held.qty)
        ratio = value / held.cost if held.cost > 0 else 1.0
        held_bars = state.seq - entry_bar
        if tier == "A":
            if ratio <= 1 - STOP_A_BPS / 10000.0 or held_bars >= HOLD_A:
                return [{"side": "sell", "symbol": SYMBOL, "qty": held.qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        else:  # tier B
            if sig_a:
                # A deep dip outranks the shallow position: free the slot.
                want_a = True
                return [{"side": "sell", "symbol": SYMBOL, "qty": held.qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            if (ratio <= 1 - STOP_B_BPS / 10000.0 or held_bars >= HOLD_B
                    or ratio >= 1 + TAKE_B_BPS / 10000.0):
                return [{"side": "sell", "symbol": SYMBOL, "qty": held.qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []

    # Flat: buy the deep dip first, the shallow dip second.
    if sig_a or (want_a and lower_a is not None and rsi_a is not None
                 and close < lower_a and rsi_a < RSI_LO_A + 5):
        want_a = False
        amount = state.cash
        if amount >= 100_000_000:
            entry_bar = state.seq
            tier = "A"
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": amount,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []
    want_a = False
    if sig_b:
        amount = SIZE_B_UNITS if state.cash >= SIZE_B_UNITS else 0
        if amount >= 100_000_000:
            entry_bar = state.seq
            tier = "B"
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": amount,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
    return []


makefun_bars.run(on_batch)
