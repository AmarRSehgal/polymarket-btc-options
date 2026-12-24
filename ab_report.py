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
import math
import os
import random
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from maker import MakerParams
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
WINDOW_S = 300
DECOMP_H = "5"             # markout horizon that splits adverse selection from carry; the kill criterion's
Q_MAX = MakerParams().q_max

CONTROL = "taker_v1"
ORIGINALS = ("maker_mid", "maker_model", "maker_anchored")
LADDER_MS = (0, 100, 200, 300, 400)
TILTS = ("pmskew", "spotskew")

ARMS = {
    CONTROL: "The original tool, unchanged: buys the ask when N(d2) beats ask + taker fee, polling REST every 3s.",
    "maker_mid": "Rests quotes around the Polymarket mid. No outside information -- measures what passive "
                 "quoting alone is worth.",
    "maker_model": "Rests quotes around the N(d2) model price.",
    "maker_anchored": "Rests quotes around the Polymarket mid moved by the spot-implied change since its "
                      "recent average.",
    **{f"{a}_{ms}ms": f"{a} at {ms}ms order latency, re-quoting every 50ms (latency ladder)."
       for a in ORIGINALS for ms in LADDER_MS},
    "maker_micro": "maker_mid, quoting around the Polymarket microprice (the mid pulled toward the thinner "
                   "side of the top three levels) instead of the mid.",
    "maker_anchored_pmskew": "maker_anchored, tilted by the Polymarket book: fair value moves by microprice "
                             "minus mid.",
    "maker_anchored_spotskew": "maker_anchored, with the BTC price moved by the imbalance of Binance's top 20 "
                               "levels before it is priced.",
    "maker_anchored_skew": "maker_anchored with both the Polymarket and the Binance book tilt.",
    **{f"maker_anchored_{t}_x{k:g}": f"maker_anchored_{t} at {k:g}x sensitivity (sensitivity ladder)."
       for t in TILTS for k in SENSITIVITIES if k != 1.0},
}
MAKERS = [a for a in ARMS if a != CONTROL]
for _a in MAKERS:
    ARMS[_a] += f" Phase {PHASE}: {PHASE_RULE.removeprefix('every maker ')}."
# Each book-skew arm (added 2026-12-24) changes one thing in an existing arm, so it is also
# compared with that arm, not only with the taker.
SKEW_CONTROL = {a: "maker_mid" if a == "maker_micro" else "maker_anchored"
                for a in MAKERS[len(ORIGINALS) * (1 + len(LADDER_MS)):]}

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
    """Rows of a recorder file. A runner killed mid-write leaves a torn line; those are skipped."""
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


def day_of(window_ts: int) -> str:
    return datetime.fromtimestamp(window_ts).date().isoformat()   # local: the session's day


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


def power(diff: list[float], units_per_session: float) -> dict:
    """What the paired sample can and cannot show, by normal approximation on the per-window
    differences: the two-sided p-value, the smallest true difference this many windows would
    detect (5% two-sided, 80% power), and how many more sessions the observed one needs."""
    n = len(diff)
    sd = statistics.stdev(diff) if n >= 2 else 0.0
    if not sd:
        return {"p_value": None, "mde": None, "sessions_to_detect": None}
    mean = sum(diff) / n
    need = (2.8 * sd / mean) ** 2 if mean else math.inf       # 2.8 = z(0.975) + z(0.80)
    return {"p_value": round(math.erfc(abs(mean) / (sd / math.sqrt(n)) / math.sqrt(2)), 4),
            "mde": round(2.8 * sd / math.sqrt(n), 4),
            "sessions_to_detect": None if math.isinf(need) or not units_per_session
            else max(0, math.ceil((need - n) / units_per_session))}


def inventory(path: dict[int, list[tuple[float, float]]], windows: list[int]) -> dict | None:
    """Time-weighted |position| over the arm's windows, from the position each fill left behind."""
    if not windows:
        return None
    area = at_limit = held = peak = 0.0
    for w in windows:
        t0, pos = float(w), 0.0
        for t, p in sorted(path.get(w, ())) + [(w + WINDOW_S, 0.0)]:
            dt = max(min(t, w + WINDOW_S) - t0, 0.0)
            area += abs(pos) * dt
            at_limit += dt if abs(pos) >= Q_MAX else 0.0
            peak = max(peak, abs(pos))
            if t < w + WINDOW_S:
                t0, pos = t, p
        held += abs(pos)
    total = WINDOW_S * len(windows)
    return {"mean_abs": round(area / total, 3), "max_abs": round(peak, 1), "limit": Q_MAX,
            "time_at_limit": round(at_limit / total, 4), "settled_abs": round(held / len(windows), 3)}


def quote_uptime() -> dict | None:
    """Share of decision ticks each maker was quoting, and what blocked the rest. From the
    runner's status file, so it covers the last runner process only."""
    p = DATA / "status.json"
    if not p.exists():
        return None
    st = json.loads(p.read_text())
    arms, blocked = {}, Counter()
    for a, row in st["arms"].items():
        ticks = {g: n for g, n in row["gates"].items() if not g.startswith(("mode_", "unwind_"))}
        if sum(ticks.values()):
            arms[a] = round(ticks.get("quoting", 0) / sum(ticks.values()), 4)
            blocked.update({g: n for g, n in ticks.items() if g != "quoting"})
    total = sum(blocked.values())
    return {"as_of": datetime.fromtimestamp(st["t"], timezone.utc).isoformat(), "scope": "last runner process",
            "quoting": arms, "blocked_by": {g: round(n / total, 4) for g, n in blocked.most_common()}}


def build() -> dict:
    outcomes = {r["window_ts"]: r["outcome"] for r in read("settlements.jsonl")}
    windows = read("windows.jsonl")
    if not outcomes or not windows:
        raise SystemExit(f"ab_report: no settled windows under {DATA}; nothing written")
    # A window written by two processes (a restart mid-window) is only a maker window if every
    # writer was on the Binance + OKX composite; otherwise its fills mix two fair values. The
    # Binance-only windows before 2026-09-25 are a different arm and are not scored.
    spots = defaultdict(set)
    for r in windows:
        spots[r["window_ts"]].add(r.get("spot"))
    down = down_dates()
    ran: dict[str, set[int]] = {a: set() for a in ARMS}
    for r in windows:
        w = r["window_ts"]
        if w not in outcomes or day_of(w) in down:
            continue
        # Rows list the arms that existed when they were written; the earliest list none.
        for a in r.get("arms") or (CONTROL, *ORIGINALS):
            if a in ran and (a == CONTROL or spots[w] == {"composite"}):
                ran[a].add(w)

    per_window: dict[str, dict[int, float]] = {a: defaultdict(float) for a in ARMS}
    stats: dict[str, dict] = {a: defaultdict(float) for a in ARMS}
    markouts: dict[str, dict[str, list[float]]] = {a: defaultdict(list) for a in ARMS}
    ages: dict[str, list[float]] = defaultdict(list)
    tactics: dict[str, Counter] = defaultdict(Counter)
    paths: dict[str, dict[int, list]] = {a: defaultdict(list) for a in ARMS}
    shares: dict[str, dict[int, float]] = {a: defaultdict(float) for a in ARMS}
    # Target-horizon markout of every maker fill, split by whether the book leaned WITH the
    # fill (we bought while it leaned up) or AGAINST it. Fills carry skew from 2026-12-24.
    lean_feats = (("pm", "imb3"), ("spot", "imb20"))
    leaned: dict[tuple, list[float]] = defaultdict(list)

    for f in read("fills.jsonl"):
        a, w = f["arm"], f["window_ts"]
        if a not in ARMS or w not in ran[a]:
            continue
        s = 1 if f["side"] == "buy" else -1
        size, price = f["size"], f["price_c"]
        to_settle_c = s * ((100.0 if outcomes[w] == "up" else 0.0) - price)
        per_window[a][w] += size * to_settle_c / 100.0
        st = stats[a]
        st["fills"] += 1
        st["shares"] += size
        st["captured_c"] += s * (f["fv_at_place_c"] - price) * size
        st["notional"] += size * (price if s > 0 else 100 - price) / 100.0
        mk = f.get("markouts") or {}
        for h, m in mk.items():
            if m is not None:
                markouts[a][h].append(m)
        # PnL to settlement = (mid at fill - price) + (mid at horizon - mid at fill) + (payout - mid at horizon).
        mid, m = f.get("mid_c"), mk.get(DECOMP_H)
        if mid is None or m is None:
            st["unattributed_c"] += size * to_settle_c
        else:
            st["spread_c"] += size * s * (mid - price)
            st["adverse_c"] += size * (m - s * (mid - price))
            st["carry_c"] += size * (to_settle_c - m)
        ages[a].append(f["age_s"])
        tactics[a][f["tactic"]] += 1
        paths[a][w].append((f["t"], f["position"]))
        shares[a][w] += size
        m_target = mk.get(str(TARGET_HORIZON_S))
        for bk, feat in lean_feats:
            x = ((f.get("skew") or {}).get(bk) or {}).get(feat)
            if m_target is not None and x:
                leaned[(bk, feat, "with" if s * x > 0 else "against")].append(m_target)

    for t in read("taker_v1.jsonl"):
        w = t["window_ts"]
        if w not in ran[CONTROL]:
            continue
        cost = t["entry"] + t["fee"]
        per_window[CONTROL][w] += (1.0 if t["side"] == outcomes[w] else 0.0) - cost
        st = stats[CONTROL]
        st["fills"] += 1
        st["shares"] += 1
        st["fees"] += t["fee"]
        st["notional"] += cost

    # Printed volume per window (recorded from 2026-12-24): what share of it each maker took.
    tape = defaultdict(float)
    for r in read("tape.jsonl"):
        tape[r["window_ts"]] += r["size"]

    arms = []
    for a, desc in ARMS.items():
        maker = a != CONTROL
        mine = sorted(ran[a])
        xs = [per_window[a].get(w, 0.0) for w in mine]
        st, n = stats[a], len(mine)
        total = sum(xs)
        lo, hi = boot_mean_ci(xs)
        taped = [w for w in mine if w in tape]
        ladder = a.rsplit("_", 1) if a.endswith("ms") else None
        arms.append({
            "name": a, "role": "treatment" if maker else "control", "description": desc,
            "units": n, "active_units": sum(1 for x in xs if x != 0.0),
            "fills": int(st["fills"]), "size": round(st["shares"], 1),
            # Dollars put at risk across all fills (price for a buy, 100-price for a sell):
            # a maker fill can be one share or 50, which the fill count hides.
            "notional": round(st["notional"], 2),
            "pnl": round(total, 2),
            "pnl_per_unit": round(total / n, 4) if n else None,
            "pnl_per_unit_ci": [round(lo, 4), round(hi, 4)] if n >= 2 else None,
            "pnl_per_size_c": round(100 * total / st["shares"], 3) if st["shares"] else None,
            # The maker rebate, in bps of notional filled, that would bring this arm to zero.
            # Negative = already profitable. Nothing trades on it.
            "breakeven_rebate_bps": round(-1e4 * total / st["notional"], 1) if st["notional"] and maker else None,
            "roi": round(total / st["notional"], 4) if st["notional"] else None,
            "max_drawdown": round(max_drawdown(xs), 2),
            "edge_at_fill_c": round(st["captured_c"] / st["shares"], 3) if st["shares"] and maker else None,
            "markouts_c": {h: round(sum(v) / len(v), 3)
                           for h, v in sorted(markouts[a].items(), key=lambda kv: int(kv[0])) if v} or None,
            "fees": round(st["fees"], 2),
            "ladder": {"strategy": ladder[0], "latency_ms": int(ladder[1][:-2])} if ladder else None,
            # Dollars; the four parts sum to pnl. Makers pay no fee on this venue.
            "decomposition": {"horizon_s": int(DECOMP_H),
                              **{k: round(st[k + "_c"] / 100.0, 2)
                                 for k in ("spread", "adverse", "carry", "unattributed")}} if maker else None,
            "inventory": inventory(paths[a], mine) if maker else None,
            "fill_stats": {
                "per_unit": round(st["fills"] / n, 3),
                "median_age_s": round(statistics.median(ages[a]), 2),      # time resting before the fill
                "tactics": {k: round(v / st["fills"], 4) for k, v in sorted(tactics[a].items())},
                "tape_share": round(sum(shares[a][w] for w in taped) / sum(tape[w] for w in taped), 5)
                if taped else None} if maker and st["fills"] else None,
        })
    by_name = {r["name"]: r for r in arms}

    by_day: dict[str, dict] = {}
    for a in ARMS:
        for w in ran[a]:
            row = by_day.setdefault(day_of(w), {"date": day_of(w), "pnl": defaultdict(float), "units": Counter()})
            row["pnl"][a] += per_window[a].get(w, 0.0)
            row["units"][a] += 1
    daily = [{**by_day[d], "pnl": {a: round(x, 2) for a, x in by_day[d]["pnl"].items()}} for d in sorted(by_day)]

    comparisons = []
    for a, control in [(a, CONTROL) for a in MAKERS] + list(SKEW_CONTROL.items()):
        both = sorted(ran[a] & ran[control])
        diff = [per_window[a].get(w, 0.0) - per_window[control].get(w, 0.0) for w in both]
        lo, hi = boot_mean_ci(diff)
        n = len(diff)
        verdict = ("collecting" if n < MIN_WINDOWS else "better" if lo > 0 else "worse" if hi < 0
                   else "indistinguishable")
        sessions = [d["units"][a] for d in daily if a in d["units"]]
        comparisons.append({"treatment": a, "control": control, "metric": "pnl_per_window",
                            "diff": round(sum(diff) / n, 4) if n else None,
                            "ci": [round(lo, 4), round(hi, 4)] if n >= 2 else None, "verdict": verdict,
                            **power(diff, statistics.median(sessions) if sessions else 0.0)})
    decided = [c for c in comparisons if c["verdict"] != "collecting"]
    tested = [c for c in comparisons if c["p_value"] is not None]
    bonferroni = 0.05 / len(tested) if tested else None

    def rung(r: dict) -> dict:
        return {"arm": r["name"], "units": r["units"], "fills": r["fills"],
                "pnl_per_unit": r["pnl_per_unit"], "pnl_per_unit_ci": r["pnl_per_unit_ci"]}

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "experiment": "Polymarket BTC 5-minute binaries: taker v1 vs passive makers",
        "venue": "Polymarket", "paper": True, "started": PHASE_STARTED,
        "phase": PHASE, "phase_rule": PHASE_RULE, "previous_phases": PHASES,
        "unit": "window", "min_units_for_verdict": MIN_WINDOWS,
        # Each comparison carries its own verdict once ITS arm has the sample; arms that
        # joined later say "collecting" until they get there.
        "status": "verdict" if decided else "collecting",
        "headline": headline(MIN_WINDOWS if decided else min(len(ran[a] & ran[CONTROL]) for a in MAKERS),
                             decided or comparisons),
        "arms": arms, "comparisons": comparisons, "daily": daily,
        "latency_curve": [
            {"strategy": strat, "markout_horizon_s": 5, "rungs": [
                {"latency_ms": ms, **rung(r), "breakeven_rebate_bps": r["breakeven_rebate_bps"],
                 "pnl": r["pnl"], "markout_c": (r["markouts_c"] or {}).get("5")}
                for ms in LADDER_MS for r in [by_name[f"{strat}_{ms}ms"]]]}
            for strat in ORIGINALS],
        "skew_config": SKEW_CONFIG,
        "skew_sensitivity": [
            {"tilt": t, "sensitivity": k, **rung(r), "markouts_c": r["markouts_c"]}
            for t in TILTS for k in SENSITIVITIES
            for r in [by_name[f"maker_anchored_{t}" + ("" if k == 1.0 else f"_x{k:g}")]]],
        "skew_markouts": [
            {"book": bk, "feature": feat,
             **{side: {"fills": len(ms), "horizon_s": TARGET_HORIZON_S,
                       "markout_c": round(sum(ms) / len(ms), 3) if ms else None}
                for side in ("with", "against") for ms in [leaned[(bk, feat, side)]]}}
            for bk, feat in lean_feats],
        # Many arms against one control: at 5% each, some "better" verdicts are expected by
        # chance, and the headline's best arm is picked after the fact.
        "multiple_comparisons": {
            "tests": len(tested), "alpha": 0.05, "bonferroni_alpha": bonferroni,
            "expected_false_positives": round(0.05 * len(tested), 2),
            "nominal": [f"{c['treatment']} vs {c['control']}" for c in tested if c["p_value"] < 0.05],
            "survive_bonferroni": [f"{c['treatment']} vs {c['control']}" for c in tested
                                   if c["p_value"] < bonferroni]},
        "quote_uptime": quote_uptime(),
        "kill_criteria": KILL, "caveats": CAVEATS,
    }


def headline(n: int, comps: list[dict]) -> str:
    if n < MIN_WINDOWS:
        return (f"Collecting: {n} of {MIN_WINDOWS} settled windows before any arm is scored. "
                "Numbers below are running totals, not results.")
    best = max((c for c in comps if c["ci"] and c["control"] == CONTROL),
               key=lambda c: c["diff"] if c["diff"] is not None else -1e9)
    lo, hi = best["ci"]
    word = {"better": "beats", "worse": "trails", "indistinguishable": "cannot yet be told apart from"}[best["verdict"]]
    return (f"The best scored maker ({best['treatment']}) {word} the original taker by "
            f"${best['diff']:+.3f} per window (95% CI ${lo:+.3f} to ${hi:+.3f}). "
            "Latency-ladder arms are still collecting.")


def write_atomic(path: Path, doc: dict):
    """Never leave a half-written report where the publisher will pick it up."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2))
    tmp.replace(path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", type=Path)
    a = ap.parse_args()
    doc = build()
    print(doc["headline"])
    print(f"{'arm':26} {'fills':>6} {'size':>8} {'pnl':>9} {'$/window':>9} {'95% CI':>19} "
          f"{'spread':>8} {'adverse':>8} {'carry':>8} {'mk5s':>6} {'|pos|':>5}")
    for r in doc["arms"]:
        ci = r["pnl_per_unit_ci"] or [float("nan")] * 2
        d, inv = r["decomposition"] or {}, r["inventory"] or {}
        print(f"{r['name']:26} {r['fills']:>6} {r['size']:>8} {r['pnl']:>9.2f} {r['pnl_per_unit'] or 0:>9.4f} "
              f"[{ci[0]:+.4f},{ci[1]:+.4f}] {d.get('spread', 0):>8.2f} {d.get('adverse', 0):>8.2f} "
              f"{d.get('carry', 0):>8.2f} {(r['markouts_c'] or {}).get('5', '-'):>6} {inv.get('mean_abs', '-'):>5}")
    for c in doc["comparisons"]:
        print(f"  {c['treatment']} - {c['control']}: {c['diff']} {c['ci']} -> {c['verdict']}"
              f"  p={c['p_value']} mde={c['mde']} sessions_to_detect={c['sessions_to_detect']}")
    mc = doc["multiple_comparisons"]
    print(f"{mc['tests']} comparisons: {len(mc['nominal'])} below p=0.05 (about {mc['expected_false_positives']} "
          f"expected by chance), {len(mc['survive_bonferroni'])} survive Bonferroni: {mc['survive_bonferroni']}")
    if a.output:
        write_atomic(a.output, doc)


if __name__ == "__main__":
    main()
