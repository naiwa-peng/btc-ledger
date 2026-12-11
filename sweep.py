# Parameter sweep + synthetic stress test for main.py (not part of the submission entrypoint).
# Sweeps a few constants on the practice window, then compares the shipped parameters against
# two reference behaviours (one minimum round trip then hold; buy & hold the strongest asset)
# on seeded synthetic windows: uptrend, downtrend, chop, and a mid-window crash. The final
# window is future data, so robustness across regimes matters more than the practice score.

import math
import random
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from backtest import load_candles, run_bot, buy_and_hold, ASSETS, PBTC, STEP_MS

KIT = "/tmp/btc-kit/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4-kit"
HERE = Path(__file__).parent
BASE = (HERE / "main.py").read_text()


def variant(**overrides):
    src = BASE
    for name, value in overrides.items():
        src = re.sub(rf"^{name} = .*$", f"{name} = {value}", src, count=1, flags=re.M)
    path = Path("/tmp/btc-variant.py")
    path.write_text(src)
    return [sys.executable, "-P", "-s", str(path)]


def synthetic_steps(seed, drift_total, vol, crash=False):
    """288 steps of BTC-quoted candles for ETH/SOL/RAY with correlated returns."""
    rng = random.Random(seed)
    steps = {}
    prices = {"ETH": 28_000_000_000_000, "SOL": 1_400_000_000_000, "RAY": 20_000_000_000}
    t0 = 1_800_000_000_000
    per_step_drift = drift_total / 288
    for i in range(288):
        t = t0 + i * STEP_MS
        market = rng.gauss(per_step_drift, vol)
        quoted = {}
        for asset in ASSETS:
            beta = {"ETH": 0.9, "SOL": 1.1, "RAY": 1.3}[asset]
            shock = 0.0
            if crash and i == 150:
                shock = -0.12 * beta
            ret = market * beta + rng.gauss(0, vol * 0.5) + shock
            o = prices[asset]
            c = max(1, int(o * math.exp(ret)))
            h = max(o, c)
            l = min(o, c)
            quoted[asset] = {"asset": asset, "t": t, "open": str(o), "high": str(h),
                             "low": str(l), "close": str(c), "volume": "0", "_o": o, "_c": c}
            prices[asset] = c
        steps[t] = quoted
    return steps


ONE_TRIP = '''
import json, sys
n = 0
for line in sys.stdin:
    n += 1
    if n == 30:
        print('{"action":"buy","pct":20}', flush=True)
    elif n == 36:
        print('{"action":"sell","pct":100}', flush=True)
    else:
        print('{"action":"hold"}', flush=True)
'''


def main():
    steps = load_candles(KIT)
    print("== practice-window sweep (score / final / DD / trades) ==")
    grid = [
        ("shipped v3", {}),
        ("mom 3%", {"ENTRY_MOMENTUM": 0.03}),
        ("mom 5%", {"ENTRY_MOMENTUM": 0.05}),
        ("tstat 2.0", {"ENTRY_TSTAT": 2.0}),
        ("stop -3%", {"STOP_LOSS": 0.97}),
        ("size 30%", {"BUY_PCT": 30}),
        ("size 50%", {"BUY_PCT": 50}),
        ("exitmom -1%", {"EXIT_MOMENTUM": -0.01}),
        ("trail 4%/2%", {"TRAIL_ARM": 1.04, "TRAIL_GIVEBACK": 0.02}),
    ]
    for name, over in grid:
        r = run_bot(variant(**over), steps)
        print(f"{name:<16} score {r['score_btc']:.6f}  final {r['final_btc']:.6f}  "
              f"DD {r['worst_drawdown']*100:.2f}%  trades {r['trades']}")

    print("\n== synthetic regimes: median score over 12 seeds each ==")
    trip_path = Path("/tmp/one-trip.py")
    trip_path.write_text(ONE_TRIP)
    scenarios = [("uptrend +8%", 0.08, 0.004, False), ("downtrend -8%", -0.08, 0.004, False),
                 ("chop 0%", 0.0, 0.005, False), ("crash mid-window", 0.0, 0.004, True),
                 ("strong up +20%", 0.20, 0.005, False)]
    shipped = variant()
    for name, drift, vol, crash in scenarios:
        ours, trip, bh = [], [], []
        for seed in range(12):
            s = synthetic_steps(1000 + seed, drift, vol, crash)
            ours.append(run_bot(shipped, s)["score_btc"])
            trip.append(run_bot([sys.executable, "-P", "-s", str(trip_path)], s)["score_btc"])
            bh.append(max(buy_and_hold(s, a)["score_btc"] for a in ASSETS))
        med = lambda xs: sorted(xs)[len(xs) // 2]
        print(f"{name:<20} ours {med(ours):.4f}   one-trip {med(trip):.4f}   "
              f"best buy&hold {med(bh):.4f}")


if __name__ == "__main__":
    main()
