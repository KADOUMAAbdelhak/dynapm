"""Skill-gated profile maintenance with drift-aware retraining (per scored instance).

Time discipline:
- shadow forecasts exist at hourly origins O; a forecast made at origin o is
  scored only at times >= o + 24 h (matured);
- a model version trained at tau uses rows with o + 24 h <= tau and serves
  decisions at slots >= tau only;
- detector updates at hour h consume only the forecast made at h - 24 h;
- the selector at commit slot c uses only forecasts with o + 24 h <= c.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field

import numpy as np

from dynapm.v2.arrays import InstanceArrays, RESOURCES, DAY
from dynapm.v2 import candidates as C
from dynapm.v2.simulate import periodic_commit_slots, replay, score, to_fields, window_profile

HOUR = 12


@dataclass
class Prepared:
    arr: InstanceArrays
    O: np.ndarray                 # hourly shadow origins (slots)
    commits: list                 # [(slot, nominal)] of the 6 h periodic grid
    due: int
    D: np.ndarray                 # decision slots = O ∪ commit slots
    pos: dict                     # slot -> row in D
    X: np.ndarray                 # features at D
    base: dict                    # rolling persistence at D (residual base)
    truth: dict                   # resource -> (mean, p95) at O (NaN if unavailable)
    truth_class: dict             # resource -> class index at O (-1 if unavailable)
    fixed: dict                   # name -> resource -> (mean, p95) arrays at D
    tau0: int
    cost: dict = field(default_factory=dict)


def class_idx(arr, r, means):
    out = np.full(len(means), -1)
    for i, m in enumerate(means):
        if np.isfinite(m):
            out[i] = C_INDEX[arr.class_of(r, m)]
    return out


from dynapm.v2.arrays import CLASS_INDEX as C_INDEX  # noqa: E402


def prepare(arr: InstanceArrays, *, ewma_half_life_days=2.0, refresh_hours=6.0) -> Prepared:
    t0 = time.process_time()
    first = arr.stream_first % HOUR
    O = np.arange(first, len(arr.grid), HOUR)
    O = O[arr.trail24["cpu"]["count"][O] >= 200]
    commits, due = periodic_commit_slots(arr, refresh_hours)
    D = np.unique(np.concatenate([O, np.array([c for c, _ in commits], dtype=int)]))
    pos = {int(s): i for i, s in enumerate(D)}
    X = C.features(arr, D)
    base = C.persist_values(arr, D)
    tr = C.targets(arr, O)
    tcls = {r: class_idx(arr, r, tr[r][0]) for r in RESOURCES}
    fixed = {}
    for name in C.FIXED:
        fixed[name] = {}
        for r in RESOURCES:
            vals = np.array([C.fixed_forecast(arr, int(s), name, r, ewma_half_life_days=ewma_half_life_days) for s in D])
            fixed[name][r] = (vals[:, 0], vals[:, 1])
    return Prepared(arr, O, commits, due, D, pos, X, base, tr, tcls, fixed, tau0=arr.stream_first,
                    cost=dict(prepare_cpu_s=time.process_time() - t0))


# ------------------------------------------------------------------ retraining schedules
def schedule(policy: str, tau0: int, end: int, *, budget: int | None = None):
    if policy in ("never", "drift"):
        return [tau0]
    if policy == "daily" or policy == "incremental":
        return list(range(tau0, end, DAY))
    if policy == "weekly":
        return list(range(tau0, end, 7 * DAY))
    if policy == "budget":
        k = int(budget or 0)
        span = end - tau0
        extra = [tau0 + ((2 * i + 1) * span // (2 * k)) // HOUR * HOUR for i in range(k)] if k else []
        return sorted(set([tau0] + extra))
    raise ValueError(policy)


def _errors(P: Prepared, r: str, mean: np.ndarray, p95: np.ndarray):
    """Class error and p95 abs error at shadow origins O for forecasts given at D."""
    rows = np.array([P.pos[int(o)] for o in P.O])
    m, q = mean[rows], p95[rows]
    cls = class_idx(P.arr, r, m)
    ok = (cls >= 0) & (P.truth_class[r] >= 0) & np.isfinite(q) & np.isfinite(P.truth[r][1])
    cerr = np.where(ok, (cls != P.truth_class[r]).astype(float), np.nan)
    ae = np.where(ok, np.abs(q - P.truth[r][1]), np.nan)
    return cerr, ae


def run_local(P: Prepared, kind: str, policy: str, *, residual=True, params=None, budget=None,
              adwin_delta=0.01, min_gap=DAY, incremental_rounds=30):
    """Local learned candidate with a retraining policy. Returns forecasts at D plus log."""
    arr, O, X = P.arr, P.O, P.X
    end = len(arr.grid)
    rowsO = np.array([P.pos[int(o)] for o in O])
    pm = {r: np.full(len(P.D), np.nan) for r in RESOURCES}
    pq = {r: np.full(len(P.D), np.nan) for r in RESOURCES}
    log = dict(retrain_slots=[], fit_cpu_s=0.0, fit_wall_s=0.0, predict_cpu_s=0.0, detector_cpu_s=0.0,
               alarms=0, model_bytes=0, train_rows=[])

    state = dict(prev_tau=None)

    def fit_at(tau, learner=None):
        rows = C.training_rows(O, tau)
        if learner is not None and policy == "incremental" and state["prev_tau"] is not None:
            # Warm start on the most recent 7 days of matured rows: a single day (24 rows) is too
            # small for LightGBM to add any tree (min leaf size), which silently freezes the model.
            rows = rows[rows + DAY > tau - 7 * DAY]
        if len(rows) < 24 and not (learner is not None and policy == "incremental"):
            return learner
        if len(rows) == 0:
            return learner
        idx = np.array([P.pos[int(o)] for o in rows])
        Y = {r: (P.truth[r][0][np.searchsorted(O, rows)], P.truth[r][1][np.searchsorted(O, rows)]) for r in RESOURCES}
        base = {r: (P.base[r][0][idx], P.base[r][1][idx]) for r in RESOURCES}
        w0, c0 = time.perf_counter(), time.process_time()
        if learner is not None and policy == "incremental" and kind == "lgbm":
            learner = incremental_update(learner, X[idx], Y, base, incremental_rounds)
        else:
            learner = C.Learner(kind, residual, params).fit(X[idx], Y, base)
        log["fit_cpu_s"] += time.process_time() - c0
        log["fit_wall_s"] += time.perf_counter() - w0
        log["retrain_slots"].append(int(tau)); log["train_rows"].append(int(len(rows)))
        state["prev_tau"] = int(tau)
        log["model_bytes"] = max(log["model_bytes"], learner.size_bytes())
        return learner

    def predict_from(learner, tau):
        sel = P.D >= tau
        if learner is None or not sel.any():
            return
        c0 = time.process_time()
        base = {r: (P.base[r][0][sel], P.base[r][1][sel]) for r in RESOURCES}
        out = learner.predict(X[sel], base)
        for r in RESOURCES:
            pm[r][sel], pq[r][sel] = out[r]
        log["predict_cpu_s"] += time.process_time() - c0

    if policy != "drift":
        learner = None
        for tau in schedule(policy, P.tau0, end, budget=budget):
            learner = fit_at(tau, learner)
            predict_from(learner, tau)
        return pm, pq, log

    from river import drift as rdrift
    learner = fit_at(P.tau0)
    predict_from(learner, P.tau0)
    pers = {r: _errors(P, r, *P.fixed["persist"][r])[1] for r in RESOURCES}
    det = {r: rdrift.ADWIN(delta=adwin_delta) for r in RESOURCES}
    last = P.tau0
    for h in O[O >= P.tau0 + DAY]:
        o = h - DAY
        j = np.searchsorted(O, o)
        if j >= len(O) or O[j] != o:
            continue
        c0 = time.process_time()
        alarm = False
        for r in RESOURCES:
            q = pq[r][rowsO[j]]
            if not (np.isfinite(q) and np.isfinite(P.truth[r][1][j]) and np.isfinite(pers[r][j])):
                continue
            d = abs(q - P.truth[r][1][j]) - pers[r][j]
            before = det[r].estimation
            det[r].update(d)
            if det[r].drift_detected and det[r].estimation > before:
                alarm = True
        log["detector_cpu_s"] += time.process_time() - c0
        if alarm:
            log["alarms"] += 1
            if h - last >= min_gap:
                learner = fit_at(int(h)); predict_from(learner, int(h)); last = int(h)
                det = {r: rdrift.ADWIN(delta=adwin_delta) for r in RESOURCES}
    return pm, pq, log


def incremental_update(learner, X, Y, base, rounds):
    """LightGBM warm start on the latest matured rows (continues the existing boosters)."""
    import lightgbm as lgb
    for r in RESOURCES:
        for i, target in enumerate(("mean", "p95")):
            m = learner.models.get((r, target))
            y = Y[r][i] - (base[r][i] if learner.residual else 0.0)
            ok = np.isfinite(y) & (np.isfinite(base[r][i]) if learner.residual else True)
            if m is None or ok.sum() < 24:
                continue
            new = learner._make()
            new.set_params(n_estimators=rounds, min_child_samples=5)
            new.fit(X[ok], y[ok], init_model=m.booster_)
            learner.models[(r, target)] = new
    return learner


# ------------------------------------------------------------------ gating
@dataclass
class GateConfig:
    K: int = 72               # matured origins in the skill window
    margin: float = 0.05      # J units (persistence-normalised loss)
    n_min: int = 24
    per_field: bool = False
    rule: str = "combined"     # "combined": J only; "dominance": challenger also no worse on both components
    w_class: float = 0.5       # weight of the class component in J
    eps_class: float = 0.02
    eps_mae: float = 0.01


def gate(P: Prepared, forecasts: dict, cfg: GateConfig, *, random_control: dict | None = None, seed=0):
    """forecasts: name -> resource -> (mean@D, p95@D). Returns content fn + selection log."""
    names = list(forecasts)
    errs = {n: {r: _errors(P, r, *forecasts[n][r]) for r in RESOURCES} for n in names}
    matured_end = P.O + DAY
    chosen = []
    rng = np.random.default_rng(seed)

    def J(n, r, idx, part="both"):
        ce, ae = errs[n][r]; pce, pae = errs["persist"][r]
        ok = np.isfinite(ce[idx]) & np.isfinite(pce[idx])
        if ok.sum() < cfg.n_min:
            return math.inf
        ii = idx[ok][-cfg.K:]
        jc = (np.mean(ce[ii]) + cfg.eps_class) / (np.mean(pce[ii]) + cfg.eps_class)
        jm = (np.mean(ae[ii]) + cfg.eps_mae) / (np.mean(pae[ii]) + cfg.eps_mae)
        if part == "components":
            return jc, jm
        return {"both": cfg.w_class * jc + (1 - cfg.w_class) * jm, "class": jc, "p95": jm}[part]

    keys = [(r, part) for r in RESOURCES for part in (("class", "p95") if cfg.per_field else ("both",))]
    incumbent = {k: "persist" for k in keys}
    switches = {k: 0 for k in keys}

    def content(s):
        i = P.pos[int(s)]
        idx = np.nonzero(matured_end <= s)[0]
        out = {}
        for k in keys:
            r, part = k
            avail = [n for n in names if np.isfinite(forecasts[n][r][0][i]) and np.isfinite(forecasts[n][r][1][i])]
            if random_control is not None:
                if s in random_control[k] and len(avail) > 1:
                    incumbent[k] = str(rng.choice([n for n in avail if n != incumbent[k]])); switches[k] += 1
            else:
                scores = {n: J(n, r, idx, part) for n in avail}
                inc = incumbent[k] if incumbent[k] in avail else "persist"
                best = min(scores, key=scores.get) if scores else "persist"
                ok = best != inc and scores.get(best, math.inf) < scores.get(inc, math.inf) - cfg.margin
                if ok and cfg.rule == "dominance" and part == "both" and math.isfinite(scores.get(inc, math.inf)):
                    bc, bm = J(best, r, idx, "components"); ic, im = J(inc, r, idx, "components")
                    ok = bc <= ic and bm <= im
                if ok:
                    incumbent[k] = best; switches[k] += 1
                else:
                    incumbent[k] = inc
            chosen.append((int(s), r, part, incumbent[k] if incumbent[k] in avail else "persist"))
        for r in RESOURCES:
            if cfg.per_field:
                nc = incumbent[(r, "class")]; nq = incumbent[(r, "p95")]
            else:
                nc = nq = incumbent[(r, "both")]
            ok = lambda n: np.isfinite(forecasts[n][r][0][i]) and np.isfinite(forecasts[n][r][1][i])
            nc = nc if ok(nc) else "persist"; nq = nq if ok(nq) else "persist"
            out[r] = (forecasts[nc][r][0][i], forecasts[nq][r][1][i])
        return out

    return content, dict(switches=switches, chosen=chosen)


def gated_replay(P: Prepared, forecasts: dict, cfg: GateConfig, **kw):
    content, sel = gate(P, forecasts, cfg, **kw)
    init = to_fields(P.arr, window_profile(P.arr, P.arr.boot_last, DAY))
    rep = replay(P.arr, init, P.commits, lambda s: to_fields(P.arr, content(s)), P.due)
    return rep, sel


def random_switch_scores(P: Prepared, forecasts: dict, cfg: GateConfig, switches: dict, draws: int = 5):
    """Random-switch control (analysis-only counterfactual, like budget matching).

    For each selection key, the same number of switches as the gate made on this instance is
    placed at commit slots drawn uniformly without replacement; each switch moves to a
    uniformly drawn other available candidate. Seeds depend only on the instance key and the
    draw index. Returns the mean of the scores over `draws` draws.
    """
    import hashlib
    from dynapm.v2.simulate import score
    slots = np.array([c for c, _ in P.commits], dtype=int)
    base_seed = int(hashlib.sha256(repr(P.arr.key).encode()).hexdigest(), 16) % 2**32
    out = []
    for d in range(draws):
        rng = np.random.default_rng([base_seed, d])
        rc = {k: set(rng.choice(slots, size=min(int(n), len(slots)), replace=False).tolist()) for k, n in switches.items()}
        rep, sel = gated_replay(P, forecasts, cfg, random_control=rc, seed=[base_seed, d, 1])
        sc = score(P.arr, rep); sc["switches"] = int(sum(sel["switches"].values()))
        out.append(sc)
    keys = [k for k, v in out[0].items() if isinstance(v, (int, float, np.floating, np.integer))]
    return {k: float(np.mean([o[k] for o in out])) for k in keys}


def single_replay(P: Prepared, fc: dict):
    """One candidate alone; falls back to persistence where it is unavailable."""
    def content(s):
        i = P.pos[int(s)]
        out = {}
        for r in RESOURCES:
            m, q = fc[r][0][i], fc[r][1][i]
            out[r] = (m, q) if (np.isfinite(m) and np.isfinite(q)) else \
                (P.fixed["persist"][r][0][i], P.fixed["persist"][r][1][i])
        return to_fields(P.arr, out)
    init = to_fields(P.arr, window_profile(P.arr, P.arr.boot_last, DAY))
    return replay(P.arr, init, P.commits, content, P.due)


def oracle_scores(P: Prepared, forecasts: dict) -> dict:
    """Ex-post best candidate per read and field, among forecasts committed at the last
    commit <= read. Unattainable upper bound; never feeds any decision."""
    arr, g = P.arr, P.arr.truth_rows
    commits = np.array([c for c, _ in P.commits], dtype=int)
    ok_c, ok_m, ae_c, ae_m = [], [], [], []
    for r_slot, (_, row) in zip(arr.reads, g.iterrows()):
        j = np.searchsorted(commits, r_slot, side="right") - 1
        if j < 0:
            src = None
        else:
            src = P.pos[int(commits[j])]
        cand = {}
        for n, fc in forecasts.items():
            if src is None:
                continue
            for r in RESOURCES:
                cand.setdefault(r, []).append((fc[r][0][src], fc[r][1][src]))
        def best(r, true_cls, true_p95):
            vals = [v for v in cand.get(r, []) if np.isfinite(v[0]) and np.isfinite(v[1])]
            if not vals:
                return 0, math.nan
            cls_ok = any(arr.class_of(r, m) == true_cls for m, _ in vals)
            return int(cls_ok), min(abs(q - true_p95) for _, q in vals)
        a, b = best("cpu", row["cpu_class"], row["p95_cpu_next_24h"])
        c, d = best("mem", row["memory_class"], row["p95_mem_next_24h"])
        ok_c.append(a); ae_c.append(b); ok_m.append(c); ae_m.append(d)
    return dict(cpu_class_accuracy=float(np.mean(ok_c)), memory_class_accuracy=float(np.mean(ok_m)),
                cpu_p95_mae=float(np.nanmean(ae_c)), mem_p95_mae=float(np.nanmean(ae_m)))
