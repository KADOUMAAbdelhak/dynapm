"""Live campaign analysis (live/analyze_campaign.py): request reconstruction and inference helpers."""
from pathlib import Path

import numpy as np
import pandas as pd

from live.analyze_campaign import (boot_p, bootstrap, estimate, holm, integrate, paired, request_steps,
                                   shipped_requests, value_at)

REPO = Path(__file__).resolve().parents[2]


def test_shipped_requests_from_burstable_manifest():
    s = shipped_requests((REPO / "live/k8s/online-boutique-burstable.yaml").read_text())
    assert len(s) == 11
    assert s["adservice"] == (200.0, 180.0) and s["frontend"] == (100.0, 64.0)
    assert "redis-cart" in s


def test_request_steps_resize_and_move():
    shipped = {"a": (100.0, 64.0)}
    ev = [{"event": "resize", "service": "a", "ok": True, "cpu_m": 50, "mem_mi": 32, "wall": 10.0},
          {"event": "move", "service": "a", "ok": True, "ready_s": 5.0, "wall": 40.0},      # new pod from 35 s
          {"event": "resize", "service": "a", "ok": True, "cpu_m": 60, "mem_mi": 32, "wall": 41.0}]
    st = request_steps(ev, shipped, 0.0)["a"]
    # 0-10: 100, 10-35: 50, 35-41: 100, 41-100: 60
    assert integrate(st, 0.0, 100.0, 1) == 100 * 10 + 50 * 25 + 100 * 6 + 60 * 59
    assert integrate(st, 20.0, 30.0, 1) == 500
    assert value_at(st, 5.0, 1) == 100 and value_at(st, 36.0, 1) == 100 and value_at(st, 99.0, 1) == 60


def _diffs(values):
    return pd.DataFrame([dict(segment=s, rep=r, diff=v) for s, vs in values.items() for r, v in enumerate(vs, 1)])


def test_estimate_is_mean_of_segment_means():
    d = _diffs({"x": [1, 1, 1, 1, 1], "y": [0, 0, 0, 0, 4]})
    assert abs(estimate(d) - (1 + 0.8) / 2) < 1e-12


def test_bootstrap_constant_and_seeded():
    d = _diffs({"x": [2] * 5, "y": [2] * 5})
    th = bootstrap(d, 200, 1)
    assert np.all(th == 2) and boot_p(th) == 1 / 200
    d2 = _diffs({"x": [1, -1, 2, 0, 1], "y": [-3, 1, 0, 2, 1], "z": [0, 0, 1, -1, 0]})
    assert np.array_equal(bootstrap(d2, 300, 7), bootstrap(d2, 300, 7))
    p = boot_p(bootstrap(d2, 2000, 7))
    assert 0.2 < p <= 1.0


def test_holm():
    adj = holm({"a": 0.01, "b": 0.04, "c": 0.03, "d": 0.5})
    assert adj == {"a": 0.04, "c": 0.09, "b": 0.09, "d": 0.5}


def test_paired_sign_and_pairing():
    df = pd.DataFrame([dict(segment="s", rep=1, method="dynapm-v2", m=1.0),
                       dict(segment="s", rep=1, method="static-appd", m=3.0),
                       dict(segment="s", rep=1, method="pw-6h", m=0.5)])
    assert paired(df, "m", "static-appd")["diff"].tolist() == [-2.0]
    assert paired(df, "m", "pw-6h")["diff"].tolist() == [0.5]
