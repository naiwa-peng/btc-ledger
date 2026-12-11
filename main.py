# BTC Ledger bot — "Keep the Most BTC" (conservative trend follower with drawdown circuit-breaker)
#
# Competition: make.fun "BTC Ledger: Trade 3 Assets, Keep the Most BTC"
#   (u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4), harness btc-ledger/v1.
#
# What the score rewards (from the kit RULES.txt):
#   score = final BTC * (1 - worst drawdown), over a future 3-day replay (288 x 15-minute steps)
#   of ETH, SOL and RAY quoted in BTC. Every trade pays 0.3%. Orders are 20-100% of total
#   holdings and fill at the next candle's open. An entry with no filled trade ranks below every
#   entry that traded and takes no prize, however much BTC it kept.
#
# Because drawdown multiplies the final balance, this bot treats capital preservation as the
# objective and profit as a bonus:
#   * At most ONE asset at a time, entered at the minimum size (20% of holdings). A second
#     20% tranche is added only when the open trade is already up 3% and the trend still
#     holds (pyramiding with house money; exposure stays under ~38%). A 10% drop in the held
#     asset therefore costs about 2% of equity on the first tranche, never more.
#   * Entries need a strong, confirmed uptrend in BTC terms: fast EMA above slow EMA, price
#     above the slow EMA with a buffer, 4-hour momentum above +4% and at least 2 standard
#     errors above zero (a trend, not candle noise), and the latest candle closing up.
#     In a flat or falling tape the bot simply stays in BTC.
#   * Exits ignore noise and react to breaks: -4% disaster stop, fast EMA under slow EMA with
#     price 1% under the slow EMA, 4-hour momentum under -2%, a trailing give-back exit once a
#     trade is up 5% (out on a 3% give-back from its peak), or a 24-hour time stop. No
#     averaging down, no martingale, no leverage (the harness has none).
#   * The bot keeps an exact internal ledger of its own orders, fills, fees and equity (the
#     replay sends only candles, never portfolio state), mirroring the harness rules in integer
#     pBTC. If its own equity drawdown from its peak reaches 2.5% it exits and stands down for
#     16 hours; at 4% it stops entering for the rest of the window.
#   * Prize eligibility guard: if no trade has filled by step 180 of 288, the bot buys 20% of
#     the asset with the strongest 4-hour momentum and sells it two steps later, whatever the
#     trend says. One minimum-size round trip costs about 0.12% of equity in fees and keeps the
#     entry eligible for a paid place.
#   * Late window: no new entries after step 250, and any position is sold by step 276 so the
#     result does not hinge on the forced closing sale.
#
# Protocol (agent-fun/btc-ledger/v1): one JSON candle line in on stdin, exactly one JSON decision
# line out on stdout, flushed at once, until end of input. Prices are integer strings in pBTC
# (10^-12 BTC) per whole unit; all price/ledger math below is exact integer arithmetic, floats
# are used only for EMA/momentum signals. The bot is deterministic: same candles, same answers.
# Standard library only; the grader runs `python3 -P -s /bot/main.py`.

import json
import math
import sys

STEP_MS = 15 * 60_000
TOTAL_STEPS = 288               # final window: 288 x 15-minute steps
PBTC = 10 ** 12                 # pBTC per BTC; quantities are also counted in 10^-12 units
FEE_NUM, FEE_DEN = 9970, 10000  # 0.3% fee: value kept after a trade
START_CASH = PBTC               # 1 BTC of paper money

BUY_PCT = 20                    # minimum order size the harness accepts = maximum preservation
ADD_PROFIT = 1.03               # pyramiding add only once the open trade is up 3%
MAX_EXPOSURE_PCT = 38           # never let one position reach 38% of holdings
SELL_PCT = 100                  # exits always close the whole position
EMA_FAST, EMA_SLOW = 8, 32      # 2h / 8h on 15-minute candles
MOM_STEPS = 16                  # 4-hour momentum lookback
MIN_HISTORY = EMA_SLOW + 2      # candles needed before any signal is trusted
ENTRY_MOMENTUM = 0.04           # 4h momentum must exceed +4% to enter (strong trends only)
ENTRY_TSTAT = 2.0               # ...and be at least 2 standard errors above zero (not noise)
ENTRY_BUFFER = 0.005            # close must sit at least 0.5% above the slow EMA
STOP_LOSS = 0.96                # exit if close <= fill price * 0.96 (disaster stop only)
TAKE_PROFIT = 1.50              # effectively off: the trailing exit and trend break do the work
TRAIL_ARM, TRAIL_GIVEBACK = 1.05, 0.03  # once up 5%, exit on a 3% give-back from the peak
TIME_STOP_STEPS = 96            # 24 hours maximum holding time
COOLDOWN_STEPS = 16             # 4 hours after an exit before the next entry (anti-whipsaw)
EXIT_MOMENTUM = -0.02           # exit if 4h momentum falls under -2% (deep break, not noise)
DD_STANDDOWN, DD_HALT = 0.025, 0.04      # own-equity drawdown circuit-breaker levels
STANDDOWN_STEPS = 64            # 16 hours with no new entries after a stand-down
LAST_ENTRY_STEP = 250
FORCE_FLAT_STEP = 276
GUARANTEE_STEP = 180            # force one minimum round trip by here if nothing has traded

HOLD = {"action": "hold"}


class AssetState:
    """Per-asset candle history and signal state."""

    __slots__ = ("closes", "ema_fast", "ema_slow", "last_t", "last_close")

    def __init__(self):
        self.closes = []        # recent closes (ints, pBTC), oldest first, capped
        self.ema_fast = None    # float EMAs of close, seeded with the first close
        self.ema_slow = None
        self.last_t = None
        self.last_close = None

    def update(self, t, close):
        self.closes.append(close)
        if len(self.closes) > 64:
            del self.closes[:-64]
        if self.ema_fast is None:
            self.ema_fast = self.ema_slow = float(close)
        else:
            kf = 2.0 / (EMA_FAST + 1)
            ks = 2.0 / (EMA_SLOW + 1)
            self.ema_fast += kf * (close - self.ema_fast)
            self.ema_slow += ks * (close - self.ema_slow)
        self.last_t = t
        self.last_close = close

    def momentum(self):
        """Close-to-close return over MOM_STEPS candles, or None without enough history."""
        if len(self.closes) <= MOM_STEPS:
            return None
        return self.closes[-1] / self.closes[-1 - MOM_STEPS] - 1.0

    def momentum_tstat(self):
        """Momentum in standard errors: sum of log returns / (stdev * sqrt(n)).

        A drift that is large next to the candle-to-candle noise is a trend; one that is not
        is chop, and trading chop only pays fees and drawdown.
        """
        if len(self.closes) <= MOM_STEPS:
            return None
        rets = [math.log(self.closes[i] / self.closes[i - 1])
                for i in range(len(self.closes) - MOM_STEPS, len(self.closes))]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        sd = math.sqrt(var)
        if sd <= 0:
            return None
        return sum(rets) / (sd * math.sqrt(len(rets)))


class Bot:
    """Decision engine plus an exact mirror of the harness ledger for its own orders."""

    def __init__(self):
        self.assets = {}            # asset -> AssetState
        self.cash = START_CASH      # BTC balance in pBTC (falls only when a buy fills)
        self.positions = {}         # asset -> quantity in 10^-12 units
        self.pending = []           # orders awaiting the next step: dicts, in decision order
        self.step = -1              # index of the current step (distinct candle timestamps seen)
        self.step_t = None          # timestamp of the current step
        self.filled_trades = 0
        self.entry_fill_price = None  # fill price of the open position (pBTC per unit)
        self.entry_step = None
        self.position_peak_close = None
        self.equity_peak = START_CASH
        self.standdown_until = -1
        self.cooldown_until = -1
        self.halted = False
        self.guarantee_open = False   # the forced eligibility round trip is in flight
        self.guarantee_sell_step = None

    # ----- ledger mirror (harness rules, integer pBTC) -----

    def total_holdings(self):
        """E: cash plus every position valued at its latest close, no fee."""
        e = self.cash
        for asset, qty in self.positions.items():
            st = self.assets.get(asset)
            if qty > 0 and st is not None and st.last_close:
                e += qty * st.last_close // PBTC
        return e

    def apply_fills(self, asset, t, open_price):
        """Fill this asset's pending orders at this candle's open if it is the very next step.

        Orders decided at step s fill at the open of step s+1's candle for that asset; if the
        asset has no candle at s+1 the order is rejected. A candle arriving here is that next
        candle exactly when its timestamp is one step after the decision's.
        """
        still_pending = []
        for order in self.pending:
            if order["asset"] != asset:
                still_pending.append(order)
                continue
            if t != order["t"] + STEP_MS:
                continue  # no candle at the next step: rejected, nothing changes
            if order["side"] == "buy":
                spend = order["spend"]
                qty = (spend * FEE_NUM // FEE_DEN) * PBTC // open_price
                if qty > 0 and spend <= self.cash:
                    old_qty = self.positions.get(asset, 0)
                    self.cash -= spend
                    self.positions[asset] = old_qty + qty
                    self.filled_trades += 1
                    if old_qty > 0 and self.entry_fill_price:
                        # Pyramiding add: blend the average fill price, keep the original
                        # entry step so the time stop still measures the whole trade.
                        self.entry_fill_price = (old_qty * self.entry_fill_price
                                                 + qty * open_price) / (old_qty + qty)
                    else:
                        self.entry_fill_price = open_price
                        self.entry_step = self.step
                        self.position_peak_close = open_price
                    if order.get("guarantee"):
                        self.guarantee_open = True
                        self.guarantee_sell_step = self.step + 2
            else:  # sell: qty was fixed at decision time from the then-latest close
                qty = min(order["qty"], self.positions.get(asset, 0))
                if qty > 0:
                    proceeds = (qty * open_price // PBTC) * FEE_NUM // FEE_DEN
                    self.cash += proceeds
                    left = self.positions.get(asset, 0) - qty
                    if left > 0:
                        self.positions[asset] = left
                    else:
                        self.positions.pop(asset, None)
                        self.entry_fill_price = None
                        self.entry_step = None
                        self.position_peak_close = None
                        self.guarantee_open = False
                        self.cooldown_until = self.step + COOLDOWN_STEPS
                    self.filled_trades += 1
        self.pending = still_pending

    def update_equity_guard(self):
        """Track own-equity peak/drawdown at step closes and trip the circuit-breaker."""
        e = self.total_holdings()
        if e > self.equity_peak:
            self.equity_peak = e
        if self.equity_peak > 0:
            dd = 1.0 - e / self.equity_peak
            if dd >= DD_HALT:
                self.halted = True
            elif dd >= DD_STANDDOWN and self.step > self.standdown_until:
                self.standdown_until = self.step + STANDDOWN_STEPS

    # ----- order helpers -----

    def queue_buy(self, asset, t, guarantee=False):
        e = self.total_holdings()
        spend = e * BUY_PCT // 100
        waiting = sum(o["spend"] for o in self.pending if o["side"] == "buy")
        if spend <= 0 or spend > self.cash - waiting:
            return HOLD
        self.pending.append({"asset": asset, "side": "buy", "t": t, "spend": spend,
                             "guarantee": guarantee})
        return {"action": "buy", "pct": BUY_PCT}

    def queue_sell_all(self, asset, t):
        qty = self.positions.get(asset, 0)
        if qty <= 0:
            return HOLD
        # Sell 100%: want = E, qty = floor(E * 10^12 / latest close) >= position, so the whole
        # position goes. Mirror that here by fixing the quantity to the full position.
        self.pending.append({"asset": asset, "side": "sell", "t": t, "qty": qty})
        return {"action": "sell", "pct": SELL_PCT}

    def held_asset(self):
        for asset, qty in self.positions.items():
            if qty > 0:
                return asset
        return None

    def has_pending(self):
        return len(self.pending) > 0

    # ----- signals -----

    def entry_signal(self, st, open_price, close):
        if len(st.closes) < MIN_HISTORY:
            return False
        mom = st.momentum()
        if mom is None or mom <= ENTRY_MOMENTUM:
            return False
        tstat = st.momentum_tstat()
        if tstat is None or tstat < ENTRY_TSTAT:
            return False
        if st.ema_fast <= st.ema_slow:
            return False
        if close <= st.ema_slow * (1.0 + ENTRY_BUFFER):
            return False
        if close <= open_price:  # latest candle must close up
            return False
        if close <= st.closes[-2]:
            return False
        return True

    def exit_signal(self, st, close):
        if self.guarantee_open:
            return self.step >= (self.guarantee_sell_step or 0)
        if self.entry_fill_price:
            if close <= self.entry_fill_price * STOP_LOSS:
                return True
            if close >= self.entry_fill_price * TAKE_PROFIT:
                return True
            if self.position_peak_close and self.position_peak_close >= self.entry_fill_price * TRAIL_ARM:
                if close <= self.position_peak_close * (1.0 - TRAIL_GIVEBACK):
                    return True
        if st.ema_fast < st.ema_slow and close < st.ema_slow * 0.99:
            return True
        mom = st.momentum()
        if mom is not None and mom < EXIT_MOMENTUM:
            return True
        if self.entry_step is not None and self.step - self.entry_step >= TIME_STOP_STEPS:
            return True
        return False

    # ----- main decision -----

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset, t = c.get("asset"), c.get("t")
        open_s, close_s = c.get("open"), c.get("close")
        if not isinstance(asset, str) or type(t) is not int:
            return HOLD
        if not (isinstance(open_s, str) and open_s.isascii() and open_s.isdigit()):
            return HOLD
        if not (isinstance(close_s, str) and close_s.isascii() and close_s.isdigit()):
            return HOLD
        if len(open_s) > 20 or len(close_s) > 20:
            return HOLD
        open_price, close = int(open_s), int(close_s)
        if open_price <= 0 or close <= 0:
            return HOLD

        # A new timestamp starts a new step. Fills for this asset happen at this open, before
        # this line is answered, exactly as the harness orders them.
        if self.step_t is None or t != self.step_t:
            self.step += 1
            self.step_t = t
        st = self.assets.setdefault(asset, AssetState())
        self.apply_fills(asset, t, open_price)
        st.update(t, close)
        if self.held_asset() == asset and self.position_peak_close is not None:
            if close > self.position_peak_close:
                self.position_peak_close = close
        self.update_equity_guard()

        held = self.held_asset()
        breaker_tripped = self.halted or self.step <= self.standdown_until

        # Exits first: late-window flattening, circuit-breaker, then ordinary exit rules.
        if held == asset and not self.has_pending():
            if self.step >= FORCE_FLAT_STEP or breaker_tripped or self.exit_signal(st, close):
                return self.queue_sell_all(asset, t)
            # Pyramiding: add one more minimum tranche only when the open trade is already
            # in profit and the trend signal still holds. The first tranche's risk is never
            # increased while it is losing; total exposure stays under ~40% of holdings.
            if (not self.guarantee_open and self.entry_fill_price
                    and close >= self.entry_fill_price * ADD_PROFIT
                    and self.step <= LAST_ENTRY_STEP
                    and self.entry_signal(st, open_price, close)):
                e = self.total_holdings()
                pos_value = self.positions.get(asset, 0) * close // PBTC
                if e > 0 and pos_value * 100 < e * MAX_EXPOSURE_PCT:
                    return self.queue_buy(asset, t)

        # Entries: flat, nothing pending, breaker clear, cooldown over, inside the entry window.
        if held is None and not self.has_pending() and not breaker_tripped:
            if self.step > self.cooldown_until and self.step <= LAST_ENTRY_STEP \
                    and self.entry_signal(st, open_price, close):
                return self.queue_buy(asset, t)

        # Prize-eligibility guard: guarantee at least one filled trade. Runs even during a
        # stand-down (a 20% two-step round trip risks far less than forfeiting eligibility),
        # but never overrides an ordinary position.
        if (held is None and not self.has_pending() and self.filled_trades == 0
                and self.step >= GUARANTEE_STEP and self.step <= LAST_ENTRY_STEP):
            best_asset, best_mom = None, None
            for name, s in self.assets.items():
                m = s.momentum()
                if m is not None and (best_mom is None or m > best_mom):
                    best_asset, best_mom = name, m
            if best_asset == asset:
                return self.queue_buy(asset, t, guarantee=True)

        return HOLD


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
