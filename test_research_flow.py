"""Tape flow and fill markouts on hand-built records."""
import json
import subprocess
import sys

import numpy as np
import pytest

from research.fill_markouts import tables
from research.tape_flow import flow

W = 1000


def test_flow_is_signed_bounded_by_the_lookback_and_blank_without_prints(tmp_path):
    tape = [(W + 2, "buy", 30.0), (W + 8, "sell", 10.0), (W + 20, "sell", 5.0)]
    (tmp_path / "tape.jsonl").write_text("".join(
        json.dumps({"t": t, "window_ts": W, "side": s, "price_c": 50, "size": z}) + "\n" for t, s, z in tape))
    d = {"t": np.array([W + 3.0, W + 9.0, W + 16.0, W + 21.0, W + 11.0]), "window_ts": np.full(5, W)}
    out = flow(d, tmp_path / "tape.jsonl")
    assert np.isnan(out["imb_flow5"][0])                            # the lookback starts before the window
    assert out["imb_flow5"][1] == pytest.approx(-1.0)               # only the sell is inside 5s
    assert out["imb_flow10"][4] == pytest.approx(0.5)               # 30 bought, 10 sold
    assert np.isnan(out["imb_flow5"][2])                            # nothing printed: unknown, not zero
    assert out["imb_flow5"][3] == pytest.approx(-1.0)


def _fill(w, remaining, price, tactic, m5):
    return {"window_ts": w, "remaining_s": remaining, "price_c": price, "tactic": tactic, "markouts": {"5": m5}}


def test_tables_bucket_each_fill_once_and_skip_missing_markouts():
    out = tables([_fill(1, 200.0, 50, "rest", 2.0), _fill(2, 30.0, 90, "join", -4.0), _fill(2, 30.0, 90, "join", None)])
    lines = [l.split() for l in out.splitlines() if ".." in l]
    under60 = next(l for l in lines if l[:2] == ["under", "60"] and l[2] == "5s")
    assert under60[3:6] == ["1", "1", "-4.00"]                      # the fill with no markout is not a zero
    everything = next(l for l in lines if l[0] == "all" and l[1] == "5s")
    assert everything[2:5] == ["2", "2", "-1.00"]


def test_no_fills_exits_non_zero(tmp_path):
    (tmp_path / "fills.jsonl").write_text("")
    r = subprocess.run([sys.executable, "research/fill_markouts.py", str(tmp_path)], capture_output=True, text=True)
    assert r.returncode != 0 and "no maker fills" in r.stderr
