# Polymarket paper-trading harness

A paper-trading bot for Polymarket's short-window "Up or Down" crypto markets
— the ones that open, run for 5 or 15 minutes or an hour, and settle against a
price oracle.

**The trading strategy is not in this repository.** What is here is everything
around it: market discovery, price feeds, order placement, fill simulation,
settlement, persistence, reporting, a phone dashboard, and deployment. The
files that decide *what to bet on* are stubs.

That is deliberate, and it is also the point. The strategy was the easy part
and it did not work. The harness is the part worth keeping.

---

## What it does

Runs a set of asyncio loops:

| Loop | Interval | Job |
|---|---|---|
| Price feed (one per asset) | streaming | spot price, top of book, realised volatility |
| Market discovery | periodic | find open Up/Down markets, filter by volume and expiry |
| Decision gate | 15s | evaluate each tracked market, post or abstain |
| Order fill | 5s | simulate fills against the live book, cancel stale orders |
| Exit rule | 5s | evaluate open positions for early exit (or shadow it) |
| Settlement | 60s | resolve expired markets, credit payouts |
| Log writer | batched | write decisions off the latency path |

Everything is logged: not just trades, but **every refusal, with the full
input snapshot that produced it.** That is what lets you answer "why did it
never trade?" after the fact instead of guessing.

## Layout

```
main.py            the loops, snapshot assembly, risk context
config.py          all settings in one frozen dataclass
market_finder.py   Gamma API discovery, filtering, window classification
price_feed.py      pluggable Coinbase/Binance feed, adaptive staleness
trader.py          order placement — paper and live share one path
db.py              SQLite: portfolio, trades, positions, orders, decisions
report.py          console + HTML report, calibration table
dashboard.py       separate read-only web process for a phone
deploy/            systemd units, provisioning script, connectivity preflight

fair_value.py      STUB — entry decision removed
exit_rules.py      STUB — exit decision removed
strategy.py        STUB — legacy momentum path removed
```

## Running it

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
.venv/bin/python main.py
```

It starts in paper mode with a virtual balance, discovers markets, prices
them, logs a decision for every evaluation, and never places an order —
because the stubs always abstain. Write a strategy in `fair_value.py` and it
starts trading.

```bash
.venv/bin/python report.py      # portfolio, calibration, window breakdown
```

## Writing a strategy

Read the docstrings in `fair_value.py` and `exit_rules.py`. They document the
interfaces, the snapshot shape, and the constraints the harness expects you to
honour.

Every number in the "Strategy knobs" block of `config.py` is a placeholder.
`MIN_EDGE_CENTS` in particular is set absurdly high so that nothing looks
tradeable by accident.

---

## Things this cost real effort to learn

Most of the value here is in the failures. In rough order of how much time
each one wasted:

**Your measurement is wrong before your strategy is right.** Three separate
"edges" in the original work turned out to be bugs in how the result was
measured. Each looked convincing. If a backtest shows a profit immediately,
go and attack the backtest.

Specifically, the three were: a history endpoint that silently returned zero
points for older markets and dropped most of the sample; using a candle's
*close* as the price at the candle's *timestamp*, which leaks the future; and
comparing a fresh price against a market quote that was a minute stale, which
manufactures an edge out of nothing.

**A daily loss limit that reads the portfolio once per tick does not hold.**
If several markets are evaluated in one tick and an order goes out partway
through, the rest are judged against a portfolio that no longer exists. Each
order is individually within the limits and collectively past them. See
`Bot._commit_to_context`.

**Money in unfilled resting orders is money at risk.** It is not in the
positions table yet, so it is easy to leave out of the exposure calculation.
Leave it out and your limits are wrong by however much is resting.

**Position caps interact with exchange minimums in a way that ends runs
silently.** Polymarket rejects orders under $1. If your cap is 1% of bankroll,
then below a $100 bankroll every order is refused and the bot stops trading
without ever reaching zero. That floor, not zero, is the end of a run.

**Run a second strategy in shadow, not live.** An exit rule stacked on an
entry rule means you cannot attribute results to either. This harness logs the
exit decision *before* checking whether exits are enabled, so shadow mode
costs nothing in data — and scores better, because the position actually
resolves instead of relying on an estimate.

**One global staleness allowance is a trap across several assets.** Tune it on
your most liquid asset and it will silently reject your quietest one almost
always — which looks like "no opportunities there" rather than "filtered out".

**Check which market family you are pricing.** A "will X be above 64,200"
market and a "will X close up" market read almost identically and need
completely different valuation. Pricing one as the other produced an apparent
mispricing of 91 percentage points, which looked like the trade of the year.

**Small samples lie, confidently.** Verdicts here flipped from statistically
significant to not on the strength of two additional data points. Work out the
sample size your effect needs *before* you start reading results.

---

## Safety

- `DRY_RUN = True` by default. Live mode prints a loud warning at startup and
  refuses to start without a key.
- **No wallet key is in this repository**, and none is needed for paper mode.
  `.env.example` contains placeholders only.
- The dashboard is HTTP Basic Auth over plain HTTP. It is intended to be
  reachable over a private network only — do not expose it to the internet.
  Its password lives in an environment file outside the repo, never in a unit
  file, because unit files are world-readable.
- `deploy/setup.sh` refuses to build a second install alongside an existing
  database, which would silently fork a running experiment.

## Licence

MIT — see `LICENSE`. No warranty. This is research tooling for paper trading;
if you point it at real money that is entirely your own decision.
