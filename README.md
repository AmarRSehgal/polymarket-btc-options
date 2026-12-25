# Polymarket BTC 5-Minute Binary Options Edge Finder

Live edge detection for Polymarket's BTC 5-minute Up/Down markets using Black-Scholes binary option pricing against a real-time Binance volatility estimate.

> **Finding (2026-09-01): the model has no edge. Returns are a function of how
> fresh the BTC feed is, and nothing else that can be measured here.**
> Over 230 settled windows and 460,266 real fills:
>
> 1. The market's own price predicts the settlement **better than the model**
>    (Brier 0.1549 vs 0.1557, and better on log-loss and calibration too). That
>    test assumes no costs at all, so nothing downstream of it can rescue the
>    strategy.
> 2. Post-cost ROI is a smooth, monotonic function of BTC feed lag, and
>    **break-even is about 5 seconds of staleness** -- against a tool whose own
>    decision cadence is ~3.5-4s. A permutation test puts the freshness gradient
>    at 8.6 sd and the profit level at 3.3 sd, so the honest summary is "latency
>    pays, this model does not."
> 3. In the last 30 seconds the model wins **4.4%** of its trades. The
>    no-trades-in-last-30s rule is the most protective line in the file.
> 4. The biggest single improvement available was not in the model at all: using
>    a 60-second TWAP for the strike instead of a spot print took settlement
>    reconstruction from 90.9% to **98.3%** accurate.
>
> See [Does the edge exist?](#does-the-edge-exist) before trusting any number
> this tool prints. It remains a simulator and places no real orders.

## Paper A/B: taker against makers (running since 2026-09-25; phase 3 since 2026-11-04)

**Phase 3 from 2026-11-04.** Restarted from flat on a new machine; its first session (2026-11-03, on the old machine) was discarded, not scored. Every maker arm, ladders included, quotes normally, goes reduce-only once its position could not be unwound in time (5x the time to trade it at 10% of volume), and rests what is left at the touch to close only in a final window. Phase 1 (2026-09-25..10-29, no aggro close) and phase 2 (2026-10-30..11-02, aggro close at all times, stopped on its kill criteria) are archived with their raw records and final reports in `archive/`; each README says what happened and how to re-score it. Each report gives every maker arm's break-even maker rebate in bps of notional.


The finding above is about *taking*. Resting orders pay no fee here
(`takerOnly`), and the one thing that measurably pays is BTC freshness -- so the
next question is whether quoting, rather than taking, turns that into money.
`paper_ab.py` runs four arms in one process over the same windows:

| arm | trades by | fair value |
|---|---|---|
| `taker_v1` | `main.py`'s EdgeFinder + Simulator, unchanged (REST poll, buys the ask) | N(d2) |
| `maker_mid` | resting quotes | Polymarket mid -- no outside information, the control for the lead |
| `maker_model` | resting quotes | N(d2) |
| `maker_anchored` | resting quotes | the mid moved by the spot-implied change since its recent average (logit space) |

Every maker reads BTC as a spread-weighted Binance + OKX mid; the taker keeps the Binance
feed it was written against. Makers are scored from 2026-09-25, when they moved to the
composite (earlier Binance-only maker windows are not counted).
The composite (`fairvalue.CompositeSpot`) weights each venue by 1/spread^2 on an EW
spread, floored at 0.5bp so OKX's $0.10 tick against Binance's $0.01 does not by
itself cost OKX its weight; a venue quiet for 2s drops out, and a >50bp
disagreement pulls quotes rather than guessing which venue is wrong.

**Latency ladder (since 2026-09-28).** Each maker also runs at five paper order
latencies -- 0, 100, 200, 300 and 400ms (`maker_<kind>_<ms>ms`) -- all re-quoting every
50ms so the rungs differ in nothing but latency; the originals keep their 200ms step.
`ab_report.py` publishes the curve (`latency_curve`): PnL and 5s markout per rung. If
the 0ms rung loses too, the strategy fails on its own merits; the gap between 0ms and
400ms is what speed is worth. Data still arrives at the laptop's own delay.

The makers share one market websocket (`clob_ws.py`), one Binance best
bid/offer stream, and one book, and differ only in fair value (`fairvalue.py`).
Quotes come from an edge curve in cents (`maker.py`): base + one sigma of the
probability's 5s move + a skew against inventory, improving the touch by at
most one tick, never crossing, pulled 60s before the close (where the TWAP
starts and the model is blind) and held to Polymarket's own settlement.

Fills are pessimistic (`paper_venue.py`): back of the queue at the order's own
price, 0.4s to go live and to cancel, only a real print can fill, maker rebates
ignored. Up and Down prints are both used, mapped to Up terms.

Scoring is `ab_report.py`: per-window PnL for every arm over the same settled
windows (sitting out counts as zero), bootstrap intervals over windows, paired
differences against `taker_v1`, 5/30/60s markouts, edge at fill.

**Kill criteria, fixed before the first fill:** no verdict before 200 settled
windows; a maker whose mean PnL per window is below zero at 95% after that is
stopped; a negative mean 5s markout after 500 fills means it is being picked
off, and it is stopped.

Schedule: `com.amar.polymarket_btc_paper_session` fires every 10 minutes and
`session.py` gives the runner 6 hours a day of **awake** time (`SESSION_HOURS`
overrides), counted on the monotonic clock, which stops while the lid is closed.
Closing the laptop mid-session is safe: on wake (`sleepwatch.py`) every resting
paper order is voided as a cancel-on-disconnect, no fill can come from prints
made while asleep, markouts whose horizon fell inside the gap are dropped, vol
is re-warmed rather than reading the gap as one huge return, and the taker is
held off until its own Binance feed is live again. Positions are kept and held
to settlement. When the day's budget is spent, `publish_ab.sh` scores and pushes
`predictions/pm_btc_paper.json`; a day cut short by the lid is published the
next time the controller starts. Logs in `logs/paper_ab.log` and
`logs/session.log`, data in `paper_data/`.

## Book skew (added 2026-12-24)

Does the shape of the order book say which way the next few seconds lean? Two books are
read, at several depths (`skew.py`):

- **the forecast's book**, Binance BTCUSDT, 20 levels a side every 100ms. BTC moves first,
  so a lopsided book there means the price the model is fed is about to be stale.
- **the instrument's book**, the Polymarket Up token, where a maker's adverse selection
  comes from.

Two standard measures per book: **imbalance** over the best k levels,
`(bids - asks) / (bids + asks)`, and the **microprice**, the mid pulled toward the
thinner side.

It enters the experiment three ways, so the effect is measured, not assumed:

1. **Recorded.** Every second both books' skew goes to `paper_data/skew.jsonl`, and every
   maker fill carries the skew at the moment it filled. `research/skew_eval.py` fits each
   feature's slope on the first half of a recording and scores it on the second half.
2. **Reported.** `ab_report.py` publishes `skew_markouts`: the 5-second markout of every
   maker fill, split by whether the book leaned with the fill or against it.
3. **Traded, on paper.** Four arms, each changing one thing in an existing arm and
   compared with that arm as well as with the taker:

| arm | changes | in |
|---|---|---|
| `maker_micro` | quotes around the Polymarket microprice (top 3 levels), not the mid | `maker_mid` |
| `maker_anchored_pmskew` | fair value moves by microprice minus mid | `maker_anchored` |
| `maker_anchored_spotskew` | BTC is moved by `SPOT_BETA_BPS` x Binance top-20 imbalance before pricing | `maker_anchored` |
| `maker_anchored_skew` | both tilts | `maker_anchored` |

**Sensitivity is a dial, and it is tuned for the 10-second markout.** Each tilt is a
multiple of a base setting. For the Polymarket book the base is microprice minus mid
(no fitted parameter); for the Binance book it is `spot_beta_bps` x imbalance. The two
single tilts also run at 0.5x and 2x (`..._x0.5`, `..._x2`), a ladder like the latency
one, and `ab_report.py` publishes `skew_sensitivity`: fills, PnL per window and the
5/10/30/60-second markouts on every rung.

Everything adjustable is in `skew_config.json`:

| key | meaning |
|---|---|
| `target_horizon_s` | the markout horizon the tilts are tuned for (10) |
| `spot_beta_bps` | expected BTC move over that horizon, in bps per unit of Binance imbalance. 0 = off |
| `sensitivities` | the ladder's multiples |
| `spot_depth`, `pm_depth` | book levels behind each measure |
| `calibrated` | where `spot_beta_bps` came from |

Change `spot_beta_bps` only between phases: an arm whose coefficient moves while it
trades cannot be scored.

    python3 skew.py --minutes 25 --out research/data/skew_spot.jsonl   # record the Binance book
    python3 research/skew_eval.py research/data/skew_spot.jsonl        # what it predicted
    python3 research/skew_eval.py paper_data/skew.jsonl                # both books, from the live session

The evaluator ends with the tuning view: the dial set at the 10-second fit, and at
fractions and multiples of it, scored out of sample at 1, 5, 10, 30 and 60 seconds, with
each horizon's own best fit underneath. A dial tuned for 10s over-reacts at 1s if the
effect builds slowly and under-reacts if it is all in the first second.

### First calibration (2026-12-24, 25 minutes of the Binance book)

Slope of the next move on top-20 imbalance, fitted on the first half and scored on the
second:

| horizon | bps per unit of imbalance | t | out-of-sample R2 | sign called |
|---|---|---|---|---|
| 1s | 0.295 | 8.1 | 7.1% | 78.9% |
| 5s | 0.520 | 2.7 | 5.3% | 62.9% |
| 10s | 0.296 | 0.8 | 1.3% | 57.4% |
| 30s | -0.166 | -0.2 | -1.1% | |
| 60s | -0.022 | 0.0 | 0.0% | |

The lean is real for about five seconds and gone by thirty. `spot_beta_bps` is set to
0.30: the 10-second fit, which is also the 1-second fit, so the dial tuned for the target
horizon does not over-react at the short end. At 10 seconds alone it cannot be told from
zero; the 1-second evidence is what supports it. Doubling the dial is better at 5s and
30s and much worse at 1s, which is why the ladder runs 0.5x and 2x and does not guess.
Twenty-five minutes is one morning: re-fit from `paper_data/skew.jsonl` after a week.

On an at-the-money window with 150 seconds left, 0.30 bps at an imbalance of 0.6 moves
the fair value by about 0.7 cents, against a one-cent tick.

## How It Works

Every 5 minutes, Polymarket creates a new binary market: "Will BTC be higher or lower than the opening price at window close?" The Up token pays $1 if BTC finishes above the opening price, $0 otherwise. Down is the inverse.

**The markets still exist and deterministic slug discovery still works** --
`btc-updown-5m-{unix_ts}` with `ts % 300 == 0` resolves against the Gamma API,
verified live 2026-09-01. Two things about them changed since this tool was
written, and both matter:

1. **Settlement is now a 60-second trailing TWAP**, not a point-in-time print.
   Markets carry `cryptoMarketConfig: {"id": "btc-5m-twap-60", "twapEnabled":
   true, "twapLookbackSeconds": 60}` and resolve off Chainlink's
   `btc-usd-twap-60s` stream. Markets from June 2026 have no such config, so
   this is new. Averaging the final minute cuts the variance of the settlement
   value, which makes the outcome *more* determined late in the window than a
   point-in-time model assumes.
2. **Taker fees are live**: `feeSchedule {"rate": 0.07, "exponent": 1,
   "takerOnly": true}`, charged as `shares * 0.07 * p * (1-p)` -- up to
   **1.75c/share** at the money, against a book that quotes a **1c** spread.
   The fee is 3.5x the half-spread and is the dominant cost of taking.

The market question text also no longer contains the strike (it is now just
"Bitcoin Up or Down - September 1, 2:55AM-3:00AM ET"), so the original
`$`-regex strike parse returned 0.0 on every market.

This tool prices these contracts independently using the Black-Scholes formula for cash-or-nothing binary options:

```
P(Up) = N(d2)

where d2 = [ln(S/K) + (r - sigma^2/2) * T] / (sigma * sqrt(T))

S = current BTC price (Binance spot)
K = strike price (BTC price at window open)
T = time remaining in window (in years)
sigma = annualized volatility (EWMA from Binance trades)
r = 0 (negligible over 5 minutes)
```

It then compares the model's fair value against Polymarket's live ask prices and simulates buying any contract priced below fair value, tracking P&L as each window resolves.

## Architecture

```
Binance BTCUSDT ──> feed.py ──> vol.py (EWMA vol) ──> pricer.py (N(d2))
                                                            |
Polymarket API  ──> polymarket.py (market discovery) ───────┤
                                                            v
                                                     simulator.py (P&L)
                                                            |
                                                     main.py (Rich display)
```

| File | Purpose |
|------|---------|
| `feed.py` | Binance BTCUSDT spot aggTrade websocket stream |
| `vol.py` | EWMA volatility estimator from 1-minute log returns |
| `pricer.py` | Black-Scholes binary option pricing (N(d2)) |
| `polymarket.py` | Market discovery via deterministic slug, batched book fetch, strike, settlement |
| `simulator.py` | Position tracking, resolution, bankroll management |
| `main.py` | CLI entry point with Rich live terminal display |
| `research/backtest.py` | Backtest over settled windows using real fills, with a lag ladder and a permutation null. **The one that matters.** |
| `research/voldiag.py` | Scale/shape diagnostics for the vol estimator |
| `research/collect.py` | Record live books to JSONL |
| `research/evaluate.py` | Grade a recording under a cost ladder |
| `generate_web_monitor.py` | Daily monitor payload for the portfolio site |
| `run_daily.sh` + `com.amar.polymarket_btc.plist` | launchd job that regenerates it |
| `test_pricing.py` | Unit tests (24) |
| `test_web_monitor.py` | Payload validator tests (14) |

## Usage

```bash
pip install -r requirements.txt

python main.py
```

### Options

```
--bankroll FLOAT        Starting bankroll in dollars (default: 100)
--max-per-market FLOAT  Max exposure per 5-min window (default: 5)
--max-loss FLOAT        Stop-loss per window in dollars (default: 2)
--bar-interval FLOAT    Vol bar interval in seconds (default: 60)
--ewma-halflife INT     EWMA half-life in bars (default: 30)
--debug                 Enable debug logging
```

### Examples

```bash
python main.py                                     # defaults
python main.py --bankroll 500 --max-per-market 10  # bigger size
python main.py --max-loss 1                        # tighter stop
python main.py --bar-interval 30 --ewma-halflife 15  # more responsive vol
```

## Simulator Behavior

The simulator polls Polymarket every 3 seconds. On each poll:

1. Fetches both order books in a single batched `POST /books` call, so the Up and Down quotes share one timestamp
2. Computes model fair value for Up and Down using current BTC price, a 60-second TWAP strike, time remaining, and EWMA vol
3. If the market ask for either side is below the model's fair value **net of the taker fee**, buys a contract at the ask
4. Continues buying each poll until the per-window exposure cap ($5) or stop-loss ($2) is hit

When a 5-minute window closes, positions are resolved against Polymarket's own settlement.

### Three things that surprise you on a first run

- **It will not trade for the first ~30 minutes.** The simulator refuses to
  trade while the EWMA is still the hardcoded 50% placeholder, and the default
  `--ewma-halflife 30` over 60-second bars means 30 bars, so a 15-minute run
  displays a live model and never places a single simulated trade. That is
  correct behaviour, not a hang. `--bar-interval 15 --ewma-halflife 10` warms
  in ~2.5 minutes if you just want to watch it work.
- **Settlement lags the close by four to nine minutes.** Gamma does not flag a
  window `closed` when it ends -- measured 2026-09-01, a window 213s past its
  close was still open while one 513s past was resolved. So one to two windows'
  worth of positions are always outstanding, which is why the portfolio cap
  below exists and why `Open positions` routinely shows more than the
  per-window limit.
- **Ctrl-C takes a few seconds.** REST calls run on worker threads via
  `asyncio.to_thread`, and cancelling the task does not interrupt a request
  already in flight, so shutdown waits out the 5s HTTP timeout in the worst
  case. It is exiting, not hung.

### Risk Controls

- **Exposure cap**: Max $5 total outlay per 5-minute window (configurable)
- **Portfolio cap**: Max $15 open across *all* unsettled windows. The per-window
  cap is not a portfolio cap -- a window holds its positions until Gamma reports
  it settled, and that lags the close by four to nine minutes, so two or three
  windows are routinely open at once. A live 36-minute run held **$14.57**
  against a headline "$5 per market" limit.
- **Stop-loss**: Max $2 realized loss per window before halting trades (configurable)
- **No late trades**: No new positions in the last 30 seconds of a window. [This rule is load-bearing](#should-it-trade-the-last-30-seconds) -- the model loses badly there.
- **No longshots**: Rejects trades where the model probability is below 20% (fat tails; N(d2) is least reliable in the wings)
- **No trading on the default vol**: refuses to trade until the EWMA has warmed
  up, so it never trades on the hardcoded 50% placeholder. Ablation puts a
  constant 45-60% vol at -3.3% to -4.9% ROI, so this rule is measured, not
  cosmetic.
- **No trading on a fallback strike**: if Binance klines are unreachable the
  display falls back to the first trade price of the window, which is a
  point-in-time price sampled *after* the open -- the worst row in the
  [strike reconstruction table](#the-strike-matters-more-than-anything-in-the-model).
  It is shown, marked, and never traded.
- **Bankroll enforcement**: Cannot trade beyond available bankroll

### Simulation only, by construction

There is no order placement path in this repo and no way to add one by
accident. Placing a Polymarket order requires an EIP-712 signature from a
funded wallet plus L2 API credentials; the repo contains no private key, no
signing code, no wallet library and no credential handling of any kind. Every
outbound call is a public read -- the single `POST` in the codebase is
`CLOB /books`, which is a batched book *query*. `simulator.py` moves a number
in memory and nothing else.

## Data Sources

- **Binance**: Spot BTCUSDT aggTrade websocket (`wss://stream.binance.com:9443/ws/btcusdt@aggTrade`). Free, no auth.
- **Polymarket Gamma API**: Market discovery via deterministic slug (`btc-updown-5m-{unix_ts}`). Free, no auth.
- **Polymarket CLOB API**: `POST /books` for live order books. Free, no auth.
- **Polymarket Data API**: `/trades` for historical fills at 1-second resolution (research only). Free, no auth.

## Does the edge exist?

Short answer: no, not a model edge.

### A note on how an earlier version of this answer was wrong

An earlier pass read the market price from the CLOB `/prices-history` endpoint
with `fidelity=1`, believing that to be 1-second resolution, and concluded
"+19.9% ROI comparing both at the same second."

**`fidelity` is in minutes.** The endpoint returns ~5 points per 5-minute window
and every smaller value (`0`, `0.1`, `"10s"`) returns exactly the same 5 points;
there is no sub-minute price history. So that measurement compared a live
Binance price against a market print up to 60 seconds stale, which manufactures
edge out of nothing. Its "+19.9% at 0s lag" reproduces below almost exactly as
the **-30s row -- BTC from the future**. That is the size of the artifact.

`research/backtest.py` now uses `data-api.polymarket.com/trades`, which returns
every fill with a 1-second timestamp (~2,000 fills per window against 5 price
points), and reconstructs a tradeable book from them:

```
BUY  on Up at p    -> someone lifted the Up ask  -> ask_up = p
SELL on Up at p    -> someone hit the Up bid     -> bid_up = p
BUY  on Down at p  -> ask_down = p               -> bid_up = 1 - p
SELL on Down at p  -> bid_down = p               -> ask_up = 1 - p
```

Every price the backtest trades at is one where a real counterparty really
transacted at that second. Over 230 settled windows this gives 460,266 fills and
20,101 observable seconds, with a median implied spread of **1.0c** -- matching
the live book.

### The strike matters more than anything in the model

Before any of that: the model needs a strike, and the market's strike is a
Chainlink `btc-usd-twap-60s` print with no free feed. Which Binance statistic
you substitute dominates everything downstream. Reconstructing settlement over
the 230 windows and checking the implied direction against Polymarket's own
resolution:

| open -> close | all | near-the-money |
|---|---|---|
| point-in-time -> point-in-time | 90.9% | 68.3% |
| point-in-time -> 60s TWAP | 95.2% | 82.9% |
| **60s TWAP -> 60s TWAP** | **98.3%** | **92.7%** |
| 60s TWAP -> point-in-time | 93.0% | 75.6% |

("near-the-money" = the 41 windows whose total move was under $20.) `get_strike()`
used to return a single 1s kline close -- the worst row. It now averages the 60
seconds before the open, matching what the oracle itself averages, which cuts
the basis error by more than half overall and by three quarters in the regime
this tool actually trades. Every number below uses the TWAP strike; on the
point-in-time strike the model's Brier was 0.1617 rather than 0.1557.

A residual basis remains -- Chainlink aggregates several venues, and 1.7% of
windows still resolve against the best Binance-only reconstruction.

### The model is still worse than the price it is trading against

This test needs no cost assumptions at all. If the model predicts the settlement
worse than the market price does, there is nothing to extract and the cost
ladder is moot.

| series | Brier | log-loss | calibration error |
|---|---|---|---|
| **market mid** | **0.1549** | **0.4725** | **0.0201** |
| model (TWAP-aware) | 0.1557 | 0.4777 | 0.0336 |
| model (point-in-time settle) | 0.1590 | 0.4870 | 0.0524 |

With a correct strike and a TWAP-aware settlement the model gets *close* --
0.1557 against 0.1549 -- but it does not get in front, and it is still half
again as badly calibrated. It remains under-confident in the upper middle: it
says 0.65 where reality is 0.71, and 0.75 where reality is 0.80, which points it
at the losing side of correctly-priced markets.

### What is left is feed latency, and break-even is about five seconds

Degrade the BTC feed and watch what happens. Only the Binance price is delayed;
the market prints are always read at the true second, so this isolates freshness.

| BTC feed lag | model Brier | trades | stake | P&L | ROI | win% |
|---|---|---|---|---|---|---|
| **-30s** *(future BTC -- placebo)* | 0.1366 | 11,874 | $6,687 | +$1,222.64 | **+18.3%** | 66.6% |
| -10s *(future BTC -- placebo)* | 0.1486 | 10,362 | $5,890 | +$658.17 | +11.2% | 63.2% |
| 0s | 0.1557 | 9,080 | $5,053 | +$162.96 | +3.2% | 57.4% |
| 5s | 0.1580 | 8,942 | $4,859 | +$2.99 | **+0.1%** | 54.4% |
| 10s | 0.1611 | 9,473 | $4,990 | -$53.16 | -1.1% | 52.1% |
| 15s | 0.1645 | 9,884 | $5,073 | -$92.65 | -1.8% | 50.4% |
| 30s | 0.1763 | 10,697 | $4,953 | -$101.68 | -2.1% | 45.3% |
| 60s | 0.1982 | 11,737 | $4,568 | -$148.39 | -3.2% | 37.7% |

Read the negative-lag rows as a placebo: handing the model BTC from 30 seconds
in the future buys 18.3% ROI, which is what pure direction-knowledge is worth
here. The return is a smooth function of feed freshness with no kink at the
model -- **it is latency, and Black-Scholes plays no part in it.**

**Break-even is about five seconds of staleness.** That is the number that
kills this design. `get_prices()` now takes ~0.4-0.8s and the poll loop sleeps
3s, so the tool's own decision cadence is **~3.5-4s** -- inside break-even, but
with essentially no headroom, before slippage, the 5-share minimum, or the fact
that the model is still the worse forecaster.

### How much of this is noise?

Some of the level; almost none of the gradient. Every trade inside a window
settles on that window's single outcome, so the effective sample size is **230
windows, not 9,080 trades** -- treating trades as independent overstates
significance by more than an order of magnitude. `--permute` shuffles outcomes
across windows, which preserves the trade selection and the prices while
breaking the link to what happened:

```
SIGNIFICANCE (100 outcome permutations; n = 230 windows, NOT the trade count)
  ROI at 0s            real +3.23%   null -9.94% +/- 3.95   -> 3.3 sd
  gradient 0s vs 30s   real +5.28pp  null -18.14pp +/- 2.71 -> 8.6 sd
```

Split-half agrees the level is now reasonably stable (+4.3% on the first 115
windows, +1.6% on the second; on the old point-in-time strike it was +1.2% then
+9.5%). Note the null is not centred on zero -- the model selects different
trades at different lags, so the bias has to be measured rather than assumed,
which is the whole reason for a permutation rather than a t-test.

So a real but small effect at zero lag, and a much stronger freshness gradient.
Read it as: **latency pays; the model does not.** Reproduce with
`python3 research/backtest.py --permute 100`.

### Is it the spread or the fee?

The fee, by a factor of three, and neither is the real problem.

| variant | trades | stake | P&L | ROI | win% |
|---|---|---|---|---|---|
| mid, no fee *(what the original tool displayed)* | 9,579 | $5,061 | +$220.04 | +4.3% | 55.1% |
| ask, no fee *(pay the spread)* | 11,249 | $6,148 | +$274.02 | +4.5% | 57.1% |
| ask + taker fee | 9,080 | $5,053 | +$162.96 | +3.2% | 57.4% |

The book quotes a median **1c** spread, so the half-spread is 0.5c. The taker fee
peaks at **1.75c/share** at the money. Together ~2.25c of true edge is needed at
the money just to break even -- while the model's own calibration error is still
3.4 *cents* on average. The model will keep finding "edge" that is its own error.
Note the spread barely registers (4.3% -> 4.5%, and it *rises* because paying up
changes which trades qualify); it is the fee that takes a third of the return.

`research/evaluate.py` corroborates this from live *recorded books* rather than
reconstructed ones -- real top-of-book with depth, captured by `collect.py`.
Over a 10-window capture (far too small for the ROI to mean anything, so read
only the spread statistics): median book spread **1.0c**, and the model's
disagreement with the midpoint runs a median of **1.8c** and a mean absolute of
**6.4c**. The model is routinely claiming several times the entire cost of
crossing, against a price it cannot out-forecast. That gap is the error, not
the edge.

### Should it trade the last 30 seconds?

**No.** The sibling `polymarket-whale-tracker` repo found sophisticated actors
trading 2-17 seconds before close, which raises the fair question of whether the
no-trades-in-the-last-30s rule excludes the only part of the window that pays.
It does not. It is the single most protective rule in the file:

| remaining | obs | trades | stake | P&L | ROI | win% | Brier (model) | Brier (market) |
|---|---|---|---|---|---|---|---|---|
| **0-30s** | 1,187 | 203 | $11.71 | **-$2.71** | **-23.1%** | **4.4%** | 0.1210 | **0.0338** |
| 30-60s | 1,682 | 189 | $80.64 | +$8.36 | +10.4% | 47.1% | 0.0431 | 0.0405 |
| 60-120s | 3,848 | 1,337 | $909.96 | +$5.04 | +0.6% | 68.4% | 0.0966 | 0.0946 |
| 120-180s | 4,733 | 2,382 | $1,471.02 | +$10.98 | +0.7% | 62.2% | 0.1347 | 0.1339 |
| 180-240s | 4,601 | 2,683 | $1,474.91 | +$57.09 | +3.9% | 57.1% | 0.1669 | 0.1669 |
| 240-300s | 4,050 | 2,286 | $1,104.79 | +$84.21 | +7.6% | 52.0% | 0.2221 | 0.2241 |

In the final 30 seconds this model wins **4.4% of its trades**. The reason is
structural, not bad luck: by then the 60-second TWAP is more than half realised,
so the settlement value is largely already determined and the market price is
close to a fact (Brier **0.034**, versus 0.155 over the window as a whole). The
model cannot observe the running average -- `twap_effective_seconds` explicitly
assumes none of it is realised -- so it is guessing against a price that is
nearly right, and disagreement with a nearly-right price is simply being wrong.

Note the profile runs the other way from intuition: the model does best with
**240-300s** left (+7.6%), when the market itself is most uncertain and the TWAP
has not started, and deteriorates monotonically into the close.

The late actors the whale-tracker found are trading **on the settlement value
itself** -- a faster BTC feed and, most likely, the Chainlink TWAP stream as it
accumulates. That is a different edge that this model does not have. Lifting the
30s rule would not capture it; it would hand them $1 per contract.

(Caveat on sample: the book goes one-sided near the close -- only 6% of
final-30s seconds show fills on both sides, against ~35% mid-window -- so the
203 trades in that bucket are thin. The mechanism and the Brier gap are the
load-bearing evidence, not the ROI point estimate.)

### Why this tool cannot capture the latency edge it found

- `orderMinSize` is **5 shares**, which at 0.50 is $2.50 -- half the entire $5
  per-window exposure cap. The simulator's one-share-at-a-time granularity is
  not executable.
- The poll loop is REST-and-sleep at ~3.5-4s, against a break-even of ~5s of
  staleness. There is essentially no headroom, and the whole prize inside it is
  ~3 points of ROI on a model that is still the *worse* forecaster.
- No book depth is modelled; the simulator lifts the best ask at unlimited size.

Capturing this properly would mean a websocket book feed, a colocated BTC feed,
the Chainlink TWAP stream, and quoting rather than taking -- a different program,
competing with participants who are already doing it well.

## Known Limitations

- **Strike is still a proxy.** `get_strike()` now returns a 60s TWAP of Binance
  spot rather than a single print, which reconstructs Polymarket's settlement
  98.3% of the time (92.7% near the money). The remaining 1.7% is real basis:
  Chainlink aggregates several venues and we only see Binance.
- **The settlement model is approximate.** `twap_effective_seconds()` uses
  `T_eff = (time until averaging starts) + L/3`. Once inside the averaging
  window this ignores the already-realised part of the average, which we cannot
  observe without the Chainlink stream. It improves calibration (0.0524 ->
  0.0336) but does not fix it, and it is why the model is hopeless in the last
  30 seconds.
- **Fat tails.** See the vol section below: standardised 5-minute returns carry
  kurtosis far above 3, so Black-Scholes is the wrong distribution and the 20%
  probability floor is a crude patch on it.
- **Maker rebates ignored.** `feeSchedule.rebateRate` is 0.2 and `takerOnly` is
  true, so quoting rather than taking avoids the fee entirely. That is a
  different and probably better strategy, and this tool does not model it.
- **Backtest fill realism.** The reconstruction takes the most aggressive quote
  implied by the fills in each second. Where several fills land in one second at
  different prices, that is optimistic by up to a tick.
- **One sample, one regime.** The backtest covers 230 settled windows -- about
  19 contiguous hours, at a realised vol of ~31% annualised. Nothing here says
  how any of it behaves in a different vol regime, and the permutation test
  bounds sampling noise within this sample only, not regime risk. Re-pull with
  `--refresh` before trusting a number that is more than a day old.
- **No live forward test.** Every result is a backtest or a short observational
  run. The tool has never been left running long enough, on the shipped
  settings, to produce a statistically meaningful live track record -- and at
  30 bars of warm-up plus a 4-9 minute settlement lag, that would take days.

## Volatility Estimator

The vol estimator (`vol.py`) uses an exponentially weighted moving average of squared log returns:

- Aggregates trades into 1-minute bars (configurable)
- Computes log returns between consecutive bar closes
- Maintains EWMA variance with configurable half-life (default: 30 bars)
- Annualizes: `sigma_annual = sigma_bar * sqrt(bars_per_year)`
- Blends from a 50% default toward the estimate over the first 30 bars
- Includes regime shift detection (flags when a return exceeds 3x the current vol estimate)

### Is a 1-minute EWMA appropriate for a 5-minute horizon?

Mostly yes on scale, badly no on shape. `research/voldiag.py --days 14` takes the
estimate at each window open and standardises the realised 5-minute return by it
(4,025 windows):

| statistic | measured | normal |
|---|---|---|
| std(z) | 1.112 | 1.000 |
| mean abs(z) | 0.797 | 0.798 |
| kurtosis(z) | **8.88** | 3.00 |
| P(abs(z) > 2) | 6.48% | 4.55% |
| P(abs(z) > 3) | **1.94%** | 0.27% |
| P(abs(z) > 4) | **0.80%** | 0.006% |

The level is roughly right -- an 11% over-estimate -- so scaling a 1-minute
estimate to 5 minutes is not the problem. The *shape* is: the body of the
distribution is too wide (median predicted 1-sigma move $84 against a median
realised move of $47) while the tails run 7x to 100x fatter than modelled. A
Gaussian binary built on it is under-confident in the middle and over-confident
in the wings, which is exactly the calibration error measured above. (Kurtosis is
dominated by a handful of prints and is not stable across samples -- an earlier
14-day window read 29.2. Its instability is itself the point.)

### Does the EWMA earn its keep?

Yes, and this is the one place the machinery is *not* wasted -- worth stating
plainly, because it would be easy to over-read the rest of this README as
"nothing in the model matters." Ablating the estimator to a fixed number
(`--constant-vol`), everything else held identical:

| sigma source | Brier | trades | ROI | win% |
|---|---|---|---|---|
| **EWMA, half-life 30 (shipped)** | **0.1557** | 9,080 | **+3.2%** | 57.4% |
| constant 15% | 0.1639 | 14,609 | +0.8% | 78.7% |
| constant 20% | 0.1595 | 13,538 | +1.1% | 76.7% |
| constant 31% *(the sample's own realised vol -- hindsight)* | 0.1581 | 9,956 | +0.6% | 60.4% |
| constant 45% | 0.1631 | 9,679 | -3.3% | 36.9% |
| constant 60% | 0.1703 | 10,440 | -4.9% | 27.5% |

The EWMA beats every constant, including one chosen with hindsight to equal the
sample's realised vol. And the code's own 50% warm-up placeholder sits between
the 45% and 60% rows -- both firmly negative, which is why the simulator refuses
to trade before the estimator has warmed up. Half-life is not a sensitive knob:
30 and 60 are indistinguishable (Brier 0.1557 vs 0.1555), 5 and 10 are slightly
worse.

**But it is not the binding constraint.** Even the best sigma here leaves the
model behind the market price on Brier. The estimator is doing real work; it is
just not enough work to overcome a better-informed counterparty and a 1.75c fee,
and the only thing that actually pays is seeing BTC before the quote moves.

## Published monitor

A launchd job re-runs this repo's own measurement every morning at 07:45 local
and writes `web/btc_monitor.json` for the portfolio site.

**It publishes an observation, not picks.** Since the measured verdict is that
there is no edge, a ranked "opportunities" feed would be publishing noise. What
goes out instead is the scorecard itself, recomputed daily on the last ~24h of
settled windows: model Brier vs market Brier, the latency curve with its
future-BTC placebo rung, and the interpolated break-even lag. If the verdict
ever flips, that is where it shows up first.

```bash
python3 generate_web_monitor.py --output web/btc_monitor.json
python3 generate_web_monitor.py --validate web/btc_monitor.json
python3 generate_web_monitor.py --status --fail-if-stale --output web/btc_monitor.json

~/personal/automation/install_job.sh ~/personal/polymarket-btc-options com.amar.polymarket_btc
launchctl kickstart -p gui/$(id -u)/com.amar.polymarket_btc      # run it now
```

`track_record` is always `null`, and the validator enforces it: the website's
`predictions/README.md` house rule is that a page may quote a model's skill only
if that skill is real, and a 3-sigma ROI from a model the market out-forecasts
is not. The validator also refuses a negative-lag row that is not flagged
`placebo` -- unflagged, future-BTC lookahead would render as the best number on
the page.

### On the cross-source board

This feed is registered in `~/personal/opportunities/sources.py` as
`polymarket_btc`, and renders as a **section with status `empty`** -- the
board's own "scan ran and found nothing that cleared the bar", which is the
literally correct description of a scanner whose measured edge is noise. Its
caveat carries the live scorecard, so the board states why it is empty rather
than just showing nothing.

The normalizer is gated on the payload's own `model_beats_market`, not on a
hardcoded empty list. So on the day the model actually starts out-forecasting
the market, the section begins reporting by itself with no code change.

The job does **not** git-push the site. It writes into this repo and, if
`POLYMARKET_WEB_DEST` is set, mirrors the payload into a website checkout;
committing stays a human step. Mechanism and gotchas:
`~/personal/automation/LAUNCHD.md`.

## Testing

```bash
env -u PYTHONPATH /opt/local/bin/python3.13 -m pytest                  # 89 tests
```

## Research tooling

```bash
# Backtest over settled windows using real fills -- this is the one that matters.
# The first run pulls and caches; later runs read the cache.
python3 research/backtest.py --windows 300
python3 research/backtest.py --lag 15        # degrade the BTC feed
python3 research/backtest.py --lag -30       # placebo: BTC from the future
python3 research/backtest.py --permute 100   # significance vs an outcome-shuffle null

# Vol estimator scale and shape diagnostics
python3 research/voldiag.py --days 14

# Ablate the vol estimator to a fixed number
python3 research/backtest.py --constant-vol 0.31

# Record live books, then grade them under a cost ladder
python3 research/collect.py --minutes 30 --out research/data/run.jsonl
python3 research/evaluate.py research/data/run.jsonl

# Offline studies of the session's own records (paper_data/ by default)
python3 research/placement_study.py          # fill by queue ahead, markout by size behind, wall persistence
python3 research/skew_refit.py               # skew coefficients, fitted vs in use, with standard errors
python3 research/tape_flow.py                # tape order-flow imbalance vs the next mid move
python3 research/fill_markouts.py [dir] [arm]  # paper fills' markouts by time to expiry, price, tactic
```

## Offline studies, first read (2026-12-25)

Two sessions of book and tape: 121 windows, 7.7 hours of two-sided book, 1.3 six-hour sessions.
Every interval resamples 5-minute windows. That measures noise inside these two sessions and
nothing about day-to-day change, so none of this is settled before five sessions (about 2026-12-29).

**Placement** (`placement_study.py`; a 5-share order joining the back of the touch every second,
followed under `paper_venue`'s rules, so fill rates are a lower bound):

| queue ahead (shares) | order-seconds | filled within 30s | 95% CI |
|---|---|---|---|
| all | 41,058 | 86.3% | 85.4 to 87.0 |
| under 566 | 13,686 | 90.6% | 89.9 to 91.3 |
| 566 to 1,613 | 13,686 | 85.7% | 84.6 to 86.7 |
| over 1,613 | 13,686 | 82.6% | 81.4 to 83.7 |

| size within 3c behind | fills | 5s markout | 10s markout (95% CI) | 30s markout |
|---|---|---|---|---|
| all | 35,424 | -1.98c | -1.80c (-1.98 to -1.62) | -1.81c |
| under 3,632 | 11,085 | -2.35c | -2.01c (-2.29 to -1.71) | -1.80c |
| 3,632 to 5,442 | 11,634 | -1.83c | -1.72c (-1.99 to -1.45) | -1.71c |
| over 5,442 | 11,525 | -1.79c | -1.69c (-1.99 to -1.39) | -1.93c |

A longer queue costs eight points of fill probability from the shortest third to the longest. A
touch order that fills is nearly two cents worse than the mid ten seconds later whatever rests
behind it: thin support is 0.3c worse at 10s, and the thirds' intervals overlap, so support is
not yet shown to matter. Walls (a top-5 level at 3x its side's median size; 17,958 onsets) do
not hold: 17.8% are still at half size after 5s, 12.2% after 10s, 6.1% after 30s, 3.3% after 60s,
and under 1% of the ones that go were traded. They are pulled, not eaten. The onset count is
inflated by levels hovering at the 3x threshold.

**Skew re-fit** (`skew_refit.py`; standard errors clustered by window; 1.1 sessions of rows):

| coefficient | horizon | fitted | se | in use | z |
|---|---|---|---|---|---|
| `spot_beta_bps` (Binance top-20 imbalance) | 1s | 0.379 | 0.018 | 0.30 | 4.5 |
| | 5s | 0.631 | 0.035 | 0.30 | 9.5 |
| | 10s | 0.585 | 0.052 | 0.30 | 5.5 |
| | 30s | 0.431 | 0.154 | 0.30 | 0.8 |
| Polymarket microprice minus mid | 1s | 2.389 | 0.121 | 1 | 11.5 |
| | 10s | 2.237 | 0.452 | 1 | 2.7 |
| | 30s | 0.958 | 0.975 | 1 | 0.0 |

Both fits say the tilts in use are about half what these two sessions would pick at 10s, which is
the direction the `_x2` rungs already test. Nothing was changed.

**Tape flow** (`tape_flow.py`): no edge. Trailing 5/10/30s taker-flow imbalance has an
out-of-sample R2 of zero or below at every horizon (|t| under 1.5; about 10,000 test rows), against
2.5% at 1s for the book's top-3 imbalance on the same rows.

**Paper fills** (`fill_markouts.py`, all maker arms, 213,598 fills over 2,898 windows): the last
minute is where fills go wrong, -3.00c at 5s (95% CI -3.67 to -2.35; 16,842 fills) against +0.55c
(+0.39 to +0.70) with over 180s left. `improve` fills make +4.86c at 5s, `rest` fills lose 0.62c
(-0.79 to -0.46). Price band shows nothing. The 10s markout exists only for the 124 windows since
2026-12-24 (-1.96c, CI -2.80 to -1.12), so it cannot be set beside the all-phase 5s and 30s rows.

## Report additions (2026-12-24)

`ab_report.py` now also publishes, per maker arm: `decomposition` (dollars: `spread` = mid at fill
minus price, `adverse` = mid move over the next 5s, `carry` = 5s mid to settlement, `unattributed` =
fills with no mid or markout; the four sum to `pnl`), `inventory` (time-weighted `mean_abs`,
`max_abs`, `time_at_limit`, `settled_abs` shares held into settlement) and `fill_stats` (`per_unit`,
`median_age_s`, `tactics`, `tape_share`). Per comparison: `p_value`, `mde` (smallest difference the
sample could detect at 5%/80%) and `sessions_to_detect`. Top level: `multiple_comparisons`
(34 tests against shared controls, Bonferroni survivors) and `quote_uptime` (last runner process
only, from `status.json`). The report refuses to write when there are no settled windows and
replaces its output atomically. Daily PnL is now summed exactly and rounded once (it was rounded
cumulatively, which drifted by up to 11 cents on a day).

The daily monitor (`generate_web_monitor.py`) had failed since 2026-11-02 for two reasons, both
fixed: `research/*.py` called `api.binance.com` (HTTP 451 from US IPs; now `polymarket.BINANCE_API`,
the mirror the live feed uses) and Polymarket retired Data API v1 (HTTP 410; trades now come from
`/v2/trades`, `condition=` filter, cursor paging, `token_id` field). Errors name the dead upstream.

## Data sources

Free and in use: Binance market-data mirror (REST + websocket, keyless), OKX public websocket,
Polymarket Gamma / CLOB / Data API v2 (keyless). Free, not yet used: Deribit
`public/get_volatility_index_data` (DVOL, keyless, 1-minute bars). Free, needs signup: Polygon RPC
(Alchemy, QuickNode) for on-chain fills.

Paid, switched off (prices from each vendor's own page, checked 2026-12-24):

| source | what it adds | cost | how to enable |
|---|---|---|---|
| Chainlink Data Streams | the settlement feed itself; removes the 1.7% of windows the Binance TWAP proxy gets wrong and makes the last 60s priceable | from $150/month per feed, no free tier; that the BTC TWAP stream is purchasable is unverified | new client behind `PolymarketClient.get_strike` |
| Tardis.dev | tick L2 + trades for Binance, OKX, Coinbase, Deribit and Polymarket (since 2026-05-25): backtests the makers on months of book instead of days of own recording | Solo spot $900/month, $300 minimum order | loader in `research/` |
| PolyOrderbooks / PolymarketData | Polymarket book history only | $19-49/month; $49-360/month | loader in `research/` |
| Block Scholes / Laevitas | short-dated BTC implied vol for sigma | GBP 499/month; $500/month per seat with API | `pricer.binary_call_price` sigma |
| AWS VPS | order latency; the ladder says 0ms vs 400ms is worth about $0.26 per window for `maker_anchored` | c7i.large about $77/month in eu-west-2 (Polymarket's gateway region per its PrivateLink doc; matching location unverified) | run `paper_ab.py` there |
| Kaiko | consolidated L2 | from $2,000/month, quote only | not planned |

## Future work

Each item: what, why, how, done when.

1. **Order placement, agreed plan.** (1) Done: book + tape recorder. (2) First read done
   (`research/placement_study.py`, "Offline studies" above) on 1.3 sessions; re-run it on five or
   more sessions and replace the tables. Done when the support and queue thirds either separate or
   are shown not to at a quarter-tick, across days. Read first Moallemi & Yuan (value of queue
   position), Huang-Lehalle-Rosenbaum (queue-reactive model), Cont-Stoikov-Talreja.
   (3) Two paper arms: support credit (edge discount for size resting behind our price), and never
   step in front of nothing. The first read does not support the credit yet (0.3c, intervals
   overlap). (4) Utility-scored ladder: per level, utility = fill probability x (edge - expected
   post-fill markout); best level per band per side, a switching cost for forfeited queue, joint
   scoring of levels, size by support. Arms change only between phases.
2. **Placement study, gaps the first read exposed.** It follows touch orders only: add orders one
   and two ticks behind (`orders`, loop over `lv[:3]`), which the ladder in 1(4) needs. Walls flicker
   at the 3x threshold: time them with hysteresis (on at 3x, off at 1.5x) in `walls`. Fill
   probability ignores cancellations ahead; bound it from above by crediting the visible shrink at
   the level, and report both. Done when each table has the extra rows with n and CI.
3. **Owner's call: the skew coefficients.** `research/skew_refit.py` puts the 10s fits at 0.585
   bps (se 0.052) against `spot_beta_bps` 0.30, and 2.24 (se 0.45) against the microprice tilt's 1,
   on 1.1 sessions. Re-run after five sessions; change `skew_config.json` only between phases, and
   only if the fit still excludes the value in use and `skew_eval.py`'s 10s out-of-sample R2 agrees.
4. **Markout horizons on one sample.** The 10s markout is recorded only since 2026-12-24, so
   `research/fill_markouts.py` compares it with 5s and 30s over different windows. Add a flag that
   keeps only fills carrying every horizon. Done when the three horizons share n.
5. **Why the last minute loses 3c a fill.** `fill_markouts.py` shows fills with under 60s left at
   -3.00c (5s). Split them by unwind/close tactic and by position sign from `fills.jsonl` to tell
   forced closing from adverse selection. Done when the table says which.
6. **Recorder limit at extreme prices (known, not fixed).** `clob_ws.to_cents` keys levels in
   integer cents; below 4% / above 96% the venue ticks in tenths of a cent, so levels collapse and a
   bid can show at price 0 (seen in `skew.jsonl`). Fix by keying in tenths of a cent in `UpBook`
   and the recorder; it changes the recorded row format, so do it at a phase boundary. Done when no
   recorded level is 0 or 100. The offline studies skip prices outside 5..95 until then.
7. **Research modules planned, not built** (offline, free data): spread and depth by price and
   time to expiry from `skew.jsonl` (the one-sided-book share cannot come from it: the recorder
   writes only two-sided seconds, so that needs item 8's recorder change); Deribit DVOL vs the EWMA
   as a forecast of the next five minutes' realised vol. Each is done when it prints a table with
   sample size, baseline and t-stat or CI, whatever the answer.
8. **Not measured: loop latency, true fill rate, one-sided seconds.** Only `loop_lag_max_s` of the
   last 30s is kept, placed orders are not logged, and no row is written while the book is
   one-sided. Needs a new recorder file (orders placed/cancelled, per-tick lag, book state) in
   `paper_ab.py` at a phase boundary.
9. **Cross-venue lead-lag and counterparty study.** Record Binance / OKX / Coinbase ticks to
   measure which leads; classify the wallets on the other side of paper fills from Data API v2
   `proxy_wallet`. Not started.
10. **README.** The sections above the A/B still carry the long September narrative; cut to the
   result tables. `~/personal/CLAUDE.md` describes this repo as of the taker only.
11. **Owner's call.** `publish_ab.sh` and `run_daily.sh` exit 0 after a failed run (they notify
   instead), so launchd shows success; the monitor's v2 paging has no unit test yet; the feed
   classes now share one reconnect loop (`feed._stream`), smoke-tested for 50s on live public data
   only.
