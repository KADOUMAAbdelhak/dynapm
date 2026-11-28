"""Supplementary live analysis helpers (live/analyze_campaign_supp.py)."""
import numpy as np
import pandas as pd

from live.analyze_campaign_supp import mde, sign_flip, tier_at, tier_timeline, var_components


def test_sign_flip_exact():
    p, pmin = sign_flip([1.0, 2.0, 3.0, 4.0])          # all positive: only identity and full flip reach |T|
    assert pmin == 2 / 16 and p == 2 / 16
    p, _ = sign_flip([1.0, -1.0, 1.0, -1.0])           # T = 0: every pattern reaches it
    assert p == 1.0
    p, _ = sign_flip([3.0, 1.0, 1.0, 1.0])             # |T|=1.5; patterns with |mean| >= 1.5: (+,+,+,+),(-,-,-,-),(+,+,+,-)... count
    flips = [abs(np.mean(np.array(s) * [3, 1, 1, 1])) for s in __import__("itertools").product((1, -1), repeat=4)]
    assert p == np.mean([f >= 1.5 - 1e-12 for f in flips])


def test_var_components_balanced():
    d = pd.DataFrame(dict(segment=["a"] * 3 + ["b"] * 3, diff=[1, 2, 3, 11, 12, 13]))
    s2s, s2w, R = var_components(d)
    assert R == 3 and s2w == 1.0
    assert abs(s2s - (3 * 50 - 1) / 3) < 1e-12          # MSB = 3 * var([2, 12]) = 150


def test_mde_scales_with_design():
    m4, se4 = mde(1.0, 1.0, 4, 5, dist="z")
    m12, se12 = mde(1.0, 1.0, 12, 2, dist="z")
    assert abs(se4 - np.sqrt(1 / 4 + 1 / 20)) < 1e-12 and se12 < se4 and m12 < m4
    assert mde(1.0, 1.0, 4, 5, dist="t")[0] > m4


def test_tier_timeline():
    ev = [{"event": "move", "service": "frontend", "ok": True, "wall": 10.0, "to": "edge"},
          {"event": "move", "service": "cart", "ok": True, "wall": 5.0, "to": "edge"},
          {"event": "move", "service": "frontend", "ok": True, "wall": 20.0, "to": "cloud"}]
    tl = tier_timeline(ev, "frontend")
    assert tier_at(tl, 0) == "cloud" and tier_at(tl, 10) == "edge" and tier_at(tl, 25) == "cloud"
