"""Modern forecasting baselines (addendum b43d74ab..., family F3): data, forecasts, scoring.

Every stage verifies the main frozen design (task47) and the addendum hash. Development runs
(--scope dev) touch only the 18 development VMs as served instances; confirmatory runs need the
configuration record (configs/dynapm_v2_addendum_baselines_config.json, hashed) and a clean tree.

Stages:
  prep   --corpus C                       raw series joined to the frozen compact rows (all pool items)
  fm     --corpus C --scope S             Chronos-2 quantile paths at commit slots of the served items
  train  --corpus C --scope S --model M --policy P [--cfg JSON]   cross-fitted trained model
  eval   --corpus C --scope S --preds name=path ...               single-candidate scores
  merge  --corpus C --scope S --stage-of fm|train --parts tag ...  union of pieces (checked complete, disjoint)
Pieces: train --group G --fold F runs one trace/cell and fold; fm --chunk i/N runs every N-th served item
(sorted keys). Seeds depend only on the fold and FM forecasts only on the item, so the merged pieces equal
one full run; merge refuses gaps and overlaps.
Outputs: results/v2_baselines/<corpus>/<stage>/<tag>/ with manifest.json.
"""
from __future__ import annotations

import argparse, hashlib, json, pickle, sys, time, traceback, warnings
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from dynapm.scripts import task47_v2_confirmatory as T47   # noqa: E402

ADD = REPO / "configs/dynapm_v2_addendum_baselines.json"
ADD_HASH_FILE = REPO / "configs/dynapm_v2_addendum_baselines.sha256"
CONF = REPO / "configs/dynapm_v2_addendum_baselines_config.json"
OUT = REPO / "results/v2_baselines"
FM_LEVELS = (0.5, 0.7, 0.8, 0.9)


def canon(d):
    return hashlib.sha256(json.dumps(d, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def verify(scope):
    T47.STATE = T47.verify_freeze(require_clean=(scope == "confirmatory"))
    add = json.loads(ADD.read_text())
    h = canon(add)
    if h != ADD_HASH_FILE.read_text().split()[0]:
        raise SystemExit(f"addendum hash mismatch: {h}")
    T47.STATE["addendum_hash"] = h
    conf = None
    if scope == "confirmatory":
        if not CONF.exists() or not CONF.with_suffix(".sha256").exists():
            raise SystemExit("configuration record not frozen; confirmatory runs refused")
        conf = json.loads(CONF.read_text())
        if canon(conf) != CONF.with_suffix(".sha256").read_text().split()[0]:
            raise SystemExit("configuration record hash mismatch")
        T47.STATE["config_hash"] = canon(conf)
    return add, conf


def _out(corpus, stage, tag):
    p = OUT / corpus / stage / tag
    p.mkdir(parents=True, exist_ok=False)
    return p


def _manifest(out, args, extra):
    import platform
    try:
        import torch, chronos
        vers = dict(torch=torch.__version__, chronos=getattr(chronos, "__version__", "?"))
    except Exception:
        vers = {}
    m = dict(classification="CONFIRMATORY_ADDENDUM_F3" if args.scope == "confirmatory" else "DEVELOPMENT",
             frozen_design_hash=T47.STATE["hash"], addendum_hash=T47.STATE["addendum_hash"],
             config_hash=T47.STATE.get("config_hash"), source_commit=T47._git("rev-parse", "HEAD"),
             source_dirty=bool(T47._git("status", "--porcelain", "--untracked-files=no")), args=vars(args),
             python=platform.python_version(), packages=vers, finished=time.time(),
             outputs={p.name: T47._sha(p) for p in sorted(out.iterdir()) if p.name != "manifest.json"}, **extra)
    (out / "manifest.json").write_text(json.dumps(m, indent=1, default=str))


def _compact_path(corpus):
    return T47.OUT / corpus / "compact" / "frozen" / "compact.pkl"


def dev_keys():
    design = T47.STATE["design"]
    return {(d["trace"], str(d["vm_id"])) for d in design["data"]["development"]["instances"]}


def served_keys(corpus, scope, items):
    if corpus == "materna":
        dev = dev_keys()
        if scope == "dev":
            return dev
        conf = set(T47._keys(T47.STATE["design"], "confirmatory"))
        return conf
    if scope == "dev":
        raise SystemExit("no development instances in the Google cells")
    return {it.key for it in items}


# ------------------------------------------------------------------ prep
def _arrays_materna(key):
    from dynapm.eval.replay import prepare_vm_inputs
    from dynapm.v2.arrays import build_arrays
    inp = prepare_vm_inputs(key[0], key[1], repo_root=REPO, with_predictors=False, with_residuals=False)
    return build_arrays(inp, key)


def _decision(arr):
    from dynapm.v2.policy import HOUR
    from dynapm.v2.simulate import periodic_commit_slots
    first = arr.stream_first % HOUR
    O = np.arange(first, len(arr.grid), HOUR)
    O = O[arr.trail24["cpu"]["count"][O] >= 200]
    commits, _ = periodic_commit_slots(arr, 6.0)
    cs = np.array([c for c, _ in commits], dtype=int)
    return np.unique(np.concatenate([O, cs])), cs


def _prep_one(job):
    corpus, compact, extra = job
    from dynapm.v2.deep import item_from
    try:
        if corpus == "materna":
            arr = _arrays_materna(compact.key)
        else:
            from dynapm.v2 import google_inputs as G
            canonical, entity, bound = extra
            arr = G.arrays(canonical, corpus[-1], entity, bound)
        D, cs = _decision(arr)
        return item_from(arr, compact, D, cs), None
    except Exception:
        return None, (compact.key, traceback.format_exc())


def stage_prep(args, add, conf):
    with open(_compact_path(args.corpus), "rb") as f:
        compacts = pickle.load(f)
    if args.corpus == "materna":
        jobs = [("materna", c, None) for c in compacts]
    else:
        from dynapm.v2 import google_inputs as G
        cell = args.corpus[-1]
        bound = G.stage(REPO, cell)
        slim = {"design": bound["design"]}
        bykey = {c.key: c for c in compacts}
        jobs = []
        for entity, canonical in G.entity_frames(bound):
            k = G.entity_key(cell, entity)
            if k in bykey:
                jobs.append((args.corpus, bykey[k], (canonical, entity, slim)))
    out = _out(args.corpus, "prep", args.tag); t0 = time.time()
    with ProcessPoolExecutor(args.workers) as ex:
        res = list(ex.map(_prep_one, jobs, chunksize=4))
    items = [i for i, e in res if i is not None]; errors = [e for i, e in res if e is not None]
    with open(out / "items.pkl", "wb") as f:
        pickle.dump(items, f, protocol=5)
    (out / "errors.json").write_text(json.dumps(errors, default=str))
    _manifest(out, args, dict(n_items=len(items), n_errors=len(errors), n_compact=len(compacts), wall_s=time.time() - t0))
    print("items", len(items), "errors", len(errors), "of", len(compacts), "wall", round(time.time() - t0), "s")


def _items(corpus, tag):
    with open(OUT / corpus / "prep" / tag / "items.pkl", "rb") as f:
        return pickle.load(f)


# ------------------------------------------------------------------ pieces
def fm_chunk(served, chunk):
    served = sorted(served, key=lambda it: it.key)
    if not chunk:
        return served
    i, n = map(int, chunk.split("/"))
    return served[i::n]


def train_pieces(items, keys):
    """(group, fold) pairs that serve at least one scoped instance, in run order."""
    from dynapm.v2.global_model import N_FOLDS
    return [(g, f) for g in sorted({it.group for it in items}) for f in range(N_FOLDS)
            if any(it.group == g and it.fold == f and it.key in keys for it in items)]


def stage_merge(args, add, conf):
    items = _items(args.corpus, args.prep)
    keys = served_keys(args.corpus, args.scope, items)
    preds, logs, parts = {}, [], {}
    for tag in args.parts:
        d = OUT / args.corpus / args.stage_of / tag
        m = json.loads((d / "manifest.json").read_text())
        if m["args"]["scope"] != args.scope:
            raise SystemExit(f"{tag}: scope {m['args']['scope']}")
        with open(d / "predictions.pkl", "rb") as f:
            p = pickle.load(f)
        if set(p) & set(preds):
            raise SystemExit(f"{tag}: overlapping instances")
        preds.update(p)
        if (d / "logs.json").exists():
            logs += json.loads((d / "logs.json").read_text())
        parts[tag] = dict(sha256=m["outputs"]["predictions.pkl"], args=m["args"], wall_s=m.get("wall_s"),
                          source_commit=m["source_commit"], config_hash=m.get("config_hash"))
    if args.stage_of == "train":
        got = sorted((l["group"], l["fold"]) for l in logs)
        if got != sorted(train_pieces(items, keys)):
            raise SystemExit(f"train pieces incomplete or duplicated: {len(got)} of {len(train_pieces(items, keys))}")
        if len({json.dumps(v["args"].get("cfg")) for v in parts.values()}) != 1 or \
           len({(v["args"]["model"], v["args"]["policy"]) for v in parts.values()}) != 1:
            raise SystemExit("pieces differ in model, policy or configuration")
    want = {it.key for it in items if it.key in keys} if args.stage_of == "fm" else \
           {it.key for it in items if it.key in keys and (it.group, it.fold) in set(train_pieces(items, keys))}
    if set(preds) != want:
        raise SystemExit(f"merged instances {len(preds)} != expected {len(want)}")
    out = _out(args.corpus, args.stage_of, args.tag)
    with open(out / "predictions.pkl", "wb") as f:
        pickle.dump(preds, f, protocol=5)
    if logs:
        (out / "logs.json").write_text(json.dumps(logs, default=float))
    _manifest(out, args, dict(merged_from=parts, n_served=len(preds)))
    print("merged", len(args.parts), "pieces,", len(preds), "instances")


# ------------------------------------------------------------------ fm
def stage_fm(args, add, conf):
    import torch
    from chronos import Chronos2Pipeline
    from dynapm.v2.deep import fm_contexts, fm_reduce, FM_HORIZON
    from dynapm.v2.arrays import RESOURCES
    items = _items(args.corpus, args.prep)
    keys = served_keys(args.corpus, args.scope, items)
    served = fm_chunk([it for it in items if it.key in keys], args.chunk)
    fmr = add["foundation_model"]
    pipe = Chronos2Pipeline.from_pretrained("amazon/chronos-2", revision=fmr["revision"], device_map=args.device)
    out = _out(args.corpus, "fm", args.tag); t0 = time.time(); c0 = time.process_time()
    preds, n_series = {}, 0
    for k, it in enumerate(served):
        rows = np.flatnonzero(it.is_commit)
        p = {r: {"mean": np.full(len(it.t), np.nan), **{f"p95@{lv}": np.full(len(it.t), np.nan) for lv in FM_LEVELS}}
             for r in RESOURCES}
        for r in RESOURCES:
            ctx = fm_contexts(it, rows, r)
            ok = np.isfinite(ctx).sum(1) >= 2
            for i in range(0, ok.sum(), args.batch):
                sel = np.flatnonzero(ok)[i:i + args.batch]
                q, _ = pipe.predict_quantiles([torch.from_numpy(c) for c in ctx[sel]], prediction_length=FM_HORIZON,
                                              quantile_levels=list(FM_LEVELS))
                qa = np.stack([x[0].float().numpy() for x in q])          # n, 288, levels
                red = fm_reduce(qa, FM_LEVELS)
                p[r]["mean"][rows[sel]] = red["mean"]
                for lv in FM_LEVELS:
                    p[r][f"p95@{lv}"][rows[sel]] = red["p95"][lv]
                n_series += len(sel)
        preds[it.key] = p
        if k % 50 == 0:
            print(k, len(served), round(time.time() - t0), "s", flush=True)
    with open(out / "predictions.pkl", "wb") as f:
        pickle.dump(preds, f, protocol=5)
    _manifest(out, args, dict(n_served=len(served), n_series=n_series, wall_s=time.time() - t0,
                              cpu_s=time.process_time() - c0, revision=fmr["revision"]))
    print("served", len(served), "series", n_series, "wall", round(time.time() - t0), "s")


# ------------------------------------------------------------------ train
def stage_train(args, add, conf):
    from dynapm.v2.deep import run_fold, DAY_MIN
    from dynapm.v2.global_model import N_FOLDS
    items = _items(args.corpus, args.prep)
    keys = served_keys(args.corpus, args.scope, items)
    cfg = json.loads(args.cfg) if args.cfg else conf["trained_models"][args.model]
    cap = 200_000                                   # addendum: training rows per fit capped at 200,000
    out = _out(args.corpus, "train", args.tag); t0 = time.time()
    preds, logs = {}, []
    for group in sorted({it.group for it in items}):
        gi = [it for it in items if it.group == group]
        start = min(int(it.t.min()) for it in gi); end = max(int(it.t.max()) for it in gi)
        tau0 = (start + 7 * DAY_MIN) // 60 * 60
        if args.group is not None and group != args.group:
            continue
        for fold in range(N_FOLDS):
            if not any(it.key in keys and it.fold == fold for it in gi):
                continue
            if args.fold is not None and fold != args.fold:
                continue
            # serve only the scoped instances; train on all other-fold pool instances (as the global model)
            pool = [it for it in gi if it.fold != fold or it.key in keys]
            p, log = run_fold(pool, fold, args.model, cfg, args.policy, tau0=tau0, end=end, cap=cap,
                              seed=args.seed + 1000 * fold, device=args.device)
            preds.update({k: v for k, v in p.items() if k in keys})
            logs.append(dict(group=group, fold=fold, tau0=tau0, end=end, **log))
            print(group, fold, args.model, args.policy, "fits", len(log["fits"]),
                  "wall", round(time.time() - t0), "s", flush=True)
    with open(out / "predictions.pkl", "wb") as f:
        pickle.dump(preds, f, protocol=5)
    (out / "logs.json").write_text(json.dumps(logs, default=float))
    _manifest(out, args, dict(cfg=cfg, cap=cap, n_served=len(preds), wall_s=time.time() - t0))


# ------------------------------------------------------------------ eval
_PC = {}


def _load(path):
    if path not in _PC:
        with open(path, "rb") as f:
            _PC[path] = pickle.load(f)
    return _PC[path]


def _fc(entry, fm_level):
    from dynapm.v2.arrays import RESOURCES
    if isinstance(entry["cpu"], dict):                     # foundation model: pick the p95 level
        return {r: (entry[r]["mean"], entry[r][f"p95@{fm_level}"]) for r in RESOURCES}
    return entry


def _eval_one(job):
    corpus, key, extra, preds, fm_levels = job
    from dynapm.v2 import policy as P, simulate as S
    try:
        if corpus == "materna":
            pr = T47._prepared(key, 1.0)
        else:
            from dynapm.scripts import task48_v2_confirmatory_google as T48
            canonical, entity, bound = extra
            pr = T48._prepared(canonical, corpus[-1], entity, bound, 1.0)
        rows = []
        for name, path in preds.items():
            d = _load(path)
            if key not in d:
                continue
            levels = fm_levels if isinstance(d[key]["cpu"], dict) else [None]
            for lv in levels:
                fc = _fc(d[key], lv)
                for r in fc:
                    fc[r] = (np.asarray(fc[r][0], float), np.asarray(fc[r][1], float))
                nm = name if lv is None or len(levels) == 1 else f"{name}@{lv}"
                rows.append(dict(method=f"only:{nm}", trace=key[0], vm_id=key[1], **S.score(pr.arr, P.single_replay(pr, fc))))
        return rows, None
    except Exception:
        return [], (key, traceback.format_exc())


def stage_eval(args, add, conf):
    preds = dict(s.split("=", 1) for s in args.preds)
    items = _items(args.corpus, args.prep)
    keys = served_keys(args.corpus, args.scope, items)
    fm_levels = list(FM_LEVELS) if args.scope == "dev" else [conf["foundation_model"]["p95_level"]]
    if args.corpus == "materna":
        jobs = [("materna", k, None, preds, fm_levels) for k in sorted(keys)]
    else:
        from dynapm.v2 import google_inputs as G
        cell = args.corpus[-1]; bound = G.stage(REPO, cell); slim = {"design": bound["design"]}
        jobs = [(args.corpus, G.entity_key(cell, e), (c, e, slim), preds, fm_levels)
                for e, c in G.entity_frames(bound) if G.entity_key(cell, e) in keys]
    out = _out(args.corpus, "eval", args.tag); t0 = time.time()
    with ProcessPoolExecutor(args.workers) as ex:
        res = list(ex.map(_eval_one, jobs, chunksize=2))
    rows = [r for rr, _ in res for r in rr]; errors = [e for _, e in res if e is not None]
    pd.DataFrame(rows).to_parquet(out / "rows.parquet")
    (out / "errors.json").write_text(json.dumps(errors, default=str))
    _manifest(out, args, dict(n_instances=len(jobs), n_rows=len(rows), n_errors=len(errors), wall_s=time.time() - t0, preds=preds))
    print("instances", len(jobs), "rows", len(rows), "errors", len(errors))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=("prep", "fm", "train", "eval", "merge"))
    ap.add_argument("--corpus", choices=("materna", "google-e", "google-g"), required=True)
    ap.add_argument("--scope", choices=("dev", "confirmatory"), default="dev")
    ap.add_argument("--tag", required=True)
    ap.add_argument("--prep", default="v1")
    ap.add_argument("--model", choices=("dlinear", "patchtst", "itransformer"))
    ap.add_argument("--policy", choices=("never", "weekly"), default="never")
    ap.add_argument("--cfg")
    ap.add_argument("--seed", type=int, default=20251130)
    ap.add_argument("--device", default="mps")
    ap.add_argument("--batch", type=int, default=64)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--preds", nargs="*", default=[])
    ap.add_argument("--group", help="train: one trace (Materna) or cell group only")
    ap.add_argument("--fold", type=int, help="train: one fold only")
    ap.add_argument("--chunk", help="fm: i/N, every N-th served item from i (sorted keys)")
    ap.add_argument("--stage-of", choices=("fm", "train"), help="merge: which stage's pieces")
    ap.add_argument("--parts", nargs="*", default=[], help="merge: piece tags")
    args = ap.parse_args()
    add, conf = verify(args.scope)
    {"prep": stage_prep, "fm": stage_fm, "train": stage_train, "eval": stage_eval, "merge": stage_merge}[args.stage](args, add, conf)


if __name__ == "__main__":
    main()
