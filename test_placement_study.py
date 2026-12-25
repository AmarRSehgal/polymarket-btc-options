"""Placement study: the fill rule matches paper_venue, walls are timed from onset, thin data says so."""
import json
import subprocess
import sys

import numpy as np
import pytest

from research import placement_study as ps

W = 1000


def book(t, bid_size=100.0, wall=20.0):
    bids = [[50, bid_size], [49, wall]] + [[48 - i, 20.0] for i in range(8)]
    asks = [[52 + i, 20.0] for i in range(10)]
    return (W + t, bids, asks)


def tape(*prints):
    by = {}
    for t, side, price, size in prints:
        by.setdefault(side, []).append((W + t, price, size))
    return {W: {s: np.array(v).T for s, v in by.items()}}


def buy_order(tp):
    return next(o for o in ps.orders({W: [book(0), book(11), book(15)]}, tp) if o["queue"] == 100.0)


def test_a_print_at_the_price_must_clear_the_queue_first():
    assert buy_order(tape((1, "sell", 50, 100.0)))["fill_t"] is None
    assert buy_order(tape((1, "sell", 50, 60.0), (2, "sell", 50, 60.0)))["fill_t"] == W + 2


def test_a_print_through_the_price_fills_and_the_markout_is_signed():
    o = buy_order(tape((1, "sell", 49, 1.0), (2, "buy", 52, 500.0)))
    assert o["fill_t"] == W + 1
    assert o["markout"][10] == pytest.approx(1.0)       # mid 51 against a 50 bid
    assert np.isnan(o["markout"][5])                    # no snapshot near +5s : no markout, not a stale one


def test_orders_too_late_to_be_followed_and_extreme_prices_are_skipped():
    late = [(W + 280, *book(0)[1:])]
    assert ps.orders({W: late}, {}) == []
    t, bids, asks = book(0)
    assert all(o["queue"] != 7.0 for o in ps.orders({W: [(t, [[3, 7.0]] + bids[1:], asks)]}, {}))


def test_wall_is_timed_from_onset_and_a_pulled_wall_is_not_called_traded():
    snaps = [book(0), book(1, wall=500.0), book(2, wall=500.0), book(6, wall=10.0), book(11, wall=10.0)]
    wl = ps.walls({W: snaps}, tape((3, "sell", 49, 5.0)))
    assert len(wl) == 1                                 # seen at t=1 and t=2, counted once
    assert wl[0]["alive"] == {5: False, 10: False} and wl[0]["traded"] == {5: False, 10: False}


def test_bootstrap_resamples_windows_not_rows():
    est, lo, hi, k = ps.boot([1] * 1000 + [2] * 1000, [1.0] * 1000 + [0.0] * 1000)
    assert (est, k) == (0.5, 2) and lo == 0.0 and hi == 1.0     # two windows: no certainty from 2,000 rows


def test_thin_sample_is_flagged_and_empty_data_fails(tmp_path):
    out = ps.report({W: [book(0), book(10)]}, {})
    assert "TOO THIN" in out and "Under 5 sessions" in out
    (tmp_path / "skew.jsonl").write_text(json.dumps({"t": 1.0, "window_ts": 0, "pm": {}}) + "\n")
    (tmp_path / "tape.jsonl").write_text("")
    r = subprocess.run([sys.executable, "research/placement_study.py", str(tmp_path)], capture_output=True, text=True)
    assert r.returncode != 0 and "nothing to study" in r.stderr
