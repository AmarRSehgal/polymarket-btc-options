"""Spot reference feeds: Binance trades, Binance and OKX top of book, Binance depth.

Public websockets, no key. Each reconnects with capped exponential backoff.
"""
import asyncio
import json
import logging
import time
from dataclasses import dataclass

import websockets

logger = logging.getLogger(__name__)

# data-stream.binance.vision is Binance's market-data mirror; binance.com refuses US IPs (451).
# PAID, off: a colocated box (AWS ap-northeast-1 for Binance) would cut the ~100-200ms this
# laptop sees to single-digit ms; the latency ladder in ab_report prices what that is worth.
BINANCE_WS = "wss://data-stream.binance.vision/ws/btcusdt@"
OKX_WS = "wss://ws.okx.com:8443/ws/v5/public"


async def _stream(url: str, on_message, subscribe: dict | None = None, **connect_kw):
    delay = 1.0
    while True:
        try:
            async with websockets.connect(url, ping_interval=20, ping_timeout=10, **connect_kw) as ws:
                if subscribe:
                    await ws.send(json.dumps(subscribe))
                logger.info("Connected to %s", url)
                delay = 1.0
                async for raw in ws:
                    on_message(json.loads(raw))
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.error("%s disconnected: %s. Reconnect in %.1fs", url, e, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)


@dataclass
class Trade:
    price: float
    qty: float
    ts: float
    is_buyer_maker: bool


class BinanceFeed:
    """BTCUSDT aggTrade stream, dispatched to callbacks. The taker's feed."""

    def __init__(self):
        self._callbacks: list = []

    def on_trade(self, callback):
        self._callbacks.append(callback)

    def _on(self, msg: dict):
        trade = Trade(price=float(msg["p"]), qty=float(msg["q"]), ts=msg["T"] / 1000.0, is_buyer_maker=msg["m"])
        for cb in self._callbacks:
            cb(trade)

    async def run(self):
        await _stream(BINANCE_WS + "aggTrade", self._on)


class BinanceBookTicker:
    """Best bid/offer mid, pushed. The paper maker's fast reference.

    The mid is used rather than the last trade: an aggTrade price bounces between
    bid and ask, which reads as volatility and as fair-value jitter that is not there.
    The spot bookTicker stream carries no event time, so `updated` is local receipt.
    """

    def __init__(self):
        self._callbacks: list = []
        self.mid = 0.0
        self.spread = 0.0
        self.updated = 0.0

    def on_mid(self, callback):
        self._callbacks.append(callback)

    def _on(self, msg: dict):
        bid, ask = float(msg["b"]), float(msg["a"])
        self.mid, self.spread = (bid + ask) / 2.0, ask - bid
        self.updated = time.time()
        for cb in self._callbacks:
            cb(self.mid, self.updated)

    async def run(self):
        await _stream(BINANCE_WS + "bookTicker", self._on, max_queue=None)


class OkxBBO:
    """OKX BTC-USDT top of book (`bbo-tbt`, tick by tick), same shape as BinanceBookTicker."""

    def __init__(self):
        self.mid = 0.0
        self.spread = 0.0
        self.updated = 0.0

    def _on(self, msg: dict):
        for d in msg.get("data") or ():
            if not d.get("bids") or not d.get("asks"):
                continue
            bid, ask = float(d["bids"][0][0]), float(d["asks"][0][0])
            self.mid, self.spread = (bid + ask) / 2.0, ask - bid
            self.updated = time.time()

    async def run(self):
        await _stream(OKX_WS, self._on, {"op": "subscribe", "args": [{"channel": "bbo-tbt", "instId": "BTC-USDT"}]},
                      max_queue=None)


class BinanceDepth:
    """Top 20 levels of a Binance spot book, pushed whole every 100ms. Read by skew.py."""

    def __init__(self, symbol: str = "btcusdt"):
        self._url = f"wss://data-stream.binance.vision/ws/{symbol}@depth20@100ms"
        self.bids: list[tuple[float, float]] = []
        self.asks: list[tuple[float, float]] = []
        self.updated = 0.0

    def _on(self, msg: dict):
        self.bids = [(float(p), float(q)) for p, q in msg["bids"]]
        self.asks = [(float(p), float(q)) for p, q in msg["asks"]]
        self.updated = time.time()

    async def run(self):
        await _stream(self._url, self._on, max_queue=None)
