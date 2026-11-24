"""Global (cross-instance) LightGBM with cross-fitting by instance identity.

For a snapshot/cell and fold k:
- training rows come only from instances NOT in fold k, from the same snapshot/cell,
  and only from origins whose truth horizon ended at or before the training time tau
  (calendar time): origin_time + 24 h <= tau;
- version v trained at tau serves fold-k instances only at decision times >= tau;
- the fold-level drift stream at calendar hour h uses forecasts made at h - 24 h.
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass

import numpy as np

from dynapm.v2.arrays import RESOURCES
from dynapm.v2.candidates import Learner, feature_names, EWMA_DAYS

MIN = 60                     # seconds per minute (times below are in minutes since epoch)
DAY_MIN = 24 * 60
N_FOLDS = 5


def fold_of(identity: str, n_folds: int = N_FOLDS) -> int:
    return int(hashlib.sha256(identity.encode()).hexdigest(), 16) % n_folds


@dataclass
class Compact:
    """Inputs of one instance needed by the global model (no scored outcome)."""
    key: tuple
    group: str               # snapshot / cell
    fold: int
    t: np.ndarray            # decision-slot times (minutes since epoch), sorted
    is_origin: np.ndarray    # row is an hourly shadow origin
    X: np.ndarray            # features at the decision slots
    base: dict               # resource -> (mean, p95) persistence at the slots
    truth: dict              # resource -> (mean, p95) forward truth at origins (NaN elsewhere)
    persist_ae: dict         # resource -> |persist p95 - truth p95| at origins
    scale: dict = None       # resource -> (mu, sd) from the instance's bootstrap only


def compact_from_prepared(P, group: str, identity: str) -> Compact:
    arr = P.arr
    t = ((arr.grid[0].value // 10**9) // MIN + P.D * 5).astype(np.int64)
    is_o = np.isin(P.D, P.O)
    truth, pae = {}, {}
    oi = np.searchsorted(P.O, P.D)
    for r in RESOURCES:
        tm = np.full(len(P.D), np.nan); tq = np.full(len(P.D), np.nan)
        tm[is_o] = P.truth[r][0][oi[is_o]]; tq[is_o] = P.truth[r][1][oi[is_o]]
        truth[r] = (tm, tq)
        pae[r] = np.abs(P.fixed["persist"][r][1] - tq)
    scale = {}
    for r in RESOURCES:
        v = arr.values[r][:arr.boot_last + 1]
        v = v[np.isfinite(v)]
        mu = float(v.mean()) if len(v) else 0.0
        sd = float(v.std()) if len(v) else 1.0
        scale[r] = (mu, max(sd, 0.01 * abs(mu), 1e-3))
    return Compact(P.arr.key, group, fold_of(identity), t, is_o, P.X.astype(np.float32),
                   {r: P.base[r] for r in RESOURCES}, truth, pae, scale)


_NAMES = None


def _col_roles():
    """Per feature column: (resource, 'level' | 'spread') or None (calendar)."""
    global _NAMES
    if _NAMES is None:
        roles = []
        for n in feature_names():
            r = n.split("_")[0]
            if r not in RESOURCES:
                roles.append(None)
            elif n.endswith("_std") or n.endswith("slope7"):
                roles.append((r, "spread"))
            else:
                roles.append((r, "level"))
        _NAMES = roles
    return _NAMES


def scaled(c: "Compact"):
    """Bootstrap-standardised copy of features, truth and base (scale-free global learning)."""
    X = c.X.astype(np.float64).copy()
    for j, role in enumerate(_col_roles()):
        if role is None:
            continue
        mu, sd = c.scale[role[0]]
        X[:, j] = (X[:, j] - mu) / sd if role[1] == "level" else X[:, j] / sd
    tr = {r: tuple((v - c.scale[r][0]) / c.scale[r][1] for v in c.truth[r]) for r in RESOURCES}
    ba = {r: tuple((v - c.scale[r][0]) / c.scale[r][1] for v in c.base[r]) for r in RESOURCES}
    pae = {r: c.persist_ae[r] / c.scale[r][1] for r in RESOURCES}
    from dataclasses import replace
    return replace(c, X=X.astype(np.float32), truth=tr, base=ba, persist_ae=pae)


def _stack(items, sel):
    X = np.vstack([c.X[sel(c)] for c in items])
    Y = {r: tuple(np.concatenate([c.truth[r][i][sel(c)] for c in items]) for i in (0, 1)) for r in RESOURCES}
    B = {r: tuple(np.concatenate([c.base[r][i][sel(c)] for c in items]) for i in (0, 1)) for r in RESOURCES}
    t = np.concatenate([c.t[sel(c)] for c in items])
    return X, Y, B, t


def run_fold(items: list, fold: int, policy: str, *, tau0: int, end: int, residual=True, params=None,
             threads=8, adwin_delta=0.01, budget=None, incremental_rounds=30, scale=False,
             inst_frac=0.1, min_gap_h=24):
    """Train/predict for one group and fold. Returns {key: {resource: (mean@D, p95@D)}} and a log.

    With scale=True every instance is standardised by its own bootstrap (mu, sd) before
    pooling, and predictions are mapped back to the instance's units."""
    original = {c.key: c for c in items}
    if scale:
        items = [scaled(c) for c in items]
    pool = [c for c in items if c.fold != fold]
    served = [c for c in items if c.fold == fold]
    Xp, Yp, Bp, tp = _stack(pool, lambda c: c.is_origin)
    ready = tp + DAY_MIN                          # time at which each pool row's truth is complete
    preds = {c.key: {r: (np.full(len(c.t), np.nan), np.full(len(c.t), np.nan)) for r in RESOURCES} for c in served}
    log = dict(retrain_times=[], fit_wall_s=[], fit_cpu_s=[], train_rows=[], model_bytes=0, alarms=0,
               predict_cpu_s=0.0, detector_cpu_s=0.0, n_pool=len(pool), n_served=len(served))
    params = dict(params or {})
    params.setdefault("n_estimators", 300); params.setdefault("num_leaves", 31)
    params.setdefault("min_child_samples", 50)
    state = dict(learner=None, prev=None)

    def fit(tau):
        m = ready <= tau
        if policy == "incremental" and state["learner"] is not None:
            m &= ready > state["prev"]
        if m.sum() < 200:
            return
        w0, c0 = time.perf_counter(), time.process_time()
        if policy == "incremental" and state["learner"] is not None:
            from dynapm.v2.policy import incremental_update
            state["learner"] = incremental_update(state["learner"], Xp[m], {r: (Yp[r][0][m], Yp[r][1][m]) for r in RESOURCES},
                                                  {r: (Bp[r][0][m], Bp[r][1][m]) for r in RESOURCES}, incremental_rounds)
        else:
            state["learner"] = Learner("lgbm", residual, params, threads).fit(
                Xp[m], {r: (Yp[r][0][m], Yp[r][1][m]) for r in RESOURCES}, {r: (Bp[r][0][m], Bp[r][1][m]) for r in RESOURCES})
        log["fit_wall_s"].append(time.perf_counter() - w0); log["fit_cpu_s"].append(time.process_time() - c0)
        log["retrain_times"].append(int(tau)); log["train_rows"].append(int(m.sum()))
        log["model_bytes"] = max(log["model_bytes"], state["learner"].size_bytes())
        state["prev"] = int(tau)
        c0 = time.process_time()
        for c in served:                          # serve only decisions at or after tau
            sel = c.t >= tau
            if not sel.any():
                continue
            out = state["learner"].predict(c.X[sel], {r: (c.base[r][0][sel], c.base[r][1][sel]) for r in RESOURCES})
            for r in RESOURCES:
                preds[c.key][r][0][sel], preds[c.key][r][1][sel] = out[r]
        log["predict_cpu_s"] += time.process_time() - c0

    if policy == "drift_inst":
        return _drift_inst(fit, served, preds, log, tau0, end, adwin_delta, inst_frac, min_gap_h, original, scale)
    if policy != "drift":
        from dynapm.v2.policy import schedule
        # schedule() works in slots of 5 min; convert by using minutes directly with DAY=288*5
        times = _schedule_minutes(policy, tau0, end, budget)
        for tau in times:
            fit(tau)
        return _unscale(preds, original, scale), log

    from river import drift as rdrift
    fit(tau0)
    det = {r: rdrift.ADWIN(delta=adwin_delta) for r in RESOURCES}
    last = tau0
    hours = np.arange(tau0 + DAY_MIN, end, 60)
    for h in hours:
        c0 = time.process_time()
        alarm = False
        for r in RESOURCES:
            ds = []
            for c in served:
                sel = c.is_origin & (c.t > h - DAY_MIN - 60) & (c.t <= h - DAY_MIN)
                if not sel.any():
                    continue
                q = preds[c.key][r][1][sel]; tq = c.truth[r][1][sel]
                d = np.abs(q - tq) - c.persist_ae[r][sel]
                d = d[np.isfinite(d)]
                if len(d):
                    ds.append(d)
            if not ds:
                continue
            x = float(np.mean(np.concatenate(ds)))
            before = det[r].estimation
            det[r].update(x)
            if det[r].drift_detected and det[r].estimation > before:
                alarm = True
        log["detector_cpu_s"] += time.process_time() - c0
        if alarm:
            log["alarms"] += 1
            if h - last >= DAY_MIN:
                fit(int(h)); last = int(h)
                det = {r: rdrift.ADWIN(delta=adwin_delta) for r in RESOURCES}
    return _unscale(preds, original, scale), log


def _drift_inst(fit, served, preds, log, tau0, end, adwin_delta, inst_frac, min_gap_h, original, scale):
    """Instance-level drift trigger for the fold's global model.

    One ADWIN per served instance and resource monitors d = |pred p95 - truth p95| - persistence AE
    at hourly origins. At calendar hour h it receives the origin in (h - 24 h - 1 h, h - 24 h], whose
    truth is complete at h, and only if that forecast came from the current model version
    (origin >= last training time). An instance is "alarmed" once ADWIN detects a change with an
    increased mean. The fold retrains when at least `inst_frac` of its served instances are
    alarmed since the last training and at least `min_gap_h` hours have passed; detectors and
    flags are then reset.
    """
    from river import drift as rdrift
    fit(tau0)
    last = tau0
    orig = []
    for c in served:
        o = np.nonzero(c.is_origin)[0]
        orig.append((o, c.t[o]))
    new_det = lambda: [{r: rdrift.ADWIN(delta=adwin_delta) for r in RESOURCES} for _ in served]
    det, flag = new_det(), np.zeros(len(served), bool)
    log["alarm_fracs"] = []
    for h in range(tau0 + DAY_MIN, end, 60):
        c0 = time.process_time()
        for i, c in enumerate(served):
            o, to = orig[i]
            j = np.searchsorted(to, h - DAY_MIN, side="right") - 1
            if j < 0 or to[j] <= h - DAY_MIN - 60 or to[j] < last:
                continue
            k = o[j]
            for r in RESOURCES:
                d = abs(preds[c.key][r][1][k] - c.truth[r][1][k]) - c.persist_ae[r][k]
                if not np.isfinite(d):
                    continue
                before = det[i][r].estimation
                det[i][r].update(float(d))
                if det[i][r].drift_detected and det[i][r].estimation > before and not flag[i]:
                    flag[i] = True
                    log["alarms"] += 1
        log["detector_cpu_s"] += time.process_time() - c0
        frac = float(flag.mean()) if len(served) else 0.0
        if frac >= inst_frac and h - last >= min_gap_h * 60:
            log["alarm_fracs"].append(frac)
            fit(int(h)); last = int(h)
            det, flag = new_det(), np.zeros(len(served), bool)
    return _unscale(preds, original, scale), log


def _unscale(preds, original, scale):
    if not scale:
        return preds
    out = {}
    for k, p in preds.items():
        sc = original[k].scale
        out[k] = {r: tuple(v * sc[r][1] + sc[r][0] for v in p[r]) for r in p}
    return out


def _schedule_minutes(policy, tau0, end, budget):
    if policy == "never":
        return [tau0]
    if policy in ("daily", "incremental"):
        return list(range(tau0, end, DAY_MIN))
    if policy == "weekly":
        return list(range(tau0, end, 7 * DAY_MIN))
    if policy == "budget":
        k = int(budget or 0); span = end - tau0
        extra = [tau0 + ((2 * i + 1) * span // (2 * k)) // 60 * 60 for i in range(k)] if k else []
        return sorted(set([tau0] + extra))
    raise ValueError(policy)
