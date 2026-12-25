"""Order placement, step 2: what the recorded book and tape say about where to rest.

    python3 research/placement_study.py [paper_data]

Reads skew.jsonl (the Up book, ten levels a side each second) and tape.jsonl (every
print). Each second, on each side, a hypothetical 5-share order joins the back of the
touch and is followed under paper_venue's rules: only prints move the queue, a print at
the price eats the queue ahead first, a print through the price fills. So fill rates are
a lower bound (no cancellation ahead is ever credited) and are comparable with the arms.

    fill probability   filled within 30s, by visible size ahead at the join
    markout            mid h seconds after the fill minus the fill price, signed so that
                       positive is good for the maker, by size resting within 3c behind
    wall persistence   a level at least 3x its side's median size, from the second it
                       appears: still at half that size h seconds later, and of those
                       gone, the share the tape explains (traded, not pulled)

Snapshots a second apart are the same order seen again, so every interval is a bootstrap
over 5-minute windows, not over rows. "days to target" scales the interval by 1/sqrt(n).
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

UNIT = 5.0
FILL_H = 30.0
MARKOUT_S = (5, 10, 30)             # 10 is the tuning horizon (skew_config.json)
BEHIND_C = 3
WALL_X = 3.0
WALL_S = (5, 10, 30, 60)
WINDOW_S = 300
BAND = (5, 95)                      # outside it the venue ticks in tenths and levels collapse
MIN_WINDOWS = 30
MIN_SESSIONS = 5                    # a week of sessions, the README's bar for this study
TARGET_P, TARGET_C = 0.02, 0.25     # interval half-widths worth acting on: 2 points, a quarter tick


def load(data: Path) -> tuple[dict, dict]:
    """({window: [(t, bids, asks)]}, {window: {taker side: (t, price, size)}}), books two-sided only."""
    books, prints = defaultdict(list), defaultdict(lambda: defaultdict(list))
    for line in open(data / "skew.jsonl"):
        r = json.loads(line)
        if r.get("bids") and r.get("asks"):
            books[r["window_ts"]].append((r["t"], r["bids"], r["asks"]))
    for line in open(data / "tape.jsonl"):
        r = json.loads(line)
        prints[r["window_ts"]][r["side"]].append((r["t"], r["price_c"], r["size"]))
    tape = {w: {s: np.array(v).T for s, v in by.items()} for w, by in prints.items()}
    return dict(books), tape


def mid_at(snaps: list, t: float) -> float:
    """The mid of the first snapshot at or after t, if one was taken within 1.5s of it."""
    ts = [s[0] for s in snaps]
    j = int(np.searchsorted(ts, t))
    if j == len(ts) or ts[j] - t > 1.5:
        return np.nan
    return (snaps[j][1][0][0] + snaps[j][2][0][0]) / 2.0


def orders(books: dict, tape: dict) -> list[dict]:
    out = []
    for w, snaps in books.items():
        for t, bids, asks in snaps:
            if t + FILL_H > w + WINDOW_S:
                continue
            for side, lv in (("buy", bids), ("sell", asks)):
                p, queue = lv[0]
                if not BAND[0] <= p <= BAND[1]:
                    continue
                sign = 1 if side == "buy" else -1
                row = {"w": w, "queue": queue, "fill_t": None,
                       "behind": sum(s for pr, s in lv[1:] if abs(pr - p) <= BEHIND_C)}
                hits = tape.get(w, {}).get("sell" if side == "buy" else "buy")
                if hits is not None:
                    tt, pp, ss = hits
                    m = (tt > t) & (tt <= t + FILL_H)
                    tt, pp, ss = tt[m], pp[m], ss[m]
                    done = (sign * (p - pp) > 0) | (np.cumsum(np.where(pp == p, ss, 0.0)) > queue)
                    if done.any():
                        ft = float(tt[done.argmax()])
                        row["fill_t"] = ft
                        row["markout"] = {h: sign * (mid_at(snaps, ft + h) - p) for h in MARKOUT_S}
                out.append(row)
    return out


def walls(books: dict, tape: dict) -> list[dict]:
    out = []
    for w, snaps in books.items():
        seen: set = set()
        for i, (t, bids, asks) in enumerate(snaps):
            now = set()
            for side, lv in (("sell", bids), ("buy", asks)):       # the taker side that eats it
                med = float(np.median([s for _, s in lv]))
                for p, s in lv[:5]:
                    if s < WALL_X * med or not BAND[0] <= p <= BAND[1]:
                        continue
                    now.add((side, p))
                    if i == 0 or (side, p) in seen:
                        continue                                    # onset only; the first row has no before
                    row = {"w": w, "alive": {}, "traded": {}}
                    for h in WALL_S:
                        j = int(np.searchsorted([x[0] for x in snaps], t + h))
                        if j == len(snaps) or snaps[j][0] - (t + h) > 1.5:
                            continue
                        later = dict(snaps[j][1 if side == "sell" else 2])
                        row["alive"][h] = later.get(p, 0.0) >= s / 2
                        hits = tape.get(w, {}).get(side)
                        vol = 0.0 if hits is None else float(
                            hits[2][(hits[0] > t) & (hits[0] <= t + h) & (hits[1] == p)].sum())
                        row["traded"][h] = vol >= s / 2
                    out.append(row)
            seen = now
    return out


def boot(w, num, den=None, n_boot: int = 2000) -> tuple[float, float, float, int]:
    """(ratio of sums, 95% low, high, windows): resampling windows, the unit that is independent."""
    w, num = np.asarray(w), np.asarray(num, dtype=float)
    den = np.ones_like(num) if den is None else np.asarray(den, dtype=float)
    keep = np.isfinite(num) & np.isfinite(den)
    ids, idx = np.unique(w[keep], return_inverse=True)
    if not len(ids):
        return np.nan, np.nan, np.nan, 0
    a, b = np.bincount(idx, num[keep]), np.bincount(idx, den[keep])
    if b.sum() == 0:
        return np.nan, np.nan, np.nan, len(ids)
    pick = np.random.default_rng(0).integers(0, len(ids), (n_boot, len(ids)))
    sb = b[pick].sum(1)
    lo, hi = np.percentile(a[pick].sum(1)[sb > 0] / sb[sb > 0], [2.5, 97.5])
    return float(a.sum() / b.sum()), float(lo), float(hi), len(ids)


def terciles(x) -> list[tuple[float, float]]:
    if not len(x):
        return []
    a, b = np.quantile(x, [1 / 3, 2 / 3])
    return [(-np.inf, a), (a, b), (b, np.inf)]


def days_to(lo: float, hi: float, target: float, days: float) -> str:
    half = (hi - lo) / 2
    if not np.isfinite(half):
        return "n/a"
    return "reached" if half <= target else f"{days * (half / target) ** 2:.0f}d"


def report(books: dict, tape: dict) -> str:
    n_win = len(books)
    days = sum(s[-1][0] - s[0][0] for s in books.values()) / 86400
    sessions = days * 4                                             # a session is six hours
    L = [f"{n_win} windows, {days * 24:.1f} hours of two-sided book ({sessions:.1f} six-hour sessions)"]
    if n_win < MIN_WINDOWS:
        L.append(f"TOO THIN: under {MIN_WINDOWS} windows; every interval below is indicative only")
    if sessions < MIN_SESSIONS:
        L.append(f"Under {MIN_SESSIONS} sessions: the intervals cover noise between windows of these sessions only, "
                 f"not day-to-day change. Treat nothing here as settled before {MIN_SESSIONS} sessions.")

    od = orders(books, tape)
    w = np.array([o["w"] for o in od])
    filled = np.array([o["fill_t"] is not None for o in od], dtype=float)
    queue = np.array([o["queue"] for o in od])
    L.append(f"\nFill within {FILL_H:.0f}s of joining the back of the touch, by size ahead "
             f"({len(od):,} order-seconds; baseline = all)")
    L.append(f"  {'queue ahead':>16s} {'n':>7s} {'win':>4s} {'P(fill)':>8s} {'95% CI':>15s} {'to +/-2pt':>9s}")
    for name, m in [("all", np.ones(len(od), bool))] + [
            (f"{a:.0f}-{b:.0f}", (queue > a) & (queue <= b)) for a, b in terciles(queue)]:
        est, lo, hi, k = boot(w[m], filled[m])
        L.append(f"  {name:>16s} {m.sum():>7d} {k:>4d} {est:>8.1%} {f'{lo:.1%}..{hi:.1%}':>15s} "
                 f"{days_to(lo, hi, TARGET_P, sessions):>9s}")

    fl = [o for o in od if o["fill_t"] is not None]
    fw = np.array([o["w"] for o in fl])
    behind = np.array([o["behind"] for o in fl])
    L.append(f"\nMarkout of those fills in cents a share (mid after h, minus price; + is good), by size "
             f"within {BEHIND_C}c behind ({len(fl):,} fills, one print can fill many order-seconds)")
    L.append(f"  {'size behind':>16s} {'h':>4s} {'n':>7s} {'win':>4s} {'mean':>7s} {'95% CI':>15s} {'to +/-0.25c':>11s}")
    for name, m in [("all", np.ones(len(fl), bool))] + [
            (f"{a:.0f}-{b:.0f}", (behind > a) & (behind <= b)) for a, b in terciles(behind)]:
        for h in MARKOUT_S:
            mk = np.array([o["markout"][h] for o in fl])
            est, lo, hi, k = boot(fw[m], mk[m])
            L.append(f"  {name:>16s} {f'{h}s':>4s} {int(np.isfinite(mk[m]).sum()):>7d} {k:>4d} {est:>7.2f} "
                     f"{f'{lo:.2f}..{hi:.2f}':>15s} {days_to(lo, hi, TARGET_C, sessions):>11s}")

    wl = walls(books, tape)
    ww = np.array([x["w"] for x in wl])
    L.append(f"\nWalls (a top-5 level at least {WALL_X:g}x its side's median size), from first sight: "
             f"{len(wl):,} onsets")
    L.append(f"  {'h':>4s} {'n':>7s} {'win':>4s} {'alive':>7s} {'95% CI':>15s} {'gone: traded':>12s} "
             f"{'95% CI':>15s} {'to +/-2pt':>9s}")
    for h in WALL_S:
        alive = np.array([x["alive"].get(h, np.nan) for x in wl], dtype=float)
        gone = np.where(alive == 0, 1.0, np.where(alive == 1, 0.0, np.nan))
        traded = np.array([x["traded"].get(h, np.nan) for x in wl], dtype=float) * gone
        est, lo, hi, k = boot(ww, alive)
        t_est, t_lo, t_hi, _ = boot(ww, traded, gone)
        L.append(f"  {f'{h}s':>4s} {int(np.isfinite(alive).sum()):>7d} {k:>4d} {est:>7.1%} "
                 f"{f'{lo:.1%}..{hi:.1%}':>15s} {t_est:>12.1%} {f'{t_lo:.1%}..{t_hi:.1%}':>15s} "
                 f"{days_to(lo, hi, TARGET_P, sessions):>9s}")
    return "\n".join(L)


if __name__ == "__main__":
    books, tape = load(Path(sys.argv[1] if len(sys.argv) > 1 else "paper_data"))
    if not books:
        sys.exit("no two-sided book rows in skew.jsonl: nothing to study")
    print(report(books, tape))
