"""DynAPM v2 development runs on the 18 development VMs (DEVELOPMENT ONLY).

Stages:
  compact  build per-instance inputs (features, persistence, forward truth at origins)
           for every Materna instance; used as the global model's training pool.
  global   train/serve the cross-fitted global LightGBM under one retraining policy;
           keep predictions for development VMs only.
  eval     score fixed/local/global candidates, gating variants and baselines on the
           development VMs.
No confirmatory instance is ever scored. Outputs: results/v2_dev/<stage>/<tag>/ with
manifest.json (source commit, arguments, output sha256).
"""
from __future__ import annotations

import argparse, hashlib, json, os, pickle, platform, subprocess, sys, time, warnings
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "results/v2_dev"
DEV_TAG = "DEVELOPMENT_NONCONFIRMATORY"


def _dev_keys():
    from dynapm.experiments.confirmatory_design import PERMANENT_PILOT_EXCLUSIONS
    return [(t, str(v)) for t, v in PERMANENT_PILOT_EXCLUSIONS]


def _prepared(key, ewma_half_life_days=2.0):
    from dynapm.eval.replay import prepare_vm_inputs
    from dynapm.v2.arrays import build_arrays
    from dynapm.v2 import policy as P
    inp = prepare_vm_inputs(key[0], key[1], repo_root=REPO, with_predictors=False, with_residuals=False)
    return P.prepare(build_arrays(inp, key), ewma_half_life_days=ewma_half_life_days)


def _compact(key):
    from dynapm.v2.global_model import compact_from_prepared
    try:
        return compact_from_prepared(_prepared(key), key[0], key[1]), None
    except Exception as e:      # recorded, never silently dropped
        return None, (key, repr(e))


def _sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def _source_state():
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "--untracked-files=no"],
                           capture_output=True, text=True).stdout.strip()
    return head, bool(dirty)


START_STATE = _source_state()      # recorded when the run starts, not when it finishes


def _manifest(out: Path, args, extra):
    head, dirty = START_STATE
    m = dict(classification=DEV_TAG, args=vars(args), source_commit_at_start=head, source_dirty_at_start=dirty,
             source_commit_at_end=_source_state()[0],
             python=platform.python_version(), machine=platform.machine(), finished=time.time(),
             outputs={p.name: _sha(p) for p in sorted(out.iterdir()) if p.name != "manifest.json"}, **extra)
    (out / "manifest.json").write_text(json.dumps(m, indent=1, default=str))


def stage_compact(args):
    kept = json.loads((REPO / "dynapm/data/kept_vms.json").read_text())
    keys = [(k["trace"], str(k["vm_id"])) for k in kept]
    out = OUT / "compact" / args.tag; out.mkdir(parents=True, exist_ok=False)
    t0 = time.time()
    with ProcessPoolExecutor(args.workers) as ex:
        res = list(ex.map(_compact, keys, chunksize=8))
    items = [c for c, e in res if c is not None]
    errors = [e for c, e in res if e is not None]
    with open(out / "compact.pkl", "wb") as f:
        pickle.dump(items, f, protocol=5)
    (out / "errors.json").write_text(json.dumps(errors, default=str))
    _manifest(out, args, dict(n_items=len(items), n_errors=len(errors), wall_s=time.time() - t0))
    print(len(items), "items", len(errors), "errors", round(time.time() - t0), "s")


def stage_global(args):
    from dynapm.v2.global_model import run_fold, N_FOLDS, DAY_MIN
    with open(OUT / "compact" / args.compact / "compact.pkl", "rb") as f:
        items = pickle.load(f)
    dev = set(_dev_keys())
    out = OUT / "global" / args.tag; out.mkdir(parents=True, exist_ok=False)
    budgets = {}
    if args.policy == "budget":
        prior = json.loads((OUT / "global" / args.budget_from / "logs.json").read_text())
        budgets = {(l["group"], l["fold"]): max(0, len(l["retrain_times"]) - 1) for l in prior}
    preds, logs, t0 = {}, [], time.time()
    for group in sorted({c.group for c in items}):
        g = [c for c in items if c.group == group]
        start = min(int(c.t.min()) for c in g)
        end = max(int(c.t.max()) for c in g)
        tau0 = (start + 7 * DAY_MIN) // 60 * 60
        for fold in range(N_FOLDS):
            p, log = run_fold(g, fold, args.policy, tau0=tau0, end=end, residual=not args.absolute,
                              params=({"objective": args.objective} if args.objective else None),
                              threads=args.threads, adwin_delta=args.delta, budget=budgets.get((group, fold)),
                              scale=args.scale, inst_frac=args.inst_frac, min_gap_h=args.min_gap_h)
            preds.update({k: v for k, v in p.items() if k in dev})
            logs.append(dict(group=group, fold=fold, tau0=tau0, end=end, **log))
            print(group, fold, args.policy, "fits", len(log["retrain_times"]), "fit_wall", round(sum(log["fit_wall_s"]), 1), flush=True)
    with open(out / "dev_predictions.pkl", "wb") as f:
        pickle.dump(preds, f, protocol=5)
    (out / "logs.json").write_text(json.dumps(logs, default=float))
    _manifest(out, args, dict(wall_s=time.time() - t0))


def _eval_vm(job):
    key, globals_, gate_grid, local_grid, ewma_hl, random_switch = job
    from dynapm.v2 import policy as P, simulate as S
    pr = _prepared(key, ewma_hl)
    rows, costs = [], []
    a = pr.arr
    for m in ("static", "static_24h", "pw_12h", "pw_6h", "pw_3h", "full_rewrite"):
        rows.append(dict(method=m, **S.score(a, S.baseline(a, m))))
    fc = {n: pr.fixed[n] for n in pr.fixed}
    drift_counts = {}
    for kind, pol, kw in local_grid:
        kw = dict(kw)
        name = f"{kind}_local[{pol}{'' if not kw else ','+','.join(f'{k}={v}' for k,v in kw.items())}]"
        if pol == "budget":                      # same number of retrainings as this instance's drift run
            src = kw.pop("from")
            kw["budget"] = drift_counts[(kind, src)]
        pm, pq, log = P.run_local(pr, kind, pol, **kw)
        if pol == "drift":
            drift_counts[(kind, name)] = max(0, len(log["retrain_slots"]) - 1)
        fc[name] = {r: (pm[r], pq[r]) for r in ("cpu", "mem")}
        costs.append(dict(candidate=name, retrains=len(log["retrain_slots"]), alarms=log["alarms"],
                          fit_cpu_s=log["fit_cpu_s"], predict_cpu_s=log["predict_cpu_s"],
                          detector_cpu_s=log["detector_cpu_s"], model_bytes=log["model_bytes"]))
    for gname, gp in globals_.items():
        if key in gp:
            fc[f"lgbm_global[{gname}]"] = gp[key]
    for name, f in fc.items():
        rows.append(dict(method=f"only:{name}", **S.score(a, P.single_replay(pr, f))))
    for gcfg_name, cands, cfg in gate_grid:
        use = {n: fc[n] for n in cands if n in fc}
        rep, sel = P.gated_replay(pr, use, cfg)
        r = S.score(a, rep)
        r.update(switches=int(sum(sel["switches"].values())))
        rows.append(dict(method=f"gated:{gcfg_name}", **r))
        if random_switch:
            rows.append(dict(method=f"random_switch:{gcfg_name}", **P.random_switch_scores(pr, use, cfg, sel["switches"])))
    oracle_set = {n: fc[n] for n in fc}
    rows.append(dict(method="oracle:all", **P.oracle_scores(pr, oracle_set)))
    for r in rows:
        r.update(trace=key[0], vm_id=key[1])
    for c in costs:
        c.update(trace=key[0], vm_id=key[1])
    return rows, costs


def stage_eval(args):
    from dynapm.v2.policy import GateConfig
    globals_ = {}
    for g in (args.globals or []):
        with open(OUT / "global" / g / "dev_predictions.pkl", "rb") as f:
            globals_[g] = pickle.load(f)
    local_grid = json.loads(args.local_grid)
    local_grid = [(k, p, kw) for k, p, kw in local_grid]
    gate_specs = json.loads(args.gate_grid)
    gate_grid = []
    for spec in gate_specs:
        cfg = GateConfig(**spec.get("cfg", {}))
        gate_grid.append((spec["name"], spec["cands"], cfg))
    out = OUT / "eval" / args.tag; out.mkdir(parents=True, exist_ok=False)
    t0 = time.time()
    jobs = [(k, globals_, gate_grid, local_grid, args.ewma_half_life, args.random_switch) for k in _dev_keys()]
    with ProcessPoolExecutor(args.workers) as ex:
        res = list(ex.map(_eval_vm, jobs))
    rows = [r for rr, _ in res for r in rr]; costs = [c for _, cc in res for c in cc]
    pd.DataFrame(rows).to_parquet(out / "rows.parquet")
    pd.DataFrame(costs).to_parquet(out / "costs.parquet")
    _manifest(out, args, dict(wall_s=time.time() - t0))
    print("rows", len(rows), "wall", round(time.time() - t0), "s")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=("compact", "global", "eval"))
    ap.add_argument("--tag", required=True)
    ap.add_argument("--workers", type=int, default=7)
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--compact")
    ap.add_argument("--policy", default="never")
    ap.add_argument("--absolute", action="store_true")
    ap.add_argument("--scale", action="store_true", help="bootstrap-standardise instances in the global model")
    ap.add_argument("--objective", help="LightGBM objective for the global model (e.g. regression_l1)")
    ap.add_argument("--delta", type=float, default=0.01)
    ap.add_argument("--inst-frac", type=float, default=0.1, help="drift_inst: fraction of served instances alarmed")
    ap.add_argument("--min-gap-h", type=float, default=24, help="drift_inst: minimum hours between retrainings")
    ap.add_argument("--budget-from")
    ap.add_argument("--globals", nargs="*")
    ap.add_argument("--local-grid", default="[]")
    ap.add_argument("--gate-grid", default="[]")
    ap.add_argument("--ewma-half-life", type=float, default=2.0)
    ap.add_argument("--random-switch", action="store_true", help="add the random-switch control for each gate config")
    args = ap.parse_args()
    {"compact": stage_compact, "global": stage_global, "eval": stage_eval}[args.stage](args)


if __name__ == "__main__":
    main()
