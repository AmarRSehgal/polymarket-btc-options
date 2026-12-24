"""Headless paper A/B: the original taker against three passive makers, same windows.

    taker_v1        main.py's EdgeFinder + Simulator, unchanged: REST poll every
                    3s, buy the ask when model > ask + fee. The control.
    maker_mid       rest quotes around the Polymarket mid (no outside information)
    maker_model     rest quotes around N(d2)
    maker_anchored  rest quotes around the mid moved by the spot-implied change

Book-skew arms (from 2026-12-24, skew.py), each against the arm it changes one thing in:

    maker_micro             maker_mid, around the Polymarket microprice instead of the mid
    maker_anchored_pmskew   maker_anchored, tilted by the Polymarket book (microprice - mid)
    maker_anchored_spotskew maker_anchored, with BTC moved by the Binance book's imbalance
    maker_anchored_skew     both tilts

The two single tilts also run at 0.5x and 2x sensitivity (..._x0.5, ..._x2), a ladder
like the latency one: ab_report reads the markouts off each rung.

Every second the two books' skew is written to skew.jsonl, and every fill carries the
skew at the moment it filled, so what skew predicts can be measured for all arms.

Every maker reads BTC as a spread-weighted Binance + OKX mid (CompositeSpot); the
taker keeps the Binance feed it was written against.

All four run in one process over the same windows, so a quiet hour or a feed
outage hits every arm at once. The three makers share one websocket, one book,
one tape and one Binance feed and differ only in fair value. Everything is
appended to paper_data/*.jsonl; ab_report.py turns it into the comparison.

    env -u PYTHONPATH /opt/local/bin/python3.13 paper_ab.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import signal
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path

import requests

from clob_ws import MarketStream, TapeTrade
import os

from fairvalue import Anchor, CompositeSpot, prob_sigma_c
from feed import BinanceBookTicker, BinanceDepth, OkxBBO
from main import EdgeFinder
from maker import UNWIND, MakerParams, close_quote, gate, phase3_mode, phase3_quotes
from paper_venue import PaperVenue
from polymarket import BINANCE_API, WINDOW_SECONDS, PolymarketClient
from pricer import binary_call_price, twap_effective_seconds
from simulator import Simulator
from skew import SENSITIVITIES, SPOT_BETA_BPS, SPOT_DEPTH, PM_DEPTH, features, sorted_levels
from sleepwatch import SleepWatch
from vol import VolEstimator

log = logging.getLogger("paper_ab")

DATA = Path(os.environ.get("PAPER_DATA") or Path(__file__).resolve().parent / "paper_data")
STEP_S = 0.05     # the latency-ladder arms step every tick; the original makers every 4th (0.2s)
MARKOUT_S = (5, 10, 30, 60)    # 10s added 2026-12-24: the horizon the skew tilts are tuned for
LADDER_MS = (0, 100, 200, 300, 400)   # 400ms is the original makers' latency
BOOK_LEVELS = 10    # levels a side written to skew.jsonl each second


def append(name: str, row: dict):
    with open(DATA / name, "a") as f:
        f.write(json.dumps(row, default=float) + "\n")


class LoggingSimulator(Simulator):
    """The original Simulator with every entry written down. Logic untouched.

    `ready` is the harness saying the inputs are live: after the laptop wakes the
    taker's last Binance price can be minutes old until its socket reconnects, and
    trading on it would be a fill no running system could have had.
    """
    ready = staticmethod(lambda: True)

    def try_trade(self, window_ts, side, ask_price, model_price, time_remaining,
                  fee_rate=0.0, vol_ready=True):
        if not self.ready():
            return None
        pos = super().try_trade(window_ts, side, ask_price, model_price, time_remaining,
                                fee_rate, vol_ready)
        if pos is not None:
            append("taker_v1.jsonl", {"t": time.time(), **asdict(pos)})
        return pos


def seed_vol(vol: VolEstimator):
    """Warm the EWMA from REST 1m klines so a restart does not sit out 30 minutes."""
    r = requests.get(f"{BINANCE_API}/api/v3/klines",
                     params={"symbol": "BTCUSDT", "interval": "1m", "limit": 120}, timeout=10)
    r.raise_for_status()
    for k in r.json()[:-1]:
        vol.on_trade(float(k[4]), k[0] / 1000.0 + 30.0)


class MakerArm:
    def __init__(self, name: str, fv_kind: str, params: MakerParams, spot: str = "composite",
                 latency_s: float = 0.4, step_every: int = 4, pm_tilt: float = 0.0,
                 spot_tilt: float = 0.0):
        """pm_tilt and spot_tilt are sensitivities: multiples of the base setting, 0 = off."""
        self.name, self.fv_kind, self.p, self.spot = name, fv_kind, params, spot
        self.pm_tilt, self.spot_tilt = pm_tilt, spot_tilt
        self.ctx_pm: dict = {}
        self.latency_s, self.step_every = latency_s, step_every
        self.venue = PaperVenue(ack_s=latency_s, cancel_s=latency_s)
        self.anchor = Anchor()
        self.gates: Counter = Counter()
        self.window_ts = 0
        self.position = 0.0
        self.fills = 0
        self.mode = "normal"

    def reset(self, window_ts: int):
        self.venue = PaperVenue(ack_s=self.latency_s, cancel_s=self.latency_s)
        self.anchor.reset()
        self.window_ts = window_ts
        self.position = 0.0

    def fair_value(self, now: float, mid_c: float | None, model_p: float | None) -> float | None:
        if self.fv_kind == "mid":
            return mid_c
        if self.fv_kind == "micro":
            return self.ctx_pm.get(f"micro{PM_DEPTH}")
        if model_p is None:
            return None
        if self.fv_kind == "model":
            return model_p * 100.0
        if mid_c is not None:
            self.anchor.update(now, mid_c / 100.0, model_p)
        v = self.anchor.value(model_p)
        if v is None:
            return None
        micro = self.ctx_pm.get(f"micro{PM_DEPTH}")
        tilt = micro - mid_c if self.pm_tilt and micro is not None and mid_c is not None else 0.0
        return v * 100.0 + self.pm_tilt * tilt

    def step(self, now: float, ctx: "Context"):
        book = ctx.stream.book
        self.venue.advance(now, book)
        comp = self.spot == "composite"
        self.ctx_pm = ctx.pm_skew
        model_p = (ctx.model_p_skew.get(self.spot_tilt) if self.spot_tilt
                   else ctx.model_p_comp if comp else ctx.model_p)
        fv = self.fair_value(now, book.mid_c, model_p)
        blocked = gate(now=now, window_ts=self.window_ts, strike_ok=ctx.strike > 0,
                       vol_ready=ctx.vol_ready, fv_c=fv, book_bid=book.best_bid,
                       book_ask=book.best_ask, book_updated=book.updated,
                       binance_updated=ctx.comp_updated if comp else ctx.bbo.updated,
                       uses_binance=True, p=self.p)
        self.gates[blocked or "quoting"] += 1
        remaining = self.window_ts + WINDOW_SECONDS - now
        rate = ctx.vol_rate or ctx.window_volume / max(now - self.window_ts, 1.0)
        self.mode = phase3_mode(self.position, remaining, rate, self.p)
        if blocked:
            # The end-of-window unwind needs only a live two-sided book and an open window.
            if (self.mode == UNWIND and self.position and blocked not in ("book_stale", "book_one_sided")
                    and remaining > 0):
                close = close_quote(self.position, book.best_bid, book.best_ask, fv, self.p)
                if close is not None:
                    self.gates["unwind_" + blocked] += 1
                    ref = fv if fv is not None else book.mid_c
                    self._reconcile(now, (close, None) if self.position < 0 else (None, close), ref)
                    return
            self.venue.cancel_all(now)
            return
        bid, ask = phase3_quotes(fv, ctx.sigma_c_comp if comp else ctx.sigma_c, self.position,
                                 book.best_bid, book.best_ask, self.p, self.mode)
        self.gates["mode_" + self.mode] += 1
        self._reconcile(now, (bid, ask), fv)

    def _reconcile(self, now: float, quotes, fv: float | None):
        for side, q in zip(("buy", "sell"), quotes):
            w = self.venue.working(side)
            if q is None:
                if w:
                    self.venue.cancel(now, w.oid)
                continue
            if w is not None:
                # The unwind must track the whole position, so a size change re-places it too.
                stale = abs(w.price_c - q.price_c) >= self.p.replace_ticks or (
                    self.mode == UNWIND and (1 if side == "buy" else -1) * self.position < 0
                    and abs(w.remaining - q.size) > 1e-9)
                if stale and now - w.sent_t >= self.p.min_order_life_s:
                    self.venue.cancel(now, w.oid)
                continue
            # Every size check counts what is still in flight, cancels included.
            s = 1 if side == "buy" else -1
            if s * self.position + self.venue.pending_size(side) + q.size > self.p.q_max + 1e-9:
                continue
            self.venue.place(now, side, q.price_c, q.size, q.tactic, fv)

    def on_trade(self, tr: TapeTrade, ctx: "Context"):
        for f in self.venue.on_trade(tr):
            s = 1 if f.side == "buy" else -1
            self.position += s * f.size
            self.fills += 1
            row = {"arm": self.name, "window_ts": self.window_ts, "t": f.t, "side": f.side,
                   "price_c": f.price_c, "size": f.size, "tactic": f.tactic,
                   "fv_at_place_c": f.fv_at_place_c, "age_s": f.t - f.placed_t,
                   "mid_c": ctx.stream.book.mid_c, "position": self.position,
                   "remaining_s": self.window_ts + WINDOW_SECONDS - f.t,
                   "btc": ctx.spot_comp if self.spot == "composite" else ctx.bbo.mid, "strike": ctx.strike,
                   "model_p": ctx.model_p_comp if self.spot == "composite" else ctx.model_p,
                   "skew": ctx.skew_row(), "markouts": {}}
            ctx.pending_markouts.append(row)


class Context:
    def __init__(self):
        self.poly = PolymarketClient()
        self.bbo = BinanceBookTicker()
        self.vol = VolEstimator(bar_interval=60.0, ewma_halflife=30)
        self.bbo.on_mid(lambda m, t: self.vol.on_trade(m, t))
        self.okx = OkxBBO()
        self.depth = BinanceDepth()
        self.pm_skew: dict = {}       # features of the Up-token book, in cents
        self.spot_skew: dict = {}     # features of the Binance book
        self.model_p_skew: dict[float, float] = {}   # sensitivity -> model price at the leaned spot
        self.composite = CompositeSpot(("binance", "okx"))
        self.spot_comp = 0.0
        self.comp_updated = 0.0
        self.model_p_comp: float | None = None
        self.sigma_c_comp = 0.0
        self.stream: MarketStream | None = None
        self.market = None
        self.strike = 0.0
        self.model_p: float | None = None
        self.sigma_c = 0.0
        self.pending_markouts: list[dict] = []
        self.window_volume = 0.0      # shares printed this window, both tokens in Up terms
        self.vol_rate = 0.0           # shares per second, averaged over completed windows
        self.pending_settle: set[int] = set()

    @property
    def vol_ready(self) -> bool:
        return self.vol.bar_count >= self.vol.ewma_halflife

    def skew_row(self) -> dict:
        """Both books' skew now, as written to skew.jsonl and onto every fill."""
        pm, sp = self.pm_skew, self.spot_skew
        return {"pm": {k: pm.get(k) for k in ("mid", "imb1", "imb3", "imb5", "micro3")},
                "spot": {k: sp.get(k) for k in ("mid", "imb1", "imb5", "imb20")}}

    def refresh_model(self, now: float):
        book = self.stream.book if self.stream else None
        self.pm_skew = features(sorted_levels(book.bids, True), sorted_levels(book.asks, False),
                                (1, 3, 5)) if book and book.mid_c is not None else {}
        self.spot_skew = features(self.depth.bids, self.depth.asks) if now - self.depth.updated < 1.0 else {}
        c = self.composite.value(now, {"binance": (self.bbo.mid, self.bbo.spread, self.bbo.updated),
                                       "okx": (self.okx.mid, self.okx.spread, self.okx.updated)})
        if c is not None:
            self.spot_comp, self.comp_updated = c, now
        if not (self.market and self.strike > 0 and self.bbo.mid > 0):
            self.model_p = self.model_p_comp = None
            self.model_p_skew = {}
            return
        remaining = self.market.window_ts + WINDOW_SECONDS - now
        t_eff = twap_effective_seconds(max(remaining, 0.0), self.market.twap_lookback)
        sigma = self.vol.annual_vol
        self.model_p = binary_call_price(self.bbo.mid, self.strike, t_eff, sigma)
        self.sigma_c = prob_sigma_c(self.bbo.mid, self.strike, t_eff, sigma, 5.0)
        imb = self.spot_skew.get(f"imb{SPOT_DEPTH}")
        # The same model, fed the BTC price the Binance book says it is leaning toward.
        self.model_p_skew = {} if c is None or imb is None else {
            k: binary_call_price(c * (1.0 + k * SPOT_BETA_BPS * 1e-4 * imb), self.strike, t_eff, sigma)
            for k in SENSITIVITIES}
        if c is None:
            self.model_p_comp = None
        else:
            self.model_p_comp = binary_call_price(c, self.strike, t_eff, sigma)
            self.sigma_c_comp = prob_sigma_c(c, self.strike, t_eff, sigma, 5.0)


class PaperAB:
    def __init__(self):
        DATA.mkdir(exist_ok=True)
        # Phase 3 (from 2026-11-04): quote normally, reduce-only once a position could not be
        # unwound in time, aggro-close the remainder in the last minute (maker.phase3_mode).
        # Phases 1 and 2 are archived under archive/.
        p = MakerParams()
        p.check()
        self.params = p
        self.ctx = Context()
        self.arms = [MakerArm("maker_mid", "mid", p), MakerArm("maker_model", "model", p),
                     MakerArm("maker_anchored", "anchored", p)]
        # Latency ladder: each maker at five order latencies from instant to the original
        # arms' 400ms, all re-quoting every 50ms so the rungs differ only in latency.
        for kind in ("mid", "model", "anchored"):
            for ms in LADDER_MS:
                self.arms.append(MakerArm(f"maker_{kind}_{ms}ms", kind, p, latency_s=ms / 1000, step_every=1))
        self.arms += [MakerArm("maker_micro", "micro", p),
                      MakerArm("maker_anchored_skew", "anchored", p, pm_tilt=1.0, spot_tilt=1.0)]
        for k in SENSITIVITIES:
            tag = "" if k == 1.0 else f"_x{k:g}"
            self.arms += [MakerArm(f"maker_anchored_pmskew{tag}", "anchored", p, pm_tilt=k),
                          MakerArm(f"maker_anchored_spotskew{tag}", "anchored", p, spot_tilt=k)]
        self.taker = EdgeFinder(bar_interval=60.0, ewma_halflife=30, bankroll=100.0,
                                max_per_market=5.0, max_loss_per_window=2.0)
        self.taker.sim = LoggingSimulator(bankroll=100.0, max_exposure_per_market=5.0,
                                          max_loss_per_window=2.0)
        self._taker_last_trade = 0.0
        self.taker.feed.on_trade(lambda t: setattr(self, "_taker_last_trade", time.time()))
        self._resume_at = 0.0
        self.taker.sim.ready = lambda: (time.time() - self._taker_last_trade < 2.0
                                        and time.time() >= self._resume_at)
        self.watch = SleepWatch()
        self.lag_max = 0.0
        self.drops = 0
        self._stop = asyncio.Event()
        self._load_unsettled()

    def _load_unsettled(self):
        """Windows with fills but no settlement row, from before a restart."""
        settled = {r["window_ts"] for r in _read("settlements.jsonl")}
        for name in ("fills.jsonl", "taker_v1.jsonl"):
            for r in _read(name):
                if r["window_ts"] not in settled:
                    self.ctx.pending_settle.add(r["window_ts"])

    def _on_trade(self, tr: TapeTrade):
        self.ctx.window_volume += tr.size
        append("tape.jsonl", {"t": tr.t, "window_ts": self.ctx.market.window_ts if self.ctx.market else None,
                              "side": tr.taker_side, "price_c": tr.price_c, "size": tr.size})
        for arm in self.arms:
            arm.on_trade(tr, self.ctx)

    async def _windows(self):
        ctx = self.ctx
        while not self._stop.is_set():
            wts = ctx.poly.current_window_ts()
            market = None
            for _ in range(30):
                market = await asyncio.to_thread(ctx.poly.get_market, wts)
                if market or self._stop.is_set():
                    break
                await asyncio.sleep(1)
            if market is None:
                log.warning("no market for window %d", wts)
                await asyncio.sleep(max(wts + WINDOW_SECONDS - time.time(), 1))
                continue
            strike = 0.0
            for _ in range(20):
                strike = await asyncio.to_thread(ctx.poly.get_strike, wts,
                                                 market.twap_lookback or 60.0)
                if strike > 0:
                    break
                await asyncio.sleep(1)
            ctx.market, ctx.strike = market, strike
            ctx.stream = MarketStream(market.up_token, market.down_token, self._on_trade)
            if ctx.window_volume > 0:
                w_rate = ctx.window_volume / WINDOW_SECONDS
                ctx.vol_rate = w_rate if not ctx.vol_rate else 0.7 * ctx.vol_rate + 0.3 * w_rate
            ctx.window_volume = 0.0
            for arm in self.arms:
                arm.reset(wts)
            ctx.pending_settle.add(wts)
            append("windows.jsonl", {"window_ts": wts, "strike": strike, "t": time.time(),
                                     "twap_lookback": market.twap_lookback,
                                     "arms": ["taker_v1"] + [a.name for a in self.arms],
                                     "spot": "composite"})
            await ctx.stream.run(until=wts + WINDOW_SECONDS)
            for arm in self.arms:
                arm.venue.cancel_all(time.time())
                if arm.position:
                    log.info("%s holds %+.0f Up into resolution of %d", arm.name, arm.position, wts)

    async def _decide(self):
        ctx = self.ctx
        tick = 0
        while not self._stop.is_set():
            now = time.time()
            slept = self.watch.check()
            if slept:
                self._on_wake(now, slept)
            tick += 1
            if ctx.stream is not None and ctx.market is not None:
                ctx.refresh_model(now)
                for arm in self.arms:
                    if arm.window_ts == ctx.market.window_ts and tick % arm.step_every == 0:
                        arm.step(now, ctx)
                self._markouts(now)
                if tick % 20 == 0 and ctx.pm_skew:            # once a second
                    # The skew summary plus the book itself, ten levels a side, so queue
                    # position and the size behind any price can be studied offline
                    # (with tape.jsonl, which has every print).
                    b = ctx.stream.book
                    append("skew.jsonl", {"t": now, "window_ts": ctx.market.window_ts,
                                          "model_p": ctx.model_p_comp, **ctx.skew_row(),
                                          "bids": sorted_levels(b.bids, True)[:BOOK_LEVELS],
                                          "asks": sorted_levels(b.asks, False)[:BOOK_LEVELS]})
            await asyncio.sleep(STEP_S)

    def _on_wake(self, now: float, slept: float):
        """The laptop was closed. Treat it as a disconnect with cancel-on-disconnect:
        every resting paper order is gone, no fill may come from prints made while
        asleep, and nothing trades again until the feeds and the vol are live.
        Positions are kept and held to settlement, as they would be."""
        for arm in self.arms:
            arm.venue.orders.clear()
            arm.anchor.reset()
        self.ctx.vol = VolEstimator(bar_interval=60.0, ewma_halflife=30)
        self.taker.vol = VolEstimator(bar_interval=60.0, ewma_halflife=30)
        self._resume_at = now + 10.0
        # A bar spanning the gap would read as one enormous return; re-warm instead.
        for v in (self.ctx.vol, self.taker.vol):
            asyncio.get_running_loop().run_in_executor(None, _safe_seed, v)
        append("events.jsonl", {"t": now, "event": "wake", "slept_s": round(slept, 1)})
        log.info("woke after %.0fs asleep: paper orders voided, vol re-warming", slept)

    def _markouts(self, now: float):
        keep = []
        mid = self.ctx.stream.book.mid_c
        for row in self.ctx.pending_markouts:
            for h in MARKOUT_S:
                if str(h) not in row["markouts"] and now >= row["t"] + h:
                    # Only a mid seen at (about) the horizon is a markout; one read
                    # after the laptop slept through it is not.
                    live = (self.ctx.market.window_ts == row["window_ts"] and mid is not None
                            and now - (row["t"] + h) <= 2.0)
                    s = 1 if row["side"] == "buy" else -1
                    row["markouts"][str(h)] = s * (mid - row["price_c"]) if live else None
            if len(row["markouts"]) == len(MARKOUT_S):
                append("fills.jsonl", row)
            else:
                keep.append(row)
        self.ctx.pending_markouts = keep

    async def _settle(self):
        ctx = self.ctx
        while not self._stop.is_set():
            for wts in sorted(ctx.pending_settle):
                if not ctx.poly.can_be_settled(wts):
                    continue
                outcome = await asyncio.to_thread(ctx.poly.get_settled_outcome, wts)
                if outcome:
                    append("settlements.jsonl", {"window_ts": wts, "outcome": outcome,
                                                 "t": time.time()})
                    ctx.pending_settle.discard(wts)
                elif time.time() > wts + 6 * 3600:
                    log.warning("window %d unresolved after 6h; dropping from the poll", wts)
                    ctx.pending_settle.discard(wts)
            await asyncio.sleep(20)

    async def _lag(self):
        """Event-loop stall monitor: a stall is how a websocket falls behind."""
        while not self._stop.is_set():
            t = time.monotonic()
            await asyncio.sleep(0.1)
            lag = time.monotonic() - t - 0.1
            self.lag_max = max(self.lag_max, lag)
            if lag > 1.0:
                log.warning("event loop stalled %.2fs", lag)

    async def _status(self):
        while not self._stop.is_set():
            s = self.ctx.stream
            doc = {"t": time.time(), "window_ts": self.ctx.market.window_ts if self.ctx.market else None,
                   "binance_age_s": time.time() - self.ctx.bbo.updated if self.ctx.bbo.updated else None,
                   "book_age_s": time.time() - s.book.updated if s and s.book.updated else None,
                   "ws_messages": s.messages if s else 0, "ws_drops_this_window": s.drops if s else 0,
                   "loop_lag_max_s": round(self.lag_max, 3), "vol": self.ctx.vol.annual_vol,
                   "vol_ready": self.ctx.vol_ready,
                   "composite": {"weights": self.ctx.composite.weights, "dropped": self.ctx.composite.dropped,
                                 "gaps": self.ctx.composite.gaps,
                                 "okx_age_s": time.time() - self.ctx.okx.updated if self.ctx.okx.updated else None},
                   "taker_v1": {"bankroll": self.taker.sim.bankroll, "trades": self.taker.sim.trade_count,
                                "open": self.taker.sim.open_count},
                   "arms": {a.name: {"fills": a.fills, "position": a.position, "gates": dict(a.gates)}
                            for a in self.arms}}
            tmp = DATA / "status.json.tmp"
            tmp.write_text(json.dumps(doc, indent=1))
            tmp.replace(DATA / "status.json")
            self.lag_max = 0.0
            await asyncio.sleep(30)

    async def run(self):
        await asyncio.to_thread(seed_vol, self.ctx.vol)
        # Seeded like the makers, so a restart or a wake does not leave the taker
        # sitting out 30 minutes the makers trade through (per-window scoring would
        # book that as the taker's zeros).
        await asyncio.to_thread(seed_vol, self.taker.vol)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._stop.set)
        tasks = [asyncio.create_task(c) for c in (
            self.ctx.bbo.run(), self.ctx.okx.run(), self.ctx.depth.run(), self._windows(), self._decide(), self._settle(), self._status(), self._lag(),
            self.taker.feed.run(), self.taker._poll_polymarket(), self.taker._settle_loop())]
        await self._stop.wait()
        log.info("stopping")
        for row in self.ctx.pending_markouts:
            append("fills.jsonl", row)
        if self.ctx.stream:
            self.ctx.stream.stop()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _safe_seed(vol: VolEstimator):
    try:
        seed_vol(vol)
    except Exception as e:
        log.warning("vol re-seed failed (%s); it will warm from the live feed", e)


def _read(name: str) -> list[dict]:
    path = DATA / name
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            log.warning("skipping torn line in %s", name)
    return out


if __name__ == "__main__":
    import logging.handlers
    import sys
    fmt = "%(asctime)s %(levelname)s %(name)s: %(message)s"
    if "--log-file" in sys.argv:
        path = sys.argv[sys.argv.index("--log-file") + 1]
        h = logging.handlers.RotatingFileHandler(path, maxBytes=20_000_000, backupCount=3)
        h.setFormatter(logging.Formatter(fmt))
        logging.basicConfig(level=logging.INFO, handlers=[h])
    else:
        logging.basicConfig(level=logging.INFO, format=fmt)
    logging.getLogger("websockets").setLevel(logging.WARNING)
    asyncio.run(PaperAB().run())
