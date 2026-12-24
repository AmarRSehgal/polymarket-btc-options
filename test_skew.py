"""Book skew: the two measures, and what the skew arms do with them."""
import json

import numpy as np
import pytest

from paper_ab import MakerArm
from maker import MakerParams
from skew import PM_DEPTH, features, imbalance, microprice, sorted_levels

BIDS = [(49.0, 300.0), (48.0, 100.0), (47.0, 100.0)]
ASKS = [(51.0, 100.0), (52.0, 100.0), (53.0, 300.0)]


def test_imbalance_is_signed_toward_the_heavier_side_and_depth_matters():
    assert imbalance(BIDS, ASKS, 1) == pytest.approx(0.5)       # 300 bid vs 100 offered
    assert imbalance(BIDS, ASKS, 3) == pytest.approx(0.0)       # level three evens it out
    assert imbalance([], [], 1) is None


def test_microprice_leans_toward_the_thin_side():
    assert microprice(BIDS, ASKS, 1) == pytest.approx(50.5)     # mid 50, asks are thin
    assert microprice(BIDS, ASKS, 3) == pytest.approx(50.0)
    assert 49.0 < microprice(BIDS, ASKS, 1) < 51.0              # never outside the touch


def test_features_and_polymarket_book_ordering():
    f = features(sorted_levels({47: 100.0, 49: 300.0, 48: 100.0}, True),
                 sorted_levels({53: 300.0, 51: 100.0, 52: 100.0}, False), (1, 3))
    assert f == {"mid": 50.0, "imb1": pytest.approx(0.5), "micro1": pytest.approx(50.5),
                 "imb3": pytest.approx(0.0), "micro3": pytest.approx(50.0)}
    assert features([], ASKS) == {}


def _seeded(arm, mid_c=50.0, model_p=0.5):
    for t in range(0, 30, 2):
        arm.fair_value(float(t), mid_c, model_p)
    return arm.fair_value(30.0, mid_c, model_p)


def test_micro_arm_quotes_around_the_microprice():
    arm = MakerArm("maker_micro", "micro", MakerParams())
    arm.ctx_pm = {f"micro{PM_DEPTH}": 50.4}
    assert arm.fair_value(0.0, 50.0, None) == 50.4
    arm.ctx_pm = {}
    assert arm.fair_value(0.0, 50.0, None) is None              # no book, no quote


def test_pm_tilt_moves_anchored_fair_value_by_microprice_minus_mid():
    plain = MakerArm("a", "anchored", MakerParams())
    tilted = MakerArm("b", "anchored", MakerParams(), pm_tilt=True)
    tilted.ctx_pm = {f"micro{PM_DEPTH}": 50.4}
    assert _seeded(tilted) - _seeded(plain) == pytest.approx(0.4)


def test_evaluator_recovers_a_planted_slope_out_of_sample(tmp_path):
    from research.skew_eval import evaluate, load
    rng = np.random.default_rng(0)
    n, mid, rows = 6000, 50_000.0, []
    imb = np.clip(np.cumsum(rng.normal(0, 0.05, n)) * 0.2, -0.9, 0.9)
    for i in range(n):
        rows.append({"t": i * 0.25, "mid": mid, "imb20": float(imb[i]), "micro20": mid})
        mid *= 1 + (0.02 * imb[i] + rng.normal(0, 0.02)) * 1e-4     # 0.02 bps per tick per unit
    path = tmp_path / "s.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows))
    r = next(x for x in evaluate(load(str(path))["spot"], bps=True) if x["feature"] == "imb20" and x["h"] == 1)
    assert r["slope"] == pytest.approx(0.08, rel=0.35)          # four ticks a second
    assert r["oos_r2"] > 0 and r["hit"] > 0.5
