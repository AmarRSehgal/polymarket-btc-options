"""Score the paper A/B: is any maker better than the taker it replaces?

Every window counts, including the ones an arm sat out (zero PnL), so the arms
share one denominator: the settled windows the runner observed. A window is the
unit of evidence -- every share in it settles on the same coin flip -- so every
interval here resamples windows, never fills, and every comparison is paired on
the same windows.

    env -u PYTHONPATH /opt/local/bin/python3.13 ab_report.py            # table
    env -u PYTHONPATH /opt/local/bin/python3.13 ab_report.py --output web/pm_btc_paper.json
"""
from __future__ import annotations

import argparse
import json
import os
import random
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from skew import CONFIG as SKEW_CONFIG, SENSITIVITIES, TARGET_HORIZON_S

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("PAPER_DATA") or HERE / "paper_data")   # point at an archive to re-score it
PHASE = 3
PHASE_STARTED = "2026-11-04"
PHASE_RULE = ("every maker quotes normally, goes reduce-only once its position could not be unwound in time "
              "(5x the time to trade it at 10% of the tape's volume), and rests what is left at the touch "
              "to close in the last 60 seconds")
PHASES = [{"phase": 1, "started": "2026-09-25", "ended": "2026-10-29",
           "change": "no aggro close; makers rested only where the edge curve allowed",
           "archive": "polymarket-btc-options/archive/phase1/",
           "result": "The best scored maker (maker_model_100ms) beats the original taker by $+0.341 per window (95% CI $+0.022 to $+0.643)."},
          {"phase": 2, "started": "2026-10-30", "ended": "2026-11-02",
           "change": "aggro close at all times: any position rested at the touch to close",
           "archive": "polymarket-btc-options/archive/phase2/",
           "result": "The best scored maker (maker_anchored_0ms) cannot yet be told apart from the original taker by $-0.074 per window (95% CI $-0.646 to $+0.455). Every maker tripped both kill criteria: negative PnL per window at 95% confidence after 200 windows, and a negative 5s markout."}]
DOWNTIME = Path.home() / "personal" / "automation" / "downtime.json"
MIN_WINDOWS = 200          # no verdict before this many settled windows, fixed before the first fill
BOOT = 2000

ARMS = {
    "taker_v1": ("control", "The original tool, unchanged: buys the ask when N(d2) beats ask + taker fee, "
                            "polling REST every 3s."),
    "maker_mid": ("treatment", "Rests quotes around the Polymarket mid. No outside information -- measures "
                               "what passive quoting alone is worth."),
    "maker_model": ("treatment", "Rests quotes around the N(d2) model price."),
    "maker_anchored": ("treatment", "Rests quotes around the Polymarket mid moved by the spot-implied change "
                                    "since its recent average."),
}

LADDER_MS = (0, 100, 200, 300, 400)
for _k in ("mid", "model", "anchored"):
    for _ms in LADDER_MS:
        ARMS[f"maker_{_k}_{_ms}ms"] = ("treatment", f"maker_{_k} at {_ms}ms order latency, re-quoting every 50ms "
                                                   "(latency ladder).")
# Book-skew arms (skew.py), added 2026-12-24. Each changes one thing in an existing arm,
# so each is also compared with that arm, not only with the taker.
SKEW_CONTROL = {"maker_micro": "maker_mid", "maker_anchored_pmskew": "maker_anchored",
                "maker_anchored_spotskew": "maker_anchored", "maker_anchored_skew": "maker_anchored"}
ARMS["maker_micro"] = ("treatment", "maker_mid, quoting around the Polymarket microprice (the mid pulled "
                                    "toward the thinner side of the top three levels) instead of the mid.")
ARMS["maker_anchored_pmskew"] = ("treatment", "maker_anchored, tilted by the Polymarket book: fair value "
                                              "moves by microprice minus mid.")
ARMS["maker_anchored_spotskew"] = ("treatment", "maker_anchored, with the BTC price moved by the imbalance of "
                                                "Binance's top 20 levels before it is priced.")
ARMS["maker_anchored_skew"] = ("treatment", "maker_anchored with both the Polymarket and the Binance book tilt.")
# Sensitivity ladder: each single tilt at the other multiples in skew_config.json.
for _t in ("pmskew", "spotskew"):
    for _k in (k for k in SENSITIVITIES if k != 1.0):
        _n = f"maker_anchored_{_t}_x{_k:g}"
        ARMS[_n] = ("treatment", f"maker_anchored_{_t} at {_k:g}x sensitivity (sensitivity ladder).")
        SKEW_CONTROL[_n] = "maker_anchored"
ARMS = {k: (r, d + f" Phase {PHASE}: {PHASE_RULE.removeprefix('every maker ')}.") if k != "taker_v1" else (r, d)
        for k, (r, d) in ARMS.items()}

KILL = [f"A maker arm whose mean PnL per window is below zero at 95% confidence after {MIN_WINDOWS} "
        "settled windows is stopped.",
        "A maker arm with a negative mean 5s markout after 500 fills is being picked off; stopped.",
        "Written before the first paper fill (2026-09-25), carried unchanged into phase 2 (2026-10-30), "
        "and not moved after seeing results."]

CAVEATS = [
    "Every maker reads BTC as a spread-weighted Binance + OKX mid; the taker keeps its original Binance "
    "feed.",
    f"Phase {PHASE} started from flat on {PHASE_STARTED}: {PHASE_RULE}. Phases 1 and 2 are archived in "
    "the repo (archive/phase1/, archive/phase2/) with their raw records and are not mixed into these numbers.",
    "Paper fills. A resting order joins the back of its price level, goes live 0.4s after it is sent, "
    "and fills only when a real print reaches it; a cancel takes 0.4s and can still be filled meanwhile.",
    "Maker rebates are ignored and the taker pays the published fee, so the maker side is understated.",
    "Only prints on the websocket move the paper queue; hidden or cross-matched liquidity is not modelled.",
    "The four book-skew arms joined on 2026-12-24 and are also compared with the arm each one modifies. "
    "The spot tilt's coefficient was set once from a recording and is not re-fitted while the arm trades.",
    "One process, one laptop: windows lost to sleep or a network drop are lost for every arm at once, "
    "and windows on declared downtime days (automation/downtime.json) are not scored.",
]


def read(name: str) -> list[dict]:
    p = DATA / name
    if not p.exists():
        return []
    out = []
    for line in p.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def boot_mean_ci(xs: list[float], seed: int = 7) -> tuple[float, float]:
    if len(xs) < 2:
        return (float("nan"), float("nan"))
    rng = random.Random(seed)
    n = len(xs)
    means = sorted(sum(xs[rng.randrange(n)] for _ in range(n)) / n for _ in range(BOOT))
    return means[int(0.025 * BOOT)], means[int(0.975 * BOOT)]


def max_drawdown(series: list[float]) -> float:
    peak = cum = worst = 0.0
    for x in series:
        cum += x
        peak = max(peak, cum)
        worst = max(worst, peak - cum)
    return worst


def down_dates() -> set[str]:
    """Days the computer was unavailable: the few windows that ran then are not normal sessions."""
    if not DOWNTIME.exists():
        return set()
    out = set()
    for w in json.loads(DOWNTIME.read_text()).get("windows") or []:
        if "pm_btc_paper" in (w.get("not_for") or ()):
            continue
        d, end = datetime.fromisoformat(w["start"]).date(), datetime.fromisoformat(w["end"]).date()
        while d <= end:
            out.add(d.isoformat())
            d += timedelta(days=1)
    return out


def build() -> dict:
    outcomes = {r["window_ts"]: r["outcome"] for r in read("settlements.jsonl")}
    # Arms added later carry their own window set: the windows.jsonl rows written
    # before an arm existed do not list it (and rows from before the list existed
    # hold the original four).
    original = ("taker_v1", "maker_mid", "maker_model", "maker_anchored")  # rows before "arms" existed
    ran: dict[str, set[int]] = {a: set() for a in ARMS}
    # A window written by two processes (a restart mid-window) is only a maker window
    # if every writer was on the composite; otherwise its fills mix two fair values.
    mixed = defaultdict(set)
    for r in read("windows.jsonl"):
        mixed[r["window_ts"]].add(r.get("spot"))
    for r in read("windows.jsonl"):
        if mixed[r["window_ts"]] != {"composite"}:
            r = {**r, "spot": None}
        if r["window_ts"] in outcomes:
            for a in r.get("arms") or original:
                # The makers moved to the Binance + OKX composite on 2026-09-25; the
                # Binance-only windows before that are a different arm and are not scored.
                if a in ran and (a == "taker_v1" or r.get("spot") == "composite"):
                    ran[a].add(r["window_ts"])
    down = down_dates()
    ran = {a: {w for w in ws if datetime.fromtimestamp(w).date().isoformat() not in down} for a, ws in ran.items()}
    observed = sorted(set().union(*ran.values()))
    per_window: dict[str, dict[int, float]] = {a: defaultdict(float) for a in ARMS}
    stats: dict[str, dict] = {a: defaultdict(float) for a in ARMS}
    markouts: dict[str, dict[str, list[float]]] = {a: defaultdict(list) for a in ARMS}
    # 10s markout of every maker fill, split by whether the book leaned WITH the fill (we
    # bought while it leaned up) or AGAINST it. Fills only carry skew from 2026-12-24.
    leaned: dict[tuple, list[float]] = defaultdict(list)

    for f in read("fills.jsonl"):
        a, w = f["arm"], f["window_ts"]
        if a not in ARMS or w not in ran[a]:
            continue
        s = 1 if f["side"] == "buy" else -1
        payout = 100.0 if outcomes[w] == "up" else 0.0
        pnl = s * f["size"] * (payout - f["price_c"]) / 100.0
        per_window[a][w] += pnl
        st = stats[a]
        st["fills"] += 1
        st["shares"] += f["size"]
        st["captured_c"] += s * (f["fv_at_place_c"] - f["price_c"]) * f["size"]
        st["notional"] += f["size"] * (f["price_c"] if s > 0 else 100 - f["price_c"]) / 100.0
        for h, m in (f.get("markouts") or {}).items():
            if m is not None:
                markouts[a][h].append(m)
        m5 = (f.get("markouts") or {}).get(str(TARGET_HORIZON_S))   # fills before 12-24 have none
        for bk, feat in (("pm", "imb3"), ("spot", "imb20")):
            x = ((f.get("skew") or {}).get(bk) or {}).get(feat)
            if m5 is not None and x:
                leaned[(bk, feat, "with" if s * x > 0 else "against")].append(m5)

    for t in read("taker_v1.jsonl"):
        w = t["window_ts"]
        if w not in ran["taker_v1"]:
            continue
        cost = t["entry"] + t["fee"]
        pnl = (1.0 if t["side"] == outcomes[w] else 0.0) - cost
        per_window["taker_v1"][w] += pnl
        st = stats["taker_v1"]
        st["fills"] += 1
        st["shares"] += 1
        st["fees"] += t["fee"]
        st["notional"] += cost

    arms = []
    for a, (role, desc) in ARMS.items():
        mine = sorted(ran[a])
        xs = [per_window[a].get(w, 0.0) for w in mine]
        st, n = stats[a], len(mine)
        total = sum(xs)
        lo, hi = boot_mean_ci(xs)
        mk = {h: round(sum(v) / len(v), 3) for h, v in sorted(markouts[a].items(), key=lambda kv: int(kv[0])) if v}
        arms.append({
            "name": a, "role": role, "description": desc,
            "units": n, "active_units": sum(1 for x in xs if x != 0.0),
            "fills": int(st["fills"]), "size": round(st["shares"], 1),
            # Dollars put at risk across all fills (price for a buy, 100-price for a sell):
            # the traded volume, which fill counts hide -- a maker fill can be one share or 50.
            "notional": round(st["notional"], 2),
            "pnl": round(total, 2),
            "pnl_per_unit": round(total / n, 4) if n else None,
            "pnl_per_unit_ci": [round(lo, 4), round(hi, 4)] if n >= 2 else None,
            "pnl_per_size_c": round(100 * total / st["shares"], 3) if st["shares"] else None,
            # Analysis only, nothing trades on it: the maker rebate, in bps of notional filled,
            # that would bring this arm to zero. Negative = already profitable. Makers only --
            # the taker pays fees and would earn no rebate.
            "breakeven_rebate_bps": round(-1e4 * total / st["notional"], 1)
            if st["notional"] and role == "treatment" else None,
            "roi": round(total / st["notional"], 4) if st["notional"] else None,
            "max_drawdown": round(max_drawdown(xs), 2),
            "edge_at_fill_c": round(st["captured_c"] / st["shares"], 3) if st["shares"] and role == "treatment" else None,
            "markouts_c": mk or None,
            "fees": round(st["fees"], 2),
            "ladder": ladder_of(a),
        })

    comparisons = []
    for a, control in [(a, "taker_v1") for a in ARMS if a != "taker_v1"] + list(SKEW_CONTROL.items()):
        both = sorted(ran[a] & ran[control])
        diff = [per_window[a].get(w, 0.0) - per_window[control].get(w, 0.0) for w in both]
        lo, hi = boot_mean_ci(diff)
        n = len(diff)
        if n < MIN_WINDOWS:
            verdict = "collecting"
        elif lo > 0:
            verdict = "better"
        elif hi < 0:
            verdict = "worse"
        else:
            verdict = "indistinguishable"
        comparisons.append({"treatment": a, "control": control, "metric": "pnl_per_window",
                            "diff": round(sum(diff) / n, 4) if n else None,
                            "ci": [round(lo, 4), round(hi, 4)] if n >= 2 else None, "verdict": verdict})

    # Per calendar day (local, the session's day), every arm over the windows it ran.
    by_day: dict[str, dict] = {}
    for a in ARMS:
        for w in ran[a]:
            d = datetime.fromtimestamp(w).date().isoformat()
            row = by_day.setdefault(d, {"date": d, "pnl": {}, "units": {}})
            row["pnl"][a] = round(row["pnl"].get(a, 0.0) + per_window[a].get(w, 0.0), 2)
            row["units"][a] = row["units"].get(a, 0) + 1
    daily = [by_day[d] for d in sorted(by_day)]

    # One row per rung per strategy: how PnL, markouts and fills move with latency.
    by_name = {r["name"]: r for r in arms}
    curve = []
    for strat in ("maker_mid", "maker_model", "maker_anchored"):
        rungs = []
        for ms in LADDER_MS:
            r = by_name[f"{strat}_{ms}ms"]
            rungs.append({"latency_ms": ms, "arm": r["name"], "units": r["units"], "fills": r["fills"],
                          "breakeven_rebate_bps": r.get("breakeven_rebate_bps"),
                          "pnl": r["pnl"], "pnl_per_unit": r["pnl_per_unit"], "pnl_per_unit_ci": r["pnl_per_unit_ci"],
                          "markout_c": (r["markouts_c"] or {}).get("5")})
        curve.append({"strategy": strat, "markout_horizon_s": 5, "rungs": rungs})
    decided = [c for c in comparisons if c["verdict"] != "collecting"]

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "experiment": "Polymarket BTC 5-minute binaries: taker v1 vs passive makers",
        "venue": "Polymarket", "paper": True, "started": PHASE_STARTED,
        "phase": PHASE, "phase_rule": PHASE_RULE, "previous_phases": PHASES,
        "unit": "window", "min_units_for_verdict": MIN_WINDOWS,
        # Each comparison carries its own verdict once ITS arm has the sample; the ladder
        # arms joined later and say "collecting" until they get there.
        "status": "verdict" if decided else "collecting",
        "headline": headline(min(len(ran[c["treatment"]] & ran["taker_v1"]) for c in comparisons)
                             if not decided else MIN_WINDOWS, arms, decided or comparisons),
        "arms": arms, "comparisons": comparisons, "daily": daily, "latency_curve": curve,
        # One row per rung: how the markouts and the PnL move as the tilt is turned up.
        "skew_config": SKEW_CONFIG,
        "skew_sensitivity": [
            {"tilt": t, "sensitivity": k, "arm": r["name"], "units": r["units"], "fills": r["fills"],
             "pnl_per_unit": r["pnl_per_unit"], "pnl_per_unit_ci": r["pnl_per_unit_ci"],
             "markouts_c": r["markouts_c"]}
            for t in ("pmskew", "spotskew") for k in SENSITIVITIES
            for r in [by_name[f"maker_anchored_{t}" + ("" if k == 1.0 else f"_x{k:g}")]]],
        "skew_markouts": [{"book": bk, "feature": feat,
                           **{side: {"fills": len(leaned[(bk, feat, side)]),
                                     "horizon_s": TARGET_HORIZON_S, "markout_c": round(sum(leaned[(bk, feat, side)]) / len(leaned[(bk, feat, side)]), 3)
                                     if leaned[(bk, feat, side)] else None} for side in ("with", "against")}}
                          for bk, feat in (("pm", "imb3"), ("spot", "imb20"))],
        "kill_criteria": KILL, "caveats": CAVEATS,
    }


def ladder_of(name: str) -> dict | None:
    """{"strategy", "latency_ms"} for a ladder arm, None for the originals."""
    if not name.endswith("ms") or name.count("_") < 2:
        return None
    strat, ms = name.rsplit("_", 1)
    return {"strategy": strat, "latency_ms": int(ms[:-2])}


def headline(n: int, arms: list[dict], comps: list[dict]) -> str:
    if n < MIN_WINDOWS:
        return (f"Collecting: {n} of {MIN_WINDOWS} settled windows before any arm is scored. "
                "Numbers below are running totals, not results.")
    comps = [c for c in comps if c["ci"] and c["control"] == "taker_v1"]
    best = max(comps, key=lambda c: c["diff"] if c["diff"] is not None else -1e9)
    lo, hi = best["ci"]
    word = {"better": "beats", "worse": "trails", "indistinguishable": "cannot yet be told apart from"}[best["verdict"]]
    return (f"The best scored maker ({best['treatment']}) {word} the original taker by "
            f"${best['diff']:+.3f} per window (95% CI ${lo:+.3f} to ${hi:+.3f}). "
            "Latency-ladder arms are still collecting.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", default=None)
    a = ap.parse_args()
    doc = build()
    print(doc["headline"])
    print(f"{'arm':16} {'fills':>6} {'size':>7} {'pnl':>8} {'$/window':>9} {'95% CI':>19} {'c/share':>8} {'mk5s':>6}")
    for r in doc["arms"]:
        ci = r["pnl_per_unit_ci"] or [float("nan")] * 2
        mk = (r["markouts_c"] or {}).get("5")
        print(f"{r['name']:16} {r['fills']:>6} {r['size']:>7} {r['pnl']:>8.2f} {r['pnl_per_unit'] or 0:>9.4f} "
              f"[{ci[0]:+.4f},{ci[1]:+.4f}] {r['pnl_per_size_c'] or 0:>8.2f} {mk if mk is not None else '-':>6}")
    for c in doc["comparisons"]:
        print(f"  {c['treatment']} - {c['control']}: {c['diff']} {c['ci']} -> {c['verdict']}")
    if a.output:
        out = Path(a.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(doc, indent=2))


if __name__ == "__main__":
    main()
