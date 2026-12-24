"""Order-book skew: which way is the next few seconds of price likely to lean?

Two books matter to this market and both are read here, at several depths:

    the forecast's book    Binance BTCUSDT, 20 levels a side every 100ms. BTC moves
                           first; if resting size is lopsided, the mid the model is
                           fed is about to be stale in a known direction.
    the instrument's book  the Polymarket Up token. A maker's cost is adverse
                           selection, and a lopsided book is where it comes from.

Two numbers per book, both standard:

    imbalance(k)   (B - A) / (B + A) over the best k levels, in [-1, 1]. Positive
                   means more resting bids: the next move leans up.
    microprice(k)  (bid * A + ask * B) / (A + B): the mid, pulled toward the side
                   with LESS size, because that side is the one about to give way.

Neither is a forecast by itself. `research/skew_eval.py` measures what each predicts,
and the paper A/B arms that use them are scored like every other arm.

    python3 skew.py --minutes 25 --out research/data/skew_spot.jsonl   # record the spot book
"""
from __future__ import annotations

import json
from pathlib import Path

Levels = list[tuple[float, float]]      # [(price, size)], best first

DEPTHS = (1, 5, 20)

# Every skew setting lives in skew_config.json, read once at start by the session, the
# report and the evaluator:
#   target_horizon_s  the markout horizon the tilts are tuned for
#   spot_depth        levels of the Binance book behind the spot tilt
#   pm_depth          levels of the Up-token book behind the microprice
#   spot_beta_bps     expected BTC move over the target horizon, in basis points per unit of
#                     Binance imbalance; 0 switches the spot tilt off
#   sensitivities     the ladder: each tilt runs at these multiples of its base setting
#   calibrated        where spot_beta_bps came from (recording, date, fit)
# Change spot_beta_bps only between phases: an arm whose coefficient moves while it
# trades cannot be scored.
CONFIG = json.loads((Path(__file__).resolve().parent / "skew_config.json").read_text())
TARGET_HORIZON_S: int = CONFIG["target_horizon_s"]
SPOT_DEPTH: int = CONFIG["spot_depth"]
PM_DEPTH: int = CONFIG["pm_depth"]
SPOT_BETA_BPS: float = CONFIG["spot_beta_bps"]
SENSITIVITIES: tuple[float, ...] = tuple(CONFIG["sensitivities"])


def _sum(levels: Levels, k: int) -> float:
    return sum(s for _, s in levels[:k])


def imbalance(bids: Levels, asks: Levels, k: int) -> float | None:
    b, a = _sum(bids, k), _sum(asks, k)
    return (b - a) / (b + a) if b + a > 0 else None


def microprice(bids: Levels, asks: Levels, k: int) -> float | None:
    if not bids or not asks:
        return None
    b, a = _sum(bids, k), _sum(asks, k)
    return (bids[0][0] * a + asks[0][0] * b) / (a + b) if a + b > 0 else None


def features(bids: Levels, asks: Levels, depths=DEPTHS) -> dict:
    """{"mid", "imb1", "imb5", ..., "micro1", ...} for one book snapshot."""
    if not bids or not asks:
        return {}
    out = {"mid": (bids[0][0] + asks[0][0]) / 2.0}
    for k in depths:
        out[f"imb{k}"] = imbalance(bids, asks, k)
        out[f"micro{k}"] = microprice(bids, asks, k)
    return out


def sorted_levels(book: dict, best_is_max: bool) -> Levels:
    """A {price: size} side, as the Polymarket book holds it, best first."""
    return sorted(book.items(), reverse=best_is_max)


if __name__ == "__main__":
    import argparse
    import asyncio
    import time

    from feed import BinanceDepth

    ap = argparse.ArgumentParser(description="Record Binance BTCUSDT book skew for calibration.")
    ap.add_argument("--minutes", type=float, default=25)
    ap.add_argument("--out", default="research/data/skew_spot.jsonl")
    ap.add_argument("--every", type=float, default=0.25)
    ap.add_argument("--symbol", default="btcusdt")
    a = ap.parse_args()

    async def main():
        d = BinanceDepth(f"wss://data-stream.binance.vision/ws/{a.symbol.lower()}@depth20@100ms")
        task = asyncio.create_task(d.run())
        end = time.time() + a.minutes * 60
        with open(a.out, "a") as fh:
            while time.time() < end:
                await asyncio.sleep(a.every)
                if d.bids and time.time() - d.updated < 1.0:
                    fh.write(json.dumps({"t": time.time(), **features(d.bids, d.asks)}) + "\n")
        task.cancel()

    asyncio.run(main())
