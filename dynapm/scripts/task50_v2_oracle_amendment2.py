"""Amendment 2: recompute the descriptive oracle rows with dynapm/v2/oracle.py.

Checks the frozen design (task47 `verify_freeze`), Amendment 1 and Amendment 2 hashes,
then, per corpus, recomputes oracle:gate_candidates and oracle:all from the same
candidates and the same global-model predictions as eval/main (paths read from its
manifest). Output: results/v2_confirmatory/<corpus>/eval/oracle_amend2/ (rows.parquet,
errors.json, manifest.json). No confirmatory row is touched. No outcome is printed.
"""
from __future__ import annotations

import argparse, hashlib, json, sys, time, traceback, warnings
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pandas as pd

warnings.filterwarnings("ignore")
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from dynapm.scripts import task47_v2_confirmatory as T47            # noqa: E402
from dynapm.scripts import task48_v2_confirmatory_google as T48     # noqa: E402

AMEND2 = REPO / "configs/dynapm_v2_amendment_2.json"
AMEND2_HASH = "c20e3b86d67c14dca8ae8e7ada44f324835fbd70ac255aa2ce09c5dbca97db77"


def verify():
    design, amend1 = T48.verify()
    a = json.loads(AMEND2.read_text())
    h = hashlib.sha256(json.dumps(a, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if h != AMEND2_HASH:
        raise SystemExit(f"amendment 2 hash mismatch: {h}")
    T47.STATE["amendment_2_hash"] = h
    return design


def _rows(pr, key, gpaths, design):
    from dynapm.v2 import oracle as O
    c = design["content_method_dynapm_v2"]
    use = {n: pr.fixed[n] for n in c["candidates"]}
    fc = dict(use)
    for pol, v in T47._load_global(key, gpaths).items():
        fc[f"lgbm_global[{pol}]"] = v
    if len(fc) != len(use) + len(gpaths):
        raise ValueError("global predictions missing")
    return [dict(method="oracle:gate_candidates", trace=key[0], vm_id=key[1], **O.oracle_scores(pr, use)),
            dict(method="oracle:all", trace=key[0], vm_id=key[1], **O.oracle_scores(pr, fc))]


def _materna(job):
    key, gpaths, design = job
    try:
        pr = T47._prepared(key, design["content_method_dynapm_v2"]["ewma_half_life_days"])
        return _rows(pr, key, gpaths, design), None
    except Exception:
        return [], (key, traceback.format_exc())


def _google(job):
    canonical, cell, entity, bound, gpaths, design = job
    from dynapm.v2 import google_inputs as G
    key = G.entity_key(cell, entity)
    try:
        pr = T48._prepared(canonical, cell, entity, bound, design["content_method_dynapm_v2"]["ewma_half_life_days"])
        return _rows(pr, key, gpaths, design), None
    except Exception:
        return [], (key, traceback.format_exc())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("corpus", choices=("materna", "google-e", "google-g"))
    ap.add_argument("--tag", default="oracle_amend2")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()
    design = verify()
    main_eval = T47.OUT / args.corpus / "eval" / "main"
    gpaths = json.loads((main_eval / "manifest.json").read_text())["globals"]
    out = T47.OUT / args.corpus / "eval" / args.tag
    out.mkdir(parents=True, exist_ok=False)
    t0 = time.time()
    if args.corpus == "materna":
        jobs = [(k, gpaths, design) for k in T47._keys(design, "confirmatory")]
        fn, n = _materna, len(jobs)
    else:
        from dynapm.v2 import google_inputs as G
        cell = args.corpus[-1]
        bound = G.stage(REPO, cell)
        jobs = list(T48._iter_jobs(bound, cell, (gpaths, design)))
        fn, n = _google, len(bound["entities"])
    with ProcessPoolExecutor(args.workers) as ex:
        res = list(ex.map(fn, jobs, chunksize=4))
    rows = [r for rr, _ in res for r in rr]; errors = [e for _, e in res if e is not None]
    pd.DataFrame(rows).to_parquet(out / "rows.parquet")
    (out / "errors.json").write_text(json.dumps(errors, default=str))
    T47._manifest(out, args, dict(amendment_1_hash=T47.STATE["amendment_1_hash"],
                                  amendment_2_hash=T47.STATE["amendment_2_hash"],
                                  n_instances=n, n_errors=len(errors), globals=gpaths, wall_s=time.time() - t0))
    print(args.corpus, "instances", n, "rows", len(rows), "errors", len(errors), "wall", round(time.time() - t0), "s")


if __name__ == "__main__":
    main()
