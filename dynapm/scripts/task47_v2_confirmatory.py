"""DynAPM v2 confirmatory replay runner (frozen configuration only).

Every stage first verifies the frozen design: the canonical hash of
configs/dynapm_v2_frozen_design.json must equal the recorded hash, every frozen module must
match its recorded sha256, and the working tree must be clean. All method settings are read
from the frozen file; nothing is tunable from the command line except the corpus, the scope
of instances and the number of workers. No outcome summary is printed.

Stages (Materna corpus):
  verify     check the freeze and the cohort; print instance counts only
  compact    rebuild the global model's input pool at the frozen code; compare with the
             development pool (must be identical)
  global     cross-fitted global model under one frozen policy; keeps predictions for
             every instance (development and confirmatory)
  eval       score baselines, single candidates, the frozen gate, the random-switch control
             and the oracle for each instance in scope
Outputs: results/v2_confirmatory/<corpus>/<stage>/<tag>/ with manifest.json.
"""
from __future__ import annotations

import argparse, hashlib, json, pickle, platform, subprocess, sys, time, traceback, warnings
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
FROZEN = REPO / "configs/dynapm_v2_frozen_design.json"
FROZEN_HASH_FILE = REPO / "configs/dynapm_v2_frozen_design.sha256"
OUT = REPO / "results/v2_confirmatory"
DEV_COMPACT = REPO / "results/v2_dev/compact/materna-v2-scaled/compact.pkl"
CLASSIFICATION = "CONFIRMATORY_FROZEN_DESIGN"
GLOBAL_POLICIES = ("drift_inst", "budget", "never", "daily", "weekly", "incremental")


def _sha(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def _git(*a):
    return subprocess.run(["git", "-C", str(REPO), *a], capture_output=True, text=True).stdout.strip()


def verify_freeze(require_clean=True) -> dict:
    design = json.loads(FROZEN.read_text())
    canon = hashlib.sha256(json.dumps(design, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    recorded = FROZEN_HASH_FILE.read_text().split()[0]
    if canon != recorded:
        raise SystemExit(f"frozen design hash mismatch: {canon} != {recorded}")
    bad = [p for p, h in design["code"]["modules"].items() if _sha(REPO / p) != h]
    if bad:
        raise SystemExit(f"frozen modules changed: {bad}")
    for k in ("confirmatory_materna",):
        d = design["data"][k]
        if _sha(REPO / d["cohort_file"]) != d["cohort_file_sha256"] or _sha(REPO / d["pool_file"]) != d["pool_file_sha256"]:
            raise SystemExit("cohort or pool file changed")
    dirty = _git("status", "--porcelain", "--untracked-files=no")
    if require_clean and dirty:
        raise SystemExit("working tree is not clean")
    return dict(design=design, hash=canon, head=_git("rev-parse", "HEAD"), dirty=bool(dirty))


STATE = None


def _manifest(out: Path, args, extra):
    m = dict(classification=CLASSIFICATION, frozen_design_hash=STATE["hash"], source_commit_at_start=STATE["head"],
             source_dirty_at_start=STATE["dirty"], source_commit_at_end=_git("rev-parse", "HEAD"), args=vars(args),
             python=platform.python_version(), machine=platform.machine(), finished=time.time(),
             outputs={p.name: _sha(p) for p in sorted(out.iterdir()) if p.name != "manifest.json"}, **extra)
    (out / "manifest.json").write_text(json.dumps(m, indent=1, default=str))


def _keys(design, scope):
    dev = [(d["trace"], str(d["vm_id"])) for d in design["data"]["development"]["instances"]]
    if scope == "dev":
        return dev
    coh = json.loads((REPO / design["data"]["confirmatory_materna"]["cohort_file"]).read_text())
    keys = [(e["trace"], str(e["vm_id"])) for e in coh["entities"]]
    if set(keys) & set(dev):
        raise SystemExit("development instance in the confirmatory cohort")
    if scope == "confirmatory":
        return keys
    raise ValueError(scope)


def _prepared(key, hl):
    from dynapm.eval.replay import prepare_vm_inputs
    from dynapm.v2.arrays import build_arrays
    from dynapm.v2 import policy as P
    inp = prepare_vm_inputs(key[0], key[1], repo_root=REPO, with_predictors=False, with_residuals=False)
    return P.prepare(build_arrays(inp, key), ewma_half_life_days=hl)


# ------------------------------------------------------------------ compact
def _compact(key):
    from dynapm.v2.global_model import compact_from_prepared
    try:
        return compact_from_prepared(_prepared(key, 2.0), key[0], key[1]), None   # compact holds no EWMA content
    except Exception as e:
        return None, (key, repr(e))


def stage_compact(args, design):
    kept = json.loads((REPO / design["data"]["confirmatory_materna"]["pool_file"]).read_text())
    keys = [(k["trace"], str(k["vm_id"])) for k in kept]
    out = OUT / "materna" / "compact" / args.tag; out.mkdir(parents=True, exist_ok=False)
    t0 = time.time()
    with ProcessPoolExecutor(args.workers) as ex:
        res = list(ex.map(_compact, keys, chunksize=8))
    items = [c for c, e in res if c is not None]
    errors = [e for c, e in res if e is not None]
    with open(out / "compact.pkl", "wb") as f:
        pickle.dump(items, f, protocol=5)
    (out / "errors.json").write_text(json.dumps(errors, default=str))
    same = _compare_compacts(items, pickle.load(open(DEV_COMPACT, "rb"))) if DEV_COMPACT.exists() else None
    _manifest(out, args, dict(n_items=len(items), n_errors=len(errors), wall_s=time.time() - t0,
                              identical_to_development_pool=same))
    print("items", len(items), "errors", len(errors), "identical_to_development_pool", same)


def _compare_compacts(a, b):
    if len(a) != len(b):
        return False
    bm = {c.key: c for c in b}
    for c in a:
        d = bm.get(c.key)
        if d is None or c.group != d.group or c.fold != d.fold or not np.array_equal(c.t, d.t) \
                or not np.array_equal(c.is_origin, d.is_origin) or not np.array_equal(c.X, d.X, equal_nan=True):
            return False
        for r in c.truth:
            for i in (0, 1):
                if not (np.array_equal(c.truth[r][i], d.truth[r][i], equal_nan=True)
                        and np.array_equal(c.base[r][i], d.base[r][i], equal_nan=True)):
                    return False
            if c.scale[r] != d.scale[r]:
                return False
    return True


# ------------------------------------------------------------------ global
def stage_global(args, design):
    from dynapm.v2.global_model import run_fold, N_FOLDS, DAY_MIN
    g = design["global_model_rq2"]
    if args.policy not in GLOBAL_POLICIES:
        raise SystemExit("policy not in the frozen design")
    with open(OUT / "materna" / "compact" / args.compact / "compact.pkl", "rb") as f:
        items = pickle.load(f)
    out = OUT / "materna" / "global" / args.tag; out.mkdir(parents=True, exist_ok=False)
    kw = dict(residual=True, params=dict(g["params"], objective="regression_l1"), threads=args.threads, scale=True)
    fp = g["frozen_policy"]
    if args.policy == "drift_inst":
        kw.update(adwin_delta=fp["adwin_delta"], inst_frac=fp["inst_frac"], min_gap_h=fp["min_gap_hours"])
    budgets = {}
    if args.policy == "budget":
        prior = json.loads((OUT / "materna" / "global" / args.budget_from / "logs.json").read_text())
        if json.loads((OUT / "materna" / "global" / args.budget_from / "manifest.json").read_text())["args"]["policy"] != "drift_inst":
            raise SystemExit("budget must be matched to the drift_inst run")
        budgets = {(l["group"], l["fold"]): max(0, len(l["retrain_times"]) - 1) for l in prior}
    preds, logs, t0 = {}, [], time.time()
    for group in sorted({c.group for c in items}):
        gi = [c for c in items if c.group == group]
        start = min(int(c.t.min()) for c in gi); end = max(int(c.t.max()) for c in gi)
        tau0 = (start + 7 * DAY_MIN) // 60 * 60
        for fold in range(N_FOLDS):
            p, log = run_fold(gi, fold, args.policy, tau0=tau0, end=end, budget=budgets.get((group, fold)), **kw)
            preds.update(p)
            logs.append(dict(group=group, fold=fold, tau0=tau0, end=end, **log))
            print(group, fold, args.policy, "fits", len(log["retrain_times"]), flush=True)
    with open(out / "predictions.pkl", "wb") as f:
        pickle.dump(preds, f, protocol=5)
    (out / "logs.json").write_text(json.dumps(logs, default=float))
    _manifest(out, args, dict(wall_s=time.time() - t0, n_instances=len(preds)))


# ------------------------------------------------------------------ eval
def _eval_vm(job):
    key, gpaths, cfgd = job
    try:
        from dynapm.v2 import policy as P, simulate as S
        c = cfgd["content_method_dynapm_v2"]
        pr = _prepared(key, c["ewma_half_life_days"])
        a = pr.arr
        rows = []
        for m in cfgd["comparators"]["baselines"]:
            rows.append(dict(method=m, **S.score(a, S.baseline(a, m))))
        fc = {n: pr.fixed[n] for n in c["candidates"]}
        gl = _load_global(key, gpaths)
        for pol, v in gl.items():
            fc[f"lgbm_global[{pol}]"] = v
        for name, f in fc.items():
            rows.append(dict(method=f"only:{name}", **S.score(a, P.single_replay(pr, f))))
        gc = c["gate"]
        cfg = P.GateConfig(K=gc["K_matured_forecasts"], margin=gc["margin"], n_min=gc["n_min"], rule=gc["rule"],
                           per_field=c["per_field"], w_class=gc["w_class"], eps_class=gc["eps_class"], eps_mae=gc["eps_mae"])
        use = {n: fc[n] for n in c["candidates"]}
        rep, sel = P.gated_replay(pr, use, cfg)
        r = S.score(a, rep); r.update(switches=int(sum(sel["switches"].values())))
        rows.append(dict(method="dynapm_v2", **r))
        rows.append(dict(method="random_switch", **P.random_switch_scores(
            pr, use, cfg, sel["switches"], draws=cfgd["comparators"]["random_switch_control"]["draws"])))
        rows.append(dict(method="oracle:gate_candidates", **P.oracle_scores(pr, use)))
        rows.append(dict(method="oracle:all", **P.oracle_scores(pr, fc)))
        for r in rows:
            r.update(trace=key[0], vm_id=key[1])
        return rows, None
    except Exception:
        return [], (key, traceback.format_exc())


_GCACHE = {}


def _load_global(key, gpaths):
    out = {}
    for pol, path in gpaths.items():
        if path not in _GCACHE:
            with open(path, "rb") as f:
                _GCACHE[path] = pickle.load(f)
        if key in _GCACHE[path]:
            out[pol] = _GCACHE[path][key]
    return out


def stage_eval(args, design):
    keys = _keys(design, args.scope)
    if args.limit:
        keys = keys[:args.limit]
    gpaths = {}
    for spec in args.globals or []:
        pol, tag = spec.split("=")
        base = OUT / "materna" / "global" / tag if not tag.startswith("dev:") else REPO / "results/v2_dev/global" / tag[4:]
        gpaths[pol] = str(base / ("predictions.pkl" if not tag.startswith("dev:") else "dev_predictions.pkl"))
    out = OUT / "materna" / "eval" / args.tag; out.mkdir(parents=True, exist_ok=False)
    t0 = time.time()
    jobs = [(k, gpaths, design) for k in keys]
    with ProcessPoolExecutor(args.workers) as ex:
        res = list(ex.map(_eval_vm, jobs, chunksize=4))
    rows = [r for rr, _ in res for r in rr]
    errors = [e for _, e in res if e is not None]
    pd.DataFrame(rows).to_parquet(out / "rows.parquet")
    (out / "errors.json").write_text(json.dumps(errors, default=str))
    _manifest(out, args, dict(wall_s=time.time() - t0, n_instances=len(keys), n_errors=len(errors), globals=gpaths))
    print("instances", len(keys), "rows", len(rows), "errors", len(errors), "wall", round(time.time() - t0), "s")


def main():
    global STATE
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=("verify", "compact", "global", "eval"))
    ap.add_argument("--tag")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--compact", default="frozen")
    ap.add_argument("--policy")
    ap.add_argument("--budget-from")
    ap.add_argument("--globals", nargs="*", help="policy=tag (tag 'dev:<run>' reads a development run)")
    ap.add_argument("--scope", choices=("dev", "confirmatory"), default="confirmatory")
    ap.add_argument("--limit", type=int, default=0, help="timing dry runs only")
    args = ap.parse_args()
    STATE = verify_freeze()
    design = STATE["design"]
    if args.stage == "verify":
        print(json.dumps(dict(frozen_design_hash=STATE["hash"], head=STATE["head"],
                              development=len(_keys(design, "dev")), confirmatory=len(_keys(design, "confirmatory")))))
        return
    {"compact": stage_compact, "global": stage_global, "eval": stage_eval}[args.stage](args, design)


if __name__ == "__main__":
    main()
