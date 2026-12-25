"""Where do the paper makers' fills go wrong: by time to expiry, by price, by tactic?

    python3 research/fill_markouts.py [paper_data] [arm]

Markout is what paper_ab recorded on the fill: mid h seconds later minus the fill price,
signed so positive is good for the maker, in cents a share. Every maker arm is pooled
unless one is named; the arms share fills (one print fills many of them), so the interval
resamples 5-minute windows. The first row of each table is its baseline.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from research.placement_study import boot  # noqa: E402

HORIZONS = ("5", "10", "30")        # 10 is the tuning horizon; recorded only since 2026-12-24
CUTS = {
    "seconds to expiry": lambda f: next(n for lim, n in ((60, "under 60"), (120, "60-120"), (180, "120-180"),
                                                         (np.inf, "over 180")) if f["remaining_s"] < lim),
    "price": lambda f: next(n for lim, n in ((15, "within 15c of 50"), (30, "15-30c from 50"),
                                             (np.inf, "over 30c from 50")) if abs(f["price_c"] - 50) < lim),
    "tactic": lambda f: f["tactic"],
}


def tables(fills: list[dict]) -> str:
    w = np.array([f["window_ts"] for f in fills])
    L = []
    for cut, key in CUTS.items():
        label = np.array([key(f) for f in fills])
        L.append(f"\nby {cut}")
        L.append(f"  {'':>18s} {'h':>4s} {'n':>7s} {'win':>5s} {'mean':>7s} {'95% CI':>15s}")
        for name in ["all"] + sorted(set(label)):
            m = np.ones(len(fills), bool) if name == "all" else label == name
            for h in HORIZONS:
                mk = np.array([f["markouts"].get(h) if m[i] else None for i, f in enumerate(fills)], dtype=float)
                est, lo, hi, k = boot(w, mk)
                L.append(f"  {name:>18s} {h + 's':>4s} {int(np.isfinite(mk).sum()):>7d} {k:>5d} {est:>7.2f} "
                         f"{f'{lo:.2f}..{hi:.2f}':>15s}")
    return "\n".join(L)


if __name__ == "__main__":
    data = Path(sys.argv[1] if len(sys.argv) > 1 else "paper_data")
    arm = sys.argv[2] if len(sys.argv) > 2 else None
    fills = [f for f in map(json.loads, open(data / "fills.jsonl"))
             if (f["arm"] == arm if arm else f["arm"].startswith("maker")) and "remaining_s" in f]
    if not fills:
        sys.exit(f"no maker fills for {arm or 'any arm'} in fills.jsonl")
    print(f"{len(fills):,} fills, {arm or 'all maker arms'}, {len({f['window_ts'] for f in fills}):,} windows")
    print(tables(fills))
