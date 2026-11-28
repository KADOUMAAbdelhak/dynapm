"""Campaign 2 segment rule (live/select_segments2.py): nested extension of the campaign 1 rule."""
import numpy as np

import live.select_segments2 as S2


def _p(key, vol, tier, shift):
    return dict(source="google-e", key=key, vol=vol, tier=tier, tier_start=0, cpu=np.array([shift]))


def test_choose_nested_and_disjoint(monkeypatch):
    # regime() stubbed: the "shift" is the first cpu value; every instance has a fitting window
    monkeypatch.setattr(S2, "regime", lambda cpu: (float(cpu[0]), 9, 0))
    el = [_p(f"l{i}", v, "low", s) for i, (v, s) in enumerate([(1.0, 1), (1.1, 2), (0.9, 3), (1.5, 4), (0.2, 50)])]
    el += [_p(f"m{i}", v, "medium", s) for i, (v, s) in enumerate([(5.0, 5), (5.2, 6), (4.9, 7), (6.0, 8), (5.05, 40)])]
    el += [_p(f"h{i}", v, "high", s) for i, (v, s) in enumerate([(9.0, 9), (9.5, 10), (8.0, 11), (12.0, 99), (9.2, 30)])]
    ch = S2.choose(el, el, k=3, r=3)
    roles = {c["role"]: c["p"]["key"] for c in ch}
    # campaign 1 picks: tier medians are 1.0, 5.05, 9.2
    assert roles["tier-low-1"] == "l0" and roles["tier-medium-1"] == "m4" and roles["tier-high-1"] == "h4"
    assert roles["regime-shift-1"] == "h3"                      # largest shift (99) among the rest
    # calibration: pooled median vol among the rest; never a measured pick
    cal = roles["calibration"]
    assert cal not in [v for k, v in roles.items() if k != "calibration"]
    assert len(ch) == 3 * 3 + 3 + 1 and len(set(roles.values())) == len(roles)
    # regime-shift-2/3 are the next largest shifts among instances not chosen
    assert roles["regime-shift-2"] == "l4"                      # shift 50
