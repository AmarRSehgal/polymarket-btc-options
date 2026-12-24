"""What does book skew predict? Measured, before any arm is allowed to lean on it.

    python3 research/skew_eval.py research/data/skew_spot.jsonl            # a spot recording (skew.py)
    python3 research/skew_eval.py paper_data/skew.jsonl                    # the live session's log

For each feature and horizon: the slope of the future mid move on the feature, fitted on
the first half of the recording and scored on the second half, which it never saw. A
feature only earns a place in fair value if the out-of-sample column says so.

    slope     move per unit of feature (bps for BTC, cents for the Up token)
    t         slope / standard error, with the sample thinned to non-overlapping horizons
    oos_r2    1 - SSE(fitted slope) / SSE(predict no move), on the second half
    hit       share of second-half moves whose sign the feature called (zero moves dropped)

The slope is fitted with an intercept on the centred feature, and the arms use the same
thing: the fair value's anchor absorbs a book that is lopsided all the time, so only the
change in skew moves a quote.
"""
from __future__ import annotations

import json
import sys

import numpy as np

HORIZONS_S = (1, 5, 10, 30)


def load(path: str) -> dict[str, dict[str, np.ndarray]]:
    """{book: {"t", "mid", feature...}}. A spot recording is one book; skew.jsonl is two."""
    rows = [json.loads(l) for l in open(path) if l.strip()]
    books = {"pm": [], "spot": []} if "pm" in rows[0] else {"spot": []}
    for r in rows:
        for b in books:
            x = r[b] if b in r else r
            if x.get("mid") is not None:
                books[b].append({"t": r["t"], "window_ts": r.get("window_ts", 0), **x})
    out = {}
    for b, rs in books.items():
        keys = [k for k in rs[0] if k not in ("t", "mid", "window_ts")] if rs else []
        out[b] = {k: np.array([np.nan if r.get(k) is None else r[k] for r in rs], dtype=float)
                  for k in ["t", "mid", "window_ts"] + keys}
    return out


def evaluate(d: dict[str, np.ndarray], bps: bool) -> list[dict]:
    t, mid, win = d["t"], d["mid"], d["window_ts"]
    dt = float(np.median(np.diff(t)))
    feats = {k: v for k, v in d.items() if k.startswith("imb")}
    feats |= {k + "-mid": (v - mid) / (mid * 1e-4 if bps else 1.0) for k, v in d.items() if k.startswith("micro")}
    out = []
    for h in HORIZONS_S:
        j = np.searchsorted(t, t + h)
        ok = (j < len(t)) & (win[np.minimum(j, len(t) - 1)] == win)       # never across a window
        ok &= np.abs(t[np.minimum(j, len(t) - 1)] - t - h) < max(2 * dt, 0.5)   # nor across a gap
        fut = mid[np.minimum(j, len(t) - 1)]
        y = (fut / mid - 1) * 1e4 if bps else fut - mid
        half = len(t) // 2
        for name, x in feats.items():
            m = ok & np.isfinite(x) & np.isfinite(y)
            tr, te = m & (np.arange(len(t)) < half), m & (np.arange(len(t)) >= half)
            if tr.sum() < 200 or te.sum() < 200 or not x[tr].var():
                continue
            # With an intercept, and the feature centred on its training mean: a book that
            # sits lopsided all session must not be credited with the session's drift.
            mx, my = x[tr].mean(), y[tr].mean()
            xc, yc = x - mx, y - my
            beta = float(xc[tr] @ yc[tr] / (xc[tr] @ xc[tr]))
            resid = yc[tr] - beta * xc[tr]
            n_eff = max(tr.sum() * dt / h, 2)
            se = float(np.sqrt(resid.var() / (xc[tr] @ xc[tr]) * tr.sum() / n_eff))
            moved = te & (y != 0) & (xc != 0)
            out.append({"feature": name, "h": h, "slope": beta, "t": beta / se if se else 0.0,
                        "oos_r2": float(1 - ((y[te] - beta * xc[te]) ** 2).sum() / (y[te] ** 2).sum()),
                        "hit": float((np.sign(xc[moved]) == np.sign(y[moved])).mean()) if moved.any() else np.nan,
                        "n": int(te.sum())})
    return out


if __name__ == "__main__":
    for book, d in load(sys.argv[1]).items():
        if len(d["t"]) < 1000:
            print(f"{book}: only {len(d['t'])} rows, not evaluated")
            continue
        unit = "bps" if book == "spot" else "cents"
        mins = (d["t"][-1] - d["t"][0]) / 60
        print(f"\n{book} book: {len(d['t']):,} rows over {mins:.0f} min; slope in {unit} per unit of feature")
        print(f"  {'feature':12s} {'h':>3s} {'slope':>8s} {'t':>6s} {'oos_r2':>8s} {'hit':>6s} {'n_test':>7s}")
        for r in evaluate(d, bps=book == "spot"):
            print(f"  {r['feature']:12s} {r['h']:>3d} {r['slope']:>8.3f} {r['t']:>6.1f} {r['oos_r2']:>8.4f} "
                  f"{r['hit']:>6.1%} {r['n']:>7d}")
