"""Skew re-fit: the slope is recovered, repeated rows buy no certainty, thin logs fail."""
import json
import subprocess
import sys

import numpy as np
import pytest

from research.skew_refit import fit


def test_fit_recovers_the_slope_and_clusters_the_error():
    rng = np.random.default_rng(1)
    x = rng.normal(size=400)
    y = 0.6 * x + rng.normal(size=400)
    beta, se, n, k = fit(x, y, np.arange(400))
    assert beta == pytest.approx(0.6, abs=3 * se) and (n, k) == (400, 400)
    b10, se10, n10, k10 = fit(np.repeat(x, 10), np.repeat(y, 10), np.repeat(np.arange(400), 10))
    assert b10 == pytest.approx(beta) and se10 == pytest.approx(se) and (n10, k10) == (4000, 400)


def test_a_log_too_short_to_fit_exits_non_zero(tmp_path):
    p = tmp_path / "skew.jsonl"
    p.write_text("".join(json.dumps({"t": float(i), "window_ts": 0, "pm": {"mid": 50.0, "micro3": 50.1},
                                     "spot": {"mid": 100.0, "imb20": 0.1}}) + "\n" for i in range(50)))
    r = subprocess.run([sys.executable, "research/skew_refit.py", str(p)], capture_output=True, text=True)
    assert r.returncode != 0 and "not fitted" in r.stdout
