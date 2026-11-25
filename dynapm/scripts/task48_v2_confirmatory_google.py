"""DynAPM v2 confirmatory replay on Google 2019 cells e and g (frozen design + Amendment 1).

Checks, before every stage: the frozen design (task47 `verify_freeze`), the recorded hash of
configs/dynapm_v2_amendment_1.json, and the frozen Google stage bindings (through the
existing stage loader). Settings come from the frozen design; the only Google-specific
value is Amendment 1's eps_mae. No outcome summary is printed.

Stages: compact | global | eval, each with --cell e|g.
Outputs: results/v2_confirmatory/google-<cell>/<stage>/<tag>/ with manifest.json.
"""
from __future__ import annotations

import argparse, hashlib, json, pickle, sys, time, traceback, warnings
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pandas as pd

warnings.filterwarnings("ignore")
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from dynapm.scripts import task47_v2_confirmatory as T47   # noqa: E402

AMEND = REPO / "configs/dynapm_v2_amendment_1.json"
AMEND_HASH = "5448438e46dd90361e88293b444a5cc03968263ba9420a4ebbd90021affe93b9"


def verify():
    T47.STATE = T47.verify_freeze()
    a = json.loads(AMEND.read_text())
    h = hashlib.sha256(json.dumps(a, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if h != AMEND_HASH:
        raise SystemExit(f"amendment hash mismatch: {h}")
    T47.STATE["amendment_1_hash"] = h
    return T47.STATE["design"], a


def _out(cell, stage, tag):
    p = T47.OUT / f"google-{cell}" / stage / tag
    p.mkdir(parents=True, exist_ok=False)
    return p


def _manifest(out, args, extra):
    T47._manifest(out, args, dict(amendment_1_hash=T47.STATE["amendment_1_hash"], **extra))


def _prepared(canonical, cell, entity, bound, hl):
    from dynapm.v2 import google_inputs as G, policy as P
    return P.prepare(G.arrays(canonical, cell, entity, bound), ewma_half_life_days=hl)


def _iter_jobs(bound, cell, extra):
    from dynapm.v2 import google_inputs as G
    slim = {"design": bound["design"]}            # workers need only the frozen Google design
    for entity, canonical in G.entity_frames(bound):
        yield (canonical, cell, entity, slim) + extra


# ------------------------------------------------------------------ compact
def _compact(job):
    canonical, cell, entity, bound = job
    from dynapm.v2 import google_inputs as G
    from dynapm.v2.global_model import compact_from_prepared
    key = G.entity_key(cell, entity)
    try:
        return compact_from_prepared(_prepared(canonical, cell, entity, bound, 2.0), key[0], key[1]), None
    except Exception:
        return None, (key, traceback.format_exc())


def stage_compact(args, design, amend):
    from dynapm.v2 import google_inputs as G
    bound = G.stage(REPO, args.cell)
    out = _out(args.cell, "compact", args.tag); t0 = time.time()
    with ProcessPoolExecutor(args.workers) as ex:
        res = list(ex.map(_compact, _iter_jobs(bound, args.cell, ()), chunksize=4))
    items = [c for c, e in res if c is not None]; errors = [e for c, e in res if e is not None]
    with open(out / "compact.pkl", "wb") as f:
        pickle.dump(items, f, protocol=5)
    (out / "errors.json").write_text(json.dumps(errors, default=str))
    _manifest(out, args, dict(n_items=len(items), n_errors=len(errors), n_entities=len(bound["entities"]), wall_s=time.time() - t0))
    print("items", len(items), "errors", len(errors))


# ------------------------------------------------------------------ global
def stage_global(args, design, amend):
    from dynapm.v2.global_model import run_fold, N_FOLDS, DAY_MIN
    g = design["global_model_rq2"]
    if args.policy not in T47.GLOBAL_POLICIES:
        raise SystemExit("policy not in the frozen design")
    with open(T47.OUT / f"google-{args.cell}" / "compact" / args.compact / "compact.pkl", "rb") as f:
        items = pickle.load(f)
    out = _out(args.cell, "global", args.tag)
    kw = dict(residual=True, params=dict(g["params"], objective="regression_l1"), threads=args.threads, scale=True)
    fp = g["frozen_policy"]
    if args.policy == "drift_inst":
        kw.update(adwin_delta=fp["adwin_delta"], inst_frac=fp["inst_frac"], min_gap_h=fp["min_gap_hours"])
    budgets = {}
    if args.policy == "budget":
        src = T47.OUT / f"google-{args.cell}" / "global" / args.budget_from
        if json.loads((src / "manifest.json").read_text())["args"]["policy"] != "drift_inst":
            raise SystemExit("budget must be matched to the drift_inst run")
        budgets = {(l["group"], l["fold"]): max(0, len(l["retrain_times"]) - 1) for l in json.loads((src / "logs.json").read_text())}
    preds, logs, t0 = {}, [], time.time()
    start = min(int(c.t.min()) for c in items); end = max(int(c.t.max()) for c in items)
    tau0 = (start + 7 * DAY_MIN) // 60 * 60
    group = items[0].group
    for fold in range(N_FOLDS):
        p, log = run_fold(items, fold, args.policy, tau0=tau0, end=end, budget=budgets.get((group, fold)), **kw)
        preds.update(p); logs.append(dict(group=group, fold=fold, tau0=tau0, end=end, **log))
        print(group, fold, args.policy, "fits", len(log["retrain_times"]), flush=True)
    with open(out / "predictions.pkl", "wb") as f:
        pickle.dump(preds, f, protocol=5)
    (out / "logs.json").write_text(json.dumps(logs, default=float))
    _manifest(out, args, dict(wall_s=time.time() - t0, n_instances=len(preds)))


# ------------------------------------------------------------------ eval
def _eval(job):
    canonical, cell, entity, bound, gpaths, design, eps_mae = job
    from dynapm.v2 import google_inputs as G, policy as P, simulate as S
    key = G.entity_key(cell, entity)
    try:
        c = design["content_method_dynapm_v2"]
        pr = _prepared(canonical, cell, entity, bound, c["ewma_half_life_days"]); a = pr.arr
        rows = [dict(method=m, **S.score(a, S.baseline(a, m))) for m in design["comparators"]["baselines"]]
        fc = {n: pr.fixed[n] for n in c["candidates"]}
        for pol, v in T47._load_global(key, gpaths).items():
            fc[f"lgbm_global[{pol}]"] = v
        for name, f in fc.items():
            rows.append(dict(method=f"only:{name}", **S.score(a, P.single_replay(pr, f))))
        gc = c["gate"]
        cfg = P.GateConfig(K=gc["K_matured_forecasts"], margin=gc["margin"], n_min=gc["n_min"], rule=gc["rule"],
                           per_field=c["per_field"], w_class=gc["w_class"], eps_class=gc["eps_class"], eps_mae=eps_mae)
        use = {n: fc[n] for n in c["candidates"]}
        rep, sel = P.gated_replay(pr, use, cfg)
        r = S.score(a, rep); r.update(switches=int(sum(sel["switches"].values())))
        rows.append(dict(method="dynapm_v2", **r))
        rows.append(dict(method="random_switch", **P.random_switch_scores(
            pr, use, cfg, sel["switches"], draws=design["comparators"]["random_switch_control"]["draws"])))
        rows.append(dict(method="oracle:gate_candidates", **P.oracle_scores(pr, use)))
        rows.append(dict(method="oracle:all", **P.oracle_scores(pr, fc)))
        for r in rows:
            r.update(trace=key[0], vm_id=key[1])
        return rows, None
    except Exception:
        return [], (key, traceback.format_exc())


def stage_eval(args, design, amend):
    from dynapm.v2 import google_inputs as G
    bound = G.stage(REPO, args.cell)
    gpaths = {}
    for spec in args.globals or []:
        pol, tag = spec.split("=")
        gpaths[pol] = str(T47.OUT / f"google-{args.cell}" / "global" / tag / "predictions.pkl")
    eps = amend["change"]["gate.eps_mae"]["google"]
    out = _out(args.cell, "eval", args.tag); t0 = time.time()
    with ProcessPoolExecutor(args.workers) as ex:
        res = list(ex.map(_eval, _iter_jobs(bound, args.cell, (gpaths, design, eps)), chunksize=4))
    rows = [r for rr, _ in res for r in rr]; errors = [e for _, e in res if e is not None]
    pd.DataFrame(rows).to_parquet(out / "rows.parquet")
    (out / "errors.json").write_text(json.dumps(errors, default=str))
    _manifest(out, args, dict(wall_s=time.time() - t0, n_entities=len(bound["entities"]), n_errors=len(errors),
                              globals=gpaths, eps_mae=eps))
    print("entities", len(bound["entities"]), "rows", len(rows), "errors", len(errors), "wall", round(time.time() - t0), "s")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=("verify", "compact", "global", "eval"))
    ap.add_argument("--cell", choices=("e", "g"), required=True)
    ap.add_argument("--tag")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--compact", default="frozen")
    ap.add_argument("--policy")
    ap.add_argument("--budget-from")
    ap.add_argument("--globals", nargs="*", help="policy=tag")
    args = ap.parse_args()
    design, amend = verify()
    if args.stage == "verify":
        from dynapm.v2 import google_inputs as G
        print(json.dumps(dict(frozen_design_hash=T47.STATE["hash"], amendment_1_hash=T47.STATE["amendment_1_hash"],
                              cell=args.cell, entities=len(G.stage(REPO, args.cell)["entities"]))))
        return
    {"compact": stage_compact, "global": stage_global, "eval": stage_eval}[args.stage](args, design, amend)


if __name__ == "__main__":
    main()
