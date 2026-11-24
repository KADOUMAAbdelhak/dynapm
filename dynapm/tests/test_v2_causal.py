"""Look-ahead tests for DynAPM v2: nothing decided at time t may depend on data after t.

Each test perturbs every raw value after a cut slot t* and checks that features,
forecasts, training sets, skill scores, selector choices, drift alarms, retraining
times and committed profiles at or before t* are unchanged. The global model is
tested for fold separation and for training only on rows whose truth matured.
"""
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from dynapm.v2 import candidates as C, policy as P, simulate as S
from dynapm.v2.arrays import build_arrays, DAY

REPO = Path(__file__).resolve().parents[2]
KEY = ("Materna-Trace-1", "143")
pytestmark = pytest.mark.skipif(not (REPO / "data/raw" / KEY[0] / f"{KEY[1]}.csv").exists(),
                                reason="development VM raw data not available")


@pytest.fixture(scope="module")
def pair():
    from dynapm.eval.replay import prepare_vm_inputs
    inp = prepare_vm_inputs(*KEY, repo_root=REPO, with_predictors=False, with_residuals=False)
    a = build_arrays(inp, KEY)
    cut = a.stream_first + 6 * DAY                       # six days into streaming
    frame = inp.frame.copy()
    later = frame.index > a.time(cut)
    rng = np.random.default_rng(1)
    for col in ("CPU usage [%]", "Memory usage [%]"):
        frame.loc[later, col] = rng.uniform(0, 100, later.sum())
    b = build_arrays(replace(inp, frame=frame), KEY)
    return a, b, cut


def test_features_and_fixed_forecasts_are_future_invariant(pair):
    a, b, cut = pair
    slots = np.arange(a.stream_first, cut + 1, 12)
    np.testing.assert_array_equal(C.features(a, slots), C.features(b, slots))
    for name in C.FIXED:
        for r in ("cpu", "mem"):
            fa = [C.fixed_forecast(a, int(s), name, r) for s in slots]
            fb = [C.fixed_forecast(b, int(s), name, r) for s in slots]
            np.testing.assert_array_equal(np.array(fa, float), np.array(fb, float))


def test_training_rows_only_matured_origins():
    origins = np.arange(0, 2000, 12)
    rows = C.training_rows(origins, 1000)
    assert (rows + DAY <= 1000).all() and len(rows) == ((origins + DAY) <= 1000).sum()


def test_truth_access_refused_before_horizon(pair):
    a, _, _ = pair
    o = a.stream_first
    with pytest.raises(ValueError):
        a.truth(o, o + DAY - 1, "cpu")
    a.truth(o, o + DAY, "cpu")


@pytest.mark.parametrize("policy", ["never", "daily", "drift", "incremental"])
def test_local_learner_and_retraining_are_future_invariant(pair, policy):
    a, b, cut = pair
    pa, pb = P.prepare(a), P.prepare(b)
    ma, qa, la = P.run_local(pa, "lgbm", policy)
    mb, qb, lb = P.run_local(pb, "lgbm", policy)
    before = pa.D <= cut
    for r in ("cpu", "mem"):
        np.testing.assert_array_equal(ma[r][before], mb[r][before])
        np.testing.assert_array_equal(qa[r][before], qb[r][before])
    ra = [s for s in la["retrain_slots"] if s <= cut]
    rb = [s for s in lb["retrain_slots"] if s <= cut]
    assert ra == rb


@pytest.mark.parametrize("per_field", [False, True])
def test_skill_selection_and_commits_are_future_invariant(pair, per_field):
    a, b, cut = pair
    pa, pb = P.prepare(a), P.prepare(b)
    fa = dict(pa.fixed); fb = dict(pb.fixed)
    ma, qa, _ = P.run_local(pa, "lgbm", "drift"); mb, qb, _ = P.run_local(pb, "lgbm", "drift")
    fa["lgbm_local"] = {r: (ma[r], qa[r]) for r in ma}; fb["lgbm_local"] = {r: (mb[r], qb[r]) for r in mb}
    cfg = P.GateConfig(K=24, margin=0.0, n_min=6, per_field=per_field)
    ra, sa = P.gated_replay(pa, fa, cfg)
    rb, sb = P.gated_replay(pb, fb, cfg)
    ca = [c for c in sa["chosen"] if c[0] <= cut]
    cb = [c for c in sb["chosen"] if c[0] <= cut]
    assert ca == cb and len(ca) > 0
    assert [c for c in ra.commits if c[0] <= cut] == [c for c in rb.commits if c[0] <= cut]


def test_profiles_read_before_cut_are_future_invariant(pair):
    a, b, cut = pair
    pa, pb = P.prepare(a), P.prepare(b)
    cfg = P.GateConfig(K=24, margin=0.0, n_min=6)
    ra, _ = P.gated_replay(pa, dict(pa.fixed), cfg)
    rb, _ = P.gated_replay(pb, dict(pb.fixed), cfg)
    n = int((a.reads <= cut).sum())
    nb = int((b.reads <= cut).sum())
    k = min(n, nb)
    assert k > 0 and ra.fields_at_reads[:k] == rb.fields_at_reads[:k]


def test_baselines_unaffected_by_future_values_before_cut(pair):
    a, b, cut = pair
    for m in ("pw_6h", "static_24h"):
        ra, rb = S.baseline(a, m), S.baseline(b, m)
        k = min(int((a.reads <= cut).sum()), int((b.reads <= cut).sum()))
        assert ra.fields_at_reads[:k] == rb.fields_at_reads[:k]


# ---------------------------------------------------------------- global model
def _synthetic_items(n=20, hours=24 * 20, seed=0):
    from dynapm.v2.global_model import Compact, fold_of
    rng = np.random.default_rng(seed)
    items = []
    for i in range(n):
        t = np.arange(hours, dtype=np.int64) * 60 + 10_000_000
        X = rng.normal(size=(hours, 6)).astype(np.float32)
        tr = {r: (rng.uniform(0, 50, hours), rng.uniform(50, 100, hours)) for r in ("cpu", "mem")}
        base = {r: (rng.uniform(0, 50, hours), rng.uniform(50, 100, hours)) for r in ("cpu", "mem")}
        pae = {r: np.abs(base[r][1] - tr[r][1]) for r in ("cpu", "mem")}
        items.append(Compact(("g", str(i)), "g", fold_of(str(i)), t, np.ones(hours, bool), X, base, tr, pae))
    return items


@pytest.mark.parametrize("policy", ["never", "daily", "drift", "drift_inst"])
def test_global_cross_fitting_is_causal_and_fold_separated(policy):
    from dynapm.v2.global_model import run_fold, DAY_MIN
    items = _synthetic_items()
    tau0 = int(items[0].t[0]) + 7 * DAY_MIN
    end = int(items[0].t[-1])
    cut = tau0 + 5 * DAY_MIN
    pa, la = run_fold(items, 0, policy, tau0=tau0, end=end, threads=1, params=dict(n_estimators=20))
    # Perturb (1) every row whose truth matures after the cut and (2) all features after the cut.
    rng = np.random.default_rng(5)
    pert = []
    for c in items:
        late = c.t + DAY_MIN > cut
        X = c.X.copy(); X[c.t > cut] = rng.normal(size=((c.t > cut).sum(), X.shape[1]))
        truth = {r: tuple(np.where(late, rng.uniform(0, 100, len(c.t)), v) for v in c.truth[r]) for r in c.truth}
        pae = {r: np.where(late, rng.uniform(0, 50, len(c.t)), c.persist_ae[r]) for r in c.persist_ae}
        pert.append(replace(c, X=X, truth=truth, persist_ae=pae))
    pb, lb = run_fold(pert, 0, policy, tau0=tau0, end=end, threads=1, params=dict(n_estimators=20))
    for c in items:
        if c.fold != 0:
            assert c.key not in pa                           # only fold-0 instances are served
            continue
        sel = c.t <= cut
        for r in ("cpu", "mem"):
            np.testing.assert_allclose(pa[c.key][r][0][sel], pb[c.key][r][0][sel], equal_nan=True)
            np.testing.assert_allclose(pa[c.key][r][1][sel], pb[c.key][r][1][sel], equal_nan=True)
            assert np.isnan(pa[c.key][r][0][c.t < tau0]).all()   # nothing served before first training
    assert [t for t in la["retrain_times"] if t <= cut] == [t for t in lb["retrain_times"] if t <= cut]


def test_global_training_pool_excludes_served_fold():
    from dynapm.v2.global_model import run_fold, DAY_MIN
    items = _synthetic_items()
    tau0 = int(items[0].t[0]) + 7 * DAY_MIN
    # Make fold-0 instances' own rows absurd: if they leaked into training, fold-0 predictions change.
    _, la = run_fold(items, 0, "never", tau0=tau0, end=tau0 + DAY_MIN, threads=1, params=dict(n_estimators=20))
    pooled = sum(1 for c in items if c.fold != 0)
    assert la["n_pool"] == pooled and la["n_served"] == len(items) - pooled
    altered = [replace(c, truth={r: (v[0] * 1000, v[1] * 1000) for r, v in c.truth.items()}) if c.fold == 0 else c
               for c in items]
    pa, _ = run_fold(items, 0, "never", tau0=tau0, end=tau0 + DAY_MIN, threads=1, params=dict(n_estimators=20))
    pb, _ = run_fold(altered, 0, "never", tau0=tau0, end=tau0 + DAY_MIN, threads=1, params=dict(n_estimators=20))
    for k in pa:
        for r in ("cpu", "mem"):
            np.testing.assert_allclose(pa[k][r][0], pb[k][r][0], equal_nan=True)


def test_global_first_version_ignores_rows_maturing_after_training():
    """Rows whose 24 h truth completes after tau0 must not influence the tau0 model."""
    from dynapm.v2.global_model import run_fold, DAY_MIN
    items = _synthetic_items()
    tau0 = int(items[0].t[0]) + 7 * DAY_MIN
    end = int(items[0].t[-1])
    pa, _ = run_fold(items, 0, "never", tau0=tau0, end=end, threads=1, params=dict(n_estimators=20))
    rng = np.random.default_rng(9)
    pert = [replace(c, truth={r: tuple(np.where(c.t + DAY_MIN > tau0, rng.uniform(0, 100, len(c.t)), v)
                                       for v in c.truth[r]) for r in c.truth}) for c in items]
    pb, _ = run_fold(pert, 0, "never", tau0=tau0, end=end, threads=1, params=dict(n_estimators=20))
    for k in pa:
        for r in ("cpu", "mem"):
            np.testing.assert_allclose(pa[k][r][1], pb[k][r][1], equal_nan=True)



def test_global_scaled_mode_is_causal():
    """Bootstrap standardisation must not open a path for later data into earlier predictions."""
    from dynapm.v2.global_model import run_fold, DAY_MIN
    from dynapm.v2.candidates import feature_names
    nf = len(feature_names())
    items = []
    for c in _synthetic_items():
        rng = np.random.default_rng(int(c.key[1]))
        items.append(replace(c, X=rng.normal(size=(len(c.t), nf)).astype(np.float32),
                             scale={"cpu": (20.0, 5.0), "mem": (60.0, 10.0)}))
    tau0 = int(items[0].t[0]) + 7 * DAY_MIN
    end = int(items[0].t[-1]); cut = tau0 + 4 * DAY_MIN
    pa, _ = run_fold(items, 0, "daily", tau0=tau0, end=end, threads=1, params=dict(n_estimators=20), scale=True)
    rng = np.random.default_rng(3)
    pert = [replace(c, truth={r: tuple(np.where(c.t + DAY_MIN > cut, rng.uniform(0, 100, len(c.t)), v) for v in c.truth[r])
                              for r in c.truth}) for c in items]
    pb, _ = run_fold(pert, 0, "daily", tau0=tau0, end=end, threads=1, params=dict(n_estimators=20), scale=True)
    for c in items:
        if c.fold == 0:
            sel = c.t <= cut
            np.testing.assert_allclose(pa[c.key]["cpu"][1][sel], pb[c.key]["cpu"][1][sel], equal_nan=True)


def test_global_instance_drift_with_zero_threshold_equals_daily():
    """With inst_frac=0 and a 24 h gap the instance-level trigger must retrain exactly daily."""
    from dynapm.v2.global_model import run_fold, DAY_MIN
    items = _synthetic_items()
    tau0 = int(items[0].t[0]) + 7 * DAY_MIN
    end = int(items[0].t[-1])
    kw = dict(tau0=tau0, end=end, threads=1, params=dict(n_estimators=20))
    pa, la = run_fold(items, 0, "daily", **kw)
    pb, lb = run_fold(items, 0, "drift_inst", inst_frac=0.0, min_gap_h=24, **kw)
    assert la["retrain_times"] == lb["retrain_times"]
    for k in pa:
        for r in ("cpu", "mem"):
            np.testing.assert_allclose(pa[k][r][1], pb[k][r][1], equal_nan=True)


def test_global_instance_drift_respects_minimum_gap():
    """Retrainings under the instance-level trigger are at least the minimum gap apart."""
    from dynapm.v2.global_model import run_fold, DAY_MIN
    items = _synthetic_items(hours=24 * 30)
    tau0 = int(items[0].t[0]) + 7 * DAY_MIN
    end = int(items[0].t[-1])
    kw = dict(tau0=tau0, end=end, threads=1, params=dict(n_estimators=20), inst_frac=0.0, min_gap_h=24)
    _, la = run_fold(items, 0, "drift_inst", **kw)
    assert len(la["retrain_times"]) > 3
    assert all(b - a >= DAY_MIN for a, b in zip(la["retrain_times"], la["retrain_times"][1:]))


def test_random_switch_control_matches_switch_count_and_is_reproducible(pair):
    """The random-switch control makes exactly the gate's switch count and is seeded by instance."""
    a, _, _ = pair
    pa = P.prepare(a, ewma_half_life_days=1.0)
    cfg = P.GateConfig(K=168, margin=0.0, n_min=72, rule="dominance")
    fc = {n: pa.fixed[n] for n in ("persist", "weekly", "blend", "ewma")}
    _, sel = P.gated_replay(pa, fc, cfg)
    ra = P.random_switch_scores(pa, fc, cfg, sel["switches"], draws=2)
    rb = P.random_switch_scores(pa, fc, cfg, sel["switches"], draws=2)
    assert ra == rb
    want = sum(min(n, len(pa.commits)) for n in sel["switches"].values())
    assert 0 < ra["switches"] <= want              # a drawn slot is skipped only if one candidate is available
    assert ra["switches"] >= want - 1
