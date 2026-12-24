"""ab_report on a hand-built record: the arithmetic of the desk statistics, and failing closed."""
import json

import pytest

import ab_report

W = 1_800_000_000 - 1_800_000_000 % 300
ARM = "maker_mid"


def _write(tmp_path, fills, outcome="up"):
    rows = {"windows.jsonl": [{"window_ts": W, "arms": ["taker_v1", ARM], "spot": "composite"}],
            "settlements.jsonl": [{"window_ts": W, "outcome": outcome}],
            "fills.jsonl": fills,
            "tape.jsonl": [{"window_ts": W, "size": 100.0}]}
    for name, rs in rows.items():
        (tmp_path / name).write_text("".join(json.dumps(r) + "\n" for r in rs))


def _fill(t, side, price, size, position, mid, m5):
    return {"arm": ARM, "window_ts": W, "t": W + t, "side": side, "price_c": price, "size": size,
            "tactic": "join", "fv_at_place_c": price, "age_s": 2.0, "mid_c": mid, "position": position,
            "markouts": {"5": m5, "10": None, "30": None, "60": None}}


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(ab_report, "DATA", tmp_path)
    monkeypatch.setattr(ab_report, "DOWNTIME", tmp_path / "none.json")
    return tmp_path


def test_decomposition_sums_to_pnl(data):
    # Buy 10 at 40 with the mid at 41 (1c of spread), mid 39 five seconds on (2c adverse),
    # settles Up (61c of carry from 39). A second fill with no markout is unattributed.
    _write(data, [_fill(100, "buy", 40, 10.0, 10.0, 41.0, -1.0),
                  _fill(200, "sell", 45, 10.0, 0.0, None, None)])
    arm = next(r for r in ab_report.build()["arms"] if r["name"] == ARM)
    d = arm["decomposition"]
    assert (d["spread"], d["adverse"], d["carry"], d["unattributed"]) == (0.10, -0.20, 6.10, -5.50)
    assert d["spread"] + d["adverse"] + d["carry"] + d["unattributed"] == pytest.approx(arm["pnl"])


def test_inventory_is_time_weighted(data):
    # At the 10-share limit from t=100 to t=200, flat otherwise: a third of the window.
    _write(data, [_fill(100, "buy", 40, 10.0, 10.0, 41.0, 0.0), _fill(200, "sell", 45, 10.0, 0.0, 44.0, 0.0)])
    arm = next(r for r in ab_report.build()["arms"] if r["name"] == ARM)
    assert arm["inventory"] == {"mean_abs": 3.333, "max_abs": 10.0, "limit": 10.0,
                                "time_at_limit": 0.3333, "settled_abs": 0.0}
    assert arm["fill_stats"]["tape_share"] == 0.2


def test_position_open_at_the_close_is_counted_as_settled(data):
    _write(data, [_fill(240, "buy", 40, 5.0, 5.0, 41.0, 0.0)])
    arm = next(r for r in ab_report.build()["arms"] if r["name"] == ARM)
    assert arm["inventory"]["settled_abs"] == 5.0 and arm["inventory"]["mean_abs"] == 1.0


def test_power():
    diff = [1.0, -1.0] * 50                       # mean 0: nothing to detect, however long it runs
    assert ab_report.power(diff, 72)["sessions_to_detect"] is None
    p = ab_report.power([x + 0.5 for x in diff], 72)
    assert p["p_value"] < 0.001 and p["sessions_to_detect"] == 0
    assert ab_report.power([x + 0.05 for x in diff], 72)["sessions_to_detect"] == 43   # ceil((3168 - 100) / 72)
    assert ab_report.power([0.3], 72) == {"p_value": None, "mde": None, "sessions_to_detect": None}


def test_no_settled_windows_writes_nothing(data, monkeypatch, tmp_path):
    out = tmp_path / "out" / "report.json"
    out.parent.mkdir()
    out.write_text("previous good report")
    monkeypatch.setattr("sys.argv", ["ab_report.py", "--output", str(out)])
    with pytest.raises(SystemExit) as e:
        ab_report.main()
    assert e.value.code and out.read_text() == "previous good report"


def test_torn_line_is_skipped_and_output_is_replaced_whole(data, tmp_path):
    _write(data, [_fill(100, "buy", 40, 10.0, 10.0, 41.0, -1.0)])
    with open(data / "fills.jsonl", "a") as f:
        f.write('{"arm": "maker_mid", "window_ts"')            # the runner died mid-write
    out = tmp_path / "report.json"
    ab_report.write_atomic(out, ab_report.build())
    assert json.loads(out.read_text())["arms"][1]["fills"] == 1
    assert not list(tmp_path.glob("*.tmp"))
