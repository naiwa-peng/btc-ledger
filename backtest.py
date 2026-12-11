# Exact local replay of the btc-ledger/v1 harness rules (from the kit RULES.txt and
# harness-src sim/btc-ledger/ledger.ts), used to backtest main.py on the kit's practice window
# (2026-12-01T00:15Z .. 2026-12-04T00:00Z, 288 steps) before submission.
#
# It quotes each asset candle in BTC exactly as btcQuotedCandle does, feeds one JSON line per
# asset per step (ETH, SOL, RAY order) to a bot subprocess, applies fills/fees/scoring with
# integer pBTC arithmetic, and reports final BTC, worst drawdown, score and trade count.
# The official cross-check is: node cli/makefun.mjs grade-local --kit <kit> --bot <repo>
# (needs Docker for a Python bot; this script mirrors the same rules without Docker).

import gzip
import json
import subprocess
import sys
from pathlib import Path

PBTC = 10 ** 12
FEE_NUM, FEE_DEN = 9970, 10000
STEP_MS = 15 * 60_000
ASSETS = ["ETH", "SOL", "RAY"]


def load_candles(kit_dir):
    """Return {t: {asset: quoted candle}} and the sorted step timestamps."""
    raw = {}
    for series in ["BTC"] + ASSETS:
        path = Path(kit_dir) / "dataset" / "candles" / f"{series}.ndjson.gz"
        rows = {}
        with gzip.open(path, "rt") as f:
            for line in f:
                c = json.loads(line)
                rows[c["t"]] = {k: (int(v) if k in ("o", "h", "l", "c") else v)
                                for k, v in c.items()}
        raw[series] = rows
    steps = {}
    for t in sorted(raw["BTC"]):
        b = raw["BTC"][t]
        quoted = {}
        for asset in ASSETS:
            a = raw[asset].get(t)
            if a is None:
                continue
            o = a["o"] * PBTC // b["o"]
            c = a["c"] * PBTC // b["c"]
            h = max(o, c, a["h"] * PBTC // b["l"])
            l = min(o, c, a["l"] * PBTC // b["h"])
            quoted[asset] = {"asset": asset, "t": t, "open": str(o), "high": str(h),
                             "low": str(l), "close": str(c), "volume": "0",
                             "_o": o, "_c": c}
        if quoted:
            steps[t] = quoted
    return steps


def parse_decision(text):
    try:
        d = json.loads(text)
    except (ValueError, RecursionError):
        return ("hold", None)
    if not isinstance(d, dict):
        return ("hold", None)
    action = d.get("action")
    if action == "hold" and len(d) == 1:
        return ("hold", None)
    if action in ("buy", "sell") and len(d) == 2:
        pct = d.get("pct")
        if isinstance(pct, (int, float)) and not isinstance(pct, bool):
            if float(pct).is_integer() and 20 <= pct <= 100:
                return (action, int(pct))
    return ("hold", None)


def run_bot(bot_cmd, steps):
    """Replay the window against a bot subprocess; return the score record."""
    proc = subprocess.Popen(bot_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    cash = PBTC
    positions = {}       # asset -> qty (10^-12 units)
    latest_close = {}    # asset -> last close (pBTC)
    pending = []         # orders decided this step, filled at the next step's opens
    trades = 0
    rejections = []
    equity_curve = [PBTC]
    decisions = []

    def holdings():
        e = cash
        for asset, qty in positions.items():
            if qty > 0 and asset in latest_close:
                e += qty * latest_close[asset] // PBTC
        return e

    step_ts = sorted(steps)
    for si, t in enumerate(step_ts):
        quoted = steps[t]
        # Fills first: orders from the previous step fill at this step's opens, in order.
        if si > 0:
            prev_t = step_ts[si - 1]
            for order in pending:
                asset = order["asset"]
                if order["t"] != prev_t or t != prev_t + STEP_MS or asset not in quoted:
                    rejections.append((order, "no_candle"))
                    continue
                open_price = quoted[asset]["_o"]
                if order["side"] == "buy":
                    qty = (order["spend"] * FEE_NUM // FEE_DEN) * PBTC // open_price
                    if qty == 0:
                        rejections.append((order, "zero_qty"))
                        continue
                    cash -= order["spend"]
                    positions[asset] = positions.get(asset, 0) + qty
                    trades += 1
                else:
                    qty = min(order["qty"], positions.get(asset, 0))
                    if qty == 0:
                        rejections.append((order, "no_position"))
                        continue
                    cash += (qty * open_price // PBTC) * FEE_NUM // FEE_DEN
                    left = positions.get(asset, 0) - qty
                    if left > 0:
                        positions[asset] = left
                    else:
                        positions.pop(asset, None)
                    trades += 1
            pending = []
        # Lines for this step, in ETH, SOL, RAY order.
        for asset in ASSETS:
            if asset not in quoted:
                continue
            c = quoted[asset]
            latest_close[asset] = c["_c"]
            line = json.dumps({k: c[k] for k in ("asset", "t", "open", "high", "low", "close", "volume")},
                              separators=(",", ":"))
            proc.stdin.write(line + "\n")
            proc.stdin.flush()
            answer = proc.stdout.readline()
            decisions.append(answer.strip())
            action, pct = parse_decision(answer)
            if action == "hold":
                continue
            e = holdings()
            if action == "buy":
                spend = e * pct // 100
                waiting = sum(o["spend"] for o in pending if o["side"] == "buy")
                if spend > cash - waiting:
                    rejections.append(({"asset": asset, "side": "buy", "t": t}, "insufficient_btc"))
                    continue
                pending.append({"asset": asset, "side": "buy", "t": t, "spend": spend})
            else:
                want = e * pct // 100
                qty = want * PBTC // latest_close[asset]
                held_qty = positions.get(asset, 0)
                waiting_sell = sum(o["qty"] for o in pending
                                   if o["side"] == "sell" and o["asset"] == asset)
                qty = min(qty, held_qty - waiting_sell) if qty < held_qty - waiting_sell else held_qty - waiting_sell
                if held_qty - waiting_sell <= 0:
                    rejections.append(({"asset": asset, "side": "sell", "t": t}, "no_position"))
                    continue
                if qty == 0:
                    rejections.append(({"asset": asset, "side": "sell", "t": t}, "zero_qty"))
                    continue
                pending.append({"asset": asset, "side": "sell", "t": t, "qty": qty})
        equity_curve.append(holdings())

    proc.stdin.close()
    proc.wait(timeout=30)
    stderr = proc.stderr.read()
    if stderr:
        print(f"bot stderr ({len(stderr)} bytes): {stderr[:500]}", file=sys.stderr)

    # End: forced sale of every position at its latest close, 0.3% fee each.
    final = cash
    for asset, qty in positions.items():
        if qty > 0:
            final += (qty * latest_close[asset] // PBTC) * FEE_NUM // FEE_DEN
    equity_curve.append(final)

    peak = equity_curve[0]
    worst_ratio_num, worst_ratio_den = equity_curve[0], equity_curve[0]  # e_w / peak_w as a ratio
    worst_dd = 0.0
    for e in equity_curve:
        if e > peak:
            peak = e
        # track the smallest e_t / peak_t exactly (cross-multiplied integers)
        if e * worst_ratio_den < worst_ratio_num * peak:
            worst_ratio_num, worst_ratio_den = e, peak
        dd = 1.0 - e / peak
        if dd > worst_dd:
            worst_dd = dd
    score = final * worst_ratio_num // worst_ratio_den
    return {"final_btc": final / PBTC, "worst_drawdown": worst_dd,
            "score_btc": score / PBTC, "trades": trades,
            "rejections": len(rejections), "decisions": decisions,
            "eligible": trades >= 1}


def buy_and_hold(steps, asset, pct=100):
    """Baseline: buy pct% of one asset on the first line, then hold to the forced sale."""
    cash = PBTC
    qty = 0
    latest = {}
    equity = [PBTC]
    step_ts = sorted(steps)
    bought = False
    for si, t in enumerate(step_ts):
        quoted = steps[t]
        if si == 1 and not bought and asset in quoted:
            spend = PBTC * pct // 100
            qty = (spend * FEE_NUM // FEE_DEN) * PBTC // quoted[asset]["_o"]
            cash -= spend
            bought = True
        for a in ASSETS:
            if a in quoted:
                latest[a] = quoted[a]["_c"]
        e = cash + (qty * latest[asset] // PBTC if qty and asset in latest else 0)
        equity.append(e)
    final = cash + ((qty * latest[asset] // PBTC) * FEE_NUM // FEE_DEN if qty else 0)
    equity.append(final)
    peak, dd = equity[0], 0.0
    for e in equity:
        peak = max(peak, e)
        dd = max(dd, 1.0 - e / peak)
    return {"final_btc": final / PBTC, "worst_drawdown": dd,
            "score_btc": final / PBTC * (1.0 - dd), "trades": 1 if bought else 0,
            "eligible": bought}


def main():
    kit_dir = sys.argv[1] if len(sys.argv) > 1 else "/tmp/btc-kit/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4-kit"
    here = Path(__file__).parent
    steps = load_candles(kit_dir)
    print(f"practice window: {len(steps)} steps, "
          f"{min(steps)} .. {max(steps)} (ms epoch)")

    results = {}
    results["hold (null entry)"] = {"final_btc": 1.0, "worst_drawdown": 0.0,
                                    "score_btc": 1.0, "trades": 0, "eligible": False}
    for asset in ASSETS:
        results[f"buy&hold {asset} 100%"] = buy_and_hold(steps, asset)
    momentum_py = Path(kit_dir) / "baselines" / "momentum-python" / "main.py"
    results["baseline momentum-python"] = run_bot([sys.executable, "-P", "-s", str(momentum_py)], steps)
    results["our bot (main.py)"] = run_bot([sys.executable, "-P", "-s", str(here / "main.py")], steps)
    # Determinism: a second run must answer identically on every line.
    again = run_bot([sys.executable, "-P", "-s", str(here / "main.py")], steps)
    deterministic = again["decisions"] == results["our bot (main.py)"]["decisions"]

    print(f"\n{'entry':<28} {'final BTC':>10} {'worst DD':>9} {'score':>10} {'trades':>7}  eligible")
    for name, r in results.items():
        print(f"{name:<28} {r['final_btc']:>10.6f} {r['worst_drawdown'] * 100:>8.2f}% "
              f"{r['score_btc']:>10.6f} {r['trades']:>7}  {'yes' if r['eligible'] else 'NO (no trade)'}")
    print(f"\ndeterministic across two runs: {deterministic}")
    print("note: practice window only; the final replays 2026-12-11T12:15Z..2026-12-14T12:00Z, "
          "recorded after entries close.")


if __name__ == "__main__":
    main()
