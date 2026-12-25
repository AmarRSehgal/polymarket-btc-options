"""Re-fit the two skew coefficients from the session's own log and set them beside the ones in use.

    python3 research/skew_refit.py [paper_data/skew.jsonl]

    spot   bps of BTC move per unit of Binance top-N imbalance; in use: spot_beta_bps
    pm     cents of Up-mid move per cent of (microprice - mid); in use: 1, the arms add it whole

Full-sample slope with an intercept at each horizon. The standard error is clustered by
5-minute window: rows a second apart share most of their future move, and a move is never
measured across a window. z is (fitted - in use) / se. This only reports; skew_config.json
changes between phases, by hand (README, "Book skew").
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from research.skew_eval import HORIZONS_S, _features, _future, load  # noqa: E402
from skew import PM_DEPTH, SPOT_BETA_BPS, SPOT_DEPTH, TARGET_HORIZON_S  # noqa: E402

IN_USE = {"spot": (f"imb{SPOT_DEPTH}", SPOT_BETA_BPS), "pm": (f"micro{PM_DEPTH}-mid", 1.0)}
MIN_ROWS = 1000
MIN_SESSIONS = 5        # the README's bar: a week of sessions before the coefficient may move


def fit(x: np.ndarray, y: np.ndarray, cluster: np.ndarray) -> tuple[float, float, int, int]:
    """(slope, cluster-robust se, rows, clusters) of y on x with an intercept."""
    xc, yc = x - x.mean(), y - y.mean()
    sxx = float(xc @ xc)
    beta = float(xc @ yc) / sxx
    _, g = np.unique(cluster, return_inverse=True)
    score = np.bincount(g, xc * (yc - beta * xc))
    return beta, float(np.sqrt(score @ score) / sxx), len(x), len(score)


def refit(d: dict[str, np.ndarray], book: str) -> list[dict]:
    feature, in_use = IN_USE[book]
    x = _features(d, book == "spot")[feature]
    out = []
    for h in HORIZONS_S:
        y, ok = _future(d, h, book == "spot")
        m = ok & np.isfinite(x) & np.isfinite(y)
        if m.sum() < MIN_ROWS or not x[m].var():
            continue
        beta, se, n, k = fit(x[m], y[m], d["window_ts"][m])
        out.append({"h": h, "fitted": beta, "se": se, "in_use": in_use, "z": (beta - in_use) / se,
                    "n": n, "windows": k})
    return out


if __name__ == "__main__":
    books = load(sys.argv[1] if len(sys.argv) > 1 else "paper_data/skew.jsonl")
    done = 0
    for book, d in books.items():
        rows = refit(d, book) if len(d["t"]) >= MIN_ROWS else []
        if not rows:
            print(f"{book}: {len(d['t'])} usable rows, not fitted")
            continue
        done += 1
        sessions = len(d["t"]) * float(np.median(np.diff(d["t"]))) / 21600
        unit = "bps per unit of imbalance" if book == "spot" else "cents per cent of microprice - mid"
        print(f"\n{book}: {IN_USE[book][0]}, {unit}; {len(d['t']):,} rows, about {sessions:.1f} six-hour sessions")
        print(f"  {'h':>4s} {'fitted':>8s} {'se':>7s} {'95% CI':>17s} {'in use':>7s} {'z':>6s} {'n':>7s} {'win':>4s}")
        for r in rows:
            lo, hi = r["fitted"] - 1.96 * r["se"], r["fitted"] + 1.96 * r["se"]
            print(f"  {str(r['h']) + 's':>4s} {r['fitted']:>8.3f} {r['se']:>7.3f} {f'{lo:.3f}..{hi:.3f}':>17s} "
                  f"{r['in_use']:>7.2f} {r['z']:>6.1f} {r['n']:>7d} {r['windows']:>4d}"
                  + ("   <- tuning horizon" if r["h"] == TARGET_HORIZON_S else ""))
        if sessions < MIN_SESSIONS:
            print(f"  {sessions:.1f} of {MIN_SESSIONS} sessions: too little to move the coefficient whatever z says")
    if not done:
        sys.exit("no book had enough rows to fit")
