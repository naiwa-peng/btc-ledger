# Strategy — BTC Ledger: Trade 3 Assets, Keep the Most BTC

## The scoring problem

The harness (`btc-ledger/v1`) replays 288 fifteen-minute steps (2026-12-11T12:15Z to
2026-12-14T12:00Z, recorded after entries close) of ETH, SOL and RAY quoted in BTC. The bot
starts with 1 BTC of paper money, answers each candle with hold / buy / sell at 20–100% of
total holdings, pays 0.3% per trade, and fills at the next candle's open.

Score = final BTC × (1 − worst drawdown). Drawdown therefore taxes twice: once in the balance
it leaves behind, once as the multiplier. And an entry with no filled trade ranks below every
entry that traded and takes no prize — pure holding scores 1.0 but cannot place.

That shapes the whole design: **capital preservation first, profit second, and never forfeit
eligibility.**

## Rules of the bot (main.py, Python standard library only)

- **One asset at a time, minimum size.** Entries are 20% of holdings (the smallest order the
  harness accepts). A second 20% tranche is added only when the open trade is already up 3%
  and the trend signal still holds (pyramiding with house money, exposure capped under ~38%).
  A 10% drop in the held asset costs ~2% of equity on the first tranche.
- **Strong-trend entries only.** All of: EMA8 > EMA32; close at least 0.5% above EMA32;
  4-hour momentum above +4%; momentum at least 2 standard errors above zero (a trend, not
  candle noise); latest candle closes up and above the previous close. In flat or falling
  tapes the bot stays in BTC.
- **Noise-tolerant exits.** −4% disaster stop; EMA8 under EMA32 with price 1% under EMA32;
  4-hour momentum under −2%; trailing exit once up 5% (out on a 3% give-back from the peak);
  24-hour time stop; 4-hour cooldown after every exit.
- **Drawdown circuit-breaker.** The bot mirrors the harness ledger exactly in integer pBTC
  (its own orders, fills, fees, equity), because the replay sends candles only, never
  portfolio state. Own-equity drawdown ≥2.5% from peak → exit and stand down 16 hours;
  ≥4% → no new entries for the rest of the window.
- **Eligibility guard.** If no trade has filled by step 180 of 288, buy 20% of the asset with
  the strongest 4-hour momentum and sell it two steps later. One minimum round trip costs
  ~0.12% of equity in fees and keeps the entry prize-eligible.
- **Late window.** No entries after step 250; flat by step 276.
- Deterministic (identical answers on repeated runs, verified), no network, no randomness,
  exact integer ledger math; floats only for EMA/momentum signals.

## Backtest (kit practice window, 2026-12-01 → 2026-12-04)

Exact local replay of the harness rules (`backtest.py`; BTC-quoted candles computed as the
harness's `btcQuotedCandle`, integer fills/fees/scoring):

| entry | final BTC | worst DD | score | trades |
|---|---|---|---|---|
| hold (null entry) | 1.000000 | 0.00% | 1.000000 | 0 (ineligible) |
| buy & hold ETH 100% | 1.088573 | 1.81% | 1.068868 | 1 |
| buy & hold SOL 100% | 1.064418 | 3.60% | 1.026067 | 1 |
| buy & hold RAY 100% | 1.092053 | 4.73% | 1.040419 | 1 |
| kit baseline momentum-python | 0.787967 | 21.20% | 0.620892 | 440 |
| **this bot** | **1.012290** | **1.41%** | **0.998057** | **5** |

The practice window was a strong alt-vs-BTC uptrend, so buy & hold wins there; the kit's
momentum baseline shows the opposite failure mode (440 trades, −21% drawdown). This bot took
5 trades, kept drawdown at 1.41%, and finished above 1 BTC.

Synthetic regime stress test (`sweep.py`, seeded correlated random walks, median of 12 seeds;
"one-trip" = one minimum round trip then hold, score ≈0.998):

| regime | this bot | one-trip | best buy & hold |
|---|---|---|---|
| uptrend +8% | 0.9914 | 0.9984 | 1.1097 |
| downtrend −8% | 0.9944 | 0.9980 | 0.8658 |
| chop 0% | 0.9947 | 0.9982 | 0.9876 |
| mid-window crash | 0.9948 | 0.9982 | 0.7602 |
| strong up +20% | 0.9997 | 0.9987 | 1.2987 |

In pure noise any active trading trails the one-trip benchmark by a few tenths of a percent;
the bot's strict entries keep that gap small while avoiding buy & hold's crash losses, and it
passes the one-trip benchmark when trends are strong (and on the real practice window it
finished at 1.0123 BTC with a 0.9981 score).

## Files

- `main.py` — the entrypoint (grader runs `python3 -P -s /bot/main.py`).
- `backtest.py` — exact local replay used for the table above.
- `sweep.py` — parameter sweep + synthetic regime stress test.
- `backtest-results.txt` — raw output of the final backtest run.
