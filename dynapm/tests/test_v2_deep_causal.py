"""Look-ahead tests for the modern-baseline stage (addendum F3): nothing decided at t may depend
on data after t, training uses only other-fold origins whose truth had elapsed, and a version
trained at tau serves only decisions at or after tau."""
import numpy as np
import pytest

from dynapm.v2 import deep as Dp

DAY = 288


def _item(key, fold, n_days=28, seed=0, group="g"):
    rng = np.random.default_rng(seed)
    G = n_days * DAY
    vals = {r: (50 + 10 * np.sin(np.arange(G) / 40) + rng.normal(0, 2, G)).astype(np.float32) for r in ("cpu", "mem")}
    D = np.arange(9 * DAY, G - DAY, 12)
    t = (D * 5).astype(np.int64)
    is_origin = np.ones(len(D), bool)
    is_commit = (D % 72) == 0
    base, truth = {}, {}
    for r in ("cpu", "mem"):
        v = vals[r]
        base[r] = (np.array([v[s - DAY + 1:s + 1].mean() for s in D]), np.array([np.quantile(v[s - DAY + 1:s + 1], .95) for s in D]))
        truth[r] = (np.array([v[s + 1:s + DAY + 1].mean() for s in D]), np.array([np.quantile(v[s + 1:s + DAY + 1], .95) for s in D]))
    scale = {r: (float(vals[r][:7 * DAY].mean()), float(vals[r][:7 * DAY].std())) for r in ("cpu", "mem")}
    return Dp.DeepItem((group, key), group, fold, vals, D, t, is_origin, is_commit, base, truth, scale)


def _perturb_after(item, slot):
    import copy
    it = copy.deepcopy(item)
    for r in it.values:
        it.values[r][slot + 1:] += 1000.0
    return it


def test_windows_are_future_invariant():
    it = _item("a", 0)
    rows = np.arange(0, len(it.D), 7)
    cut = int(it.D[rows[len(rows) // 2]])
    early = rows[it.D[rows] <= cut]
    a = Dp.windows(it, early)
    b = Dp.windows(_perturb_after(it, cut), early)
    assert np.array_equal(a, b)


def test_fm_contexts_are_future_invariant():
    it = _item("a", 0)
    rows = np.flatnonzero(it.is_commit)
    cut = int(it.D[rows[len(rows) // 2]])
    early = rows[it.D[rows] <= cut]
    for r in ("cpu", "mem"):
        a = Dp.fm_contexts(it, early, r)
        b = Dp.fm_contexts(_perturb_after(it, cut), early, r)
        assert np.array_equal(a, b, equal_nan=True)
        assert a.shape[1] == Dp.FM_CONTEXT


def test_training_rows_other_folds_and_matured_only():
    items = [_item(f"i{k}", k % 5, seed=k) for k in range(10)]
    tau = int(items[0].t[0] + 6 * 24 * 60)
    X, Y, G = Dp.training_set(items, fold=0, tau=tau, cap=10**6, seed=1)
    parts = [it for it in items if it.fold != 0 and (it.is_origin & (it.t + Dp.DAY_MIN <= tau)).any()]
    assert len(np.unique(G)) == len(parts)
    expected = sum(int((it.is_origin & (it.t + Dp.DAY_MIN <= tau)).sum()) for it in parts)
    assert len(Y) == expected
    assert all(it.fold != 0 for it in parts)


def test_training_cap_is_seeded():
    items = [_item(f"i{k}", k % 5, seed=k) for k in range(10)]
    tau = int(items[0].t[-1])
    a = Dp.training_set(items, 0, tau, cap=500, seed=3)
    b = Dp.training_set(items, 0, tau, cap=500, seed=3)
    assert len(a[0]) == 500 and np.array_equal(a[0], b[0])


def test_version_serves_only_after_its_training_time():
    pytest.importorskip("torch")
    items = [_item(f"i{k}", k % 5, seed=k) for k in range(10)]
    start = min(int(it.t.min()) for it in items); end = max(int(it.t.max()) for it in items)
    tau0 = (start + 3 * Dp.DAY_MIN) // 60 * 60
    cfg = dict(lr=1e-3)
    p, log = Dp.run_fold(items, 0, "dlinear", cfg, "weekly", tau0=tau0, end=end, cap=2000, seed=5, device="cpu")
    taus = Dp.schedule("weekly", tau0, end)
    served = [it for it in items if it.fold == 0]
    for it in served:
        filled = np.isfinite(p[it.key]["cpu"][1])
        assert not filled[it.t < tau0].any()            # nothing before the first training time
        assert not filled[~it.is_commit].any()          # forecasts only at commit slots
    # a perturbation of data after the second training time leaves earlier forecasts unchanged
    if len(taus) > 1:
        cut_t = taus[1]
        pert = []
        for it in items:
            cut = int(it.D[np.searchsorted(it.t, cut_t) - 1])
            q = _perturb_after(it, cut)
            # truths that end after the cut change as well (they are future data)
            for r in q.truth:
                late = q.t + Dp.DAY_MIN > cut_t
                q.truth[r] = (np.where(late, q.truth[r][0] + 7, q.truth[r][0]), np.where(late, q.truth[r][1] + 7, q.truth[r][1]))
            pert.append(q)
        p2, _ = Dp.run_fold(pert, 0, "dlinear", cfg, "weekly", tau0=tau0, end=end, cap=2000, seed=5, device="cpu")
        for it in served:
            early = it.t < cut_t
            for r in ("cpu", "mem"):
                for i in (0, 1):
                    assert np.allclose(p[it.key][r][i][early], p2[it.key][r][i][early], equal_nan=True)
