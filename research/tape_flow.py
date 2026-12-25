"""Does the tape's order flow say where the Up mid goes next?

    python3 research/tape_flow.py [paper_data]

Flow imbalance over the trailing k seconds, (taker buys - taker sells) / (both) in shares,
computed at every book snapshot and scored exactly as skew_eval scores book skew: slope
fitted on the first half, out-of-sample R2 against "no move" on the second half. The book's
own top-3 imbalance is printed beside it as the baseline it has to beat.
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from research.skew_eval import evaluate, load  # noqa: E402

LOOKBACK_S = (5, 10, 30)
MIN_ROWS = 1000


def flow(d: dict[str, np.ndarray], tape_path: Path) -> dict[str, np.ndarray]:
    """d plus imb_flow{k}: NaN where nothing printed in the lookback or it reaches before the window."""
    signed = defaultdict(list)
    for line in open(tape_path):
        r = json.loads(line)
        signed[r["window_ts"]].append((r["t"], r["size"] if r["side"] == "buy" else -r["size"]))
    out = dict(d)
    for k in LOOKBACK_S:
        col = np.full(len(d["t"]), np.nan)
        for w in np.unique(d["window_ts"]):
            if w not in signed:
                continue
            tt, ss = np.array(sorted(signed[w])).T
            net, gross = np.concatenate(([0.0], np.cumsum(ss))), np.concatenate(([0.0], np.cumsum(np.abs(ss))))
            rows = np.flatnonzero((d["window_ts"] == w) & (d["t"] - k >= w))
            a, b = np.searchsorted(tt, d["t"][rows] - k), np.searchsorted(tt, d["t"][rows])
            g = gross[b] - gross[a]
            col[rows[g > 0]] = ((net[b] - net[a]) / np.where(g > 0, g, 1.0))[g > 0]
        out[f"imb_flow{k}"] = col
    return out


if __name__ == "__main__":
    data = Path(sys.argv[1] if len(sys.argv) > 1 else "paper_data")
    pm = load(str(data / "skew.jsonl")).get("pm")
    if pm is None or len(pm["t"]) < MIN_ROWS:
        sys.exit("skew.jsonl has too few Polymarket book rows to score the tape against")
    d = flow(pm, data / "tape.jsonl")
    keep = {k: v for k, v in d.items() if not k.startswith(("imb", "micro")) or k in ("imb3", *(f"imb_flow{k}" for k in LOOKBACK_S))}
    print(f"{len(d['t']):,} snapshots over {len(np.unique(d['window_ts']))} windows; slope in cents per unit, "
          f"t on non-overlapping horizons, R2 out of sample against no move")
    print(f"  {'feature':12s} {'h':>3s} {'slope':>8s} {'t':>6s} {'oos_r2':>8s} {'hit':>6s} {'n_test':>7s}")
    for r in evaluate(keep, bps=False):
        print(f"  {r['feature']:12s} {r['h']:>3d} {r['slope']:>8.3f} {r['t']:>6.1f} {r['oos_r2']:>8.4f} "
              f"{r['hit']:>6.1%} {r['n']:>7d}")
