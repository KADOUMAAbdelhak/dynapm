"""Descriptive: which candidate the frozen DynAPM-v2 gate serves, per resource (not a test).

Re-runs the frozen gate (frozen design; Amendment 1 eps_mae on Google) on the same prepared
instances as eval/main and records, per instance and resource, the share of commits served by
each candidate. No confirmatory row is touched; nothing feeds any decision.
Output: results/v2_confirmatory/<corpus>/eval/<tag>/ (selection.parquet, errors.json, manifest.json).
"""
from __future__ import annotations

import argparse, json, sys, time, traceback, warnings
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pandas as pd

warnings.filterwarnings("ignore")
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from dynapm.scripts import task47_v2_confirmatory as T47            # noqa: E402
from dynapm.scripts import task48_v2_confirmatory_google as T48     # noqa: E402


def _sel(pr, key, design, eps_mae):
    from dynapm.v2 import policy as P
    c = design["content_method_dynapm_v2"]; gc = c["gate"]
    cfg = P.GateConfig(K=gc["K_matured_forecasts"], margin=gc["margin"], n_min=gc["n_min"], rule=gc["rule"],
                       per_field=c["per_field"], w_class=gc["w_class"], eps_class=gc["eps_class"], eps_mae=eps_mae)
    _, sel = P.gated_replay(pr, {n: pr.fixed[n] for n in c["candidates"]}, cfg)
    rows = []
    for r in ("cpu", "mem"):
        ch = [x[3] for x in sel["chosen"] if x[1] == r]
        cnt = Counter(ch)
        for n in c["candidates"]:
            rows.append(dict(trace=key[0], vm_id=key[1], resource=r, candidate=n, share=cnt.get(n, 0) / max(1, len(ch)),
                             n_commits=len(ch), switches=sum(v for k, v in sel["switches"].items() if k[0] == r)))
    return rows


def _materna(job):
    key, design = job
    try:
        pr = T47._prepared(key, design["content_method_dynapm_v2"]["ewma_half_life_days"])
        return _sel(pr, key, design, design["content_method_dynapm_v2"]["gate"]["eps_mae"]), None
    except Exception:
        return [], (key, traceback.format_exc())


def _google(job):
    canonical, cell, entity, bound, design, eps = job
    from dynapm.v2 import google_inputs as G
    key = G.entity_key(cell, entity)
    try:
        pr = T48._prepared(canonical, cell, entity, bound, design["content_method_dynapm_v2"]["ewma_half_life_days"])
        return _sel(pr, key, design, eps), None
    except Exception:
        return [], (key, traceback.format_exc())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("corpus", choices=("materna", "google-e", "google-g"))
    ap.add_argument("--tag", default="gate_selection")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()
    design, amend = T48.verify()
    out = T47.OUT / args.corpus / "eval" / args.tag
    out.mkdir(parents=True, exist_ok=False)
    t0 = time.time()
    if args.corpus == "materna":
        jobs, fn = [(k, design) for k in T47._keys(design, "confirmatory")], _materna
    else:
        from dynapm.v2 import google_inputs as G
        cell = args.corpus[-1]; bound = G.stage(REPO, cell)
        jobs = list(T48._iter_jobs(bound, cell, (design, amend["change"]["gate.eps_mae"]["google"]))); fn = _google
    with ProcessPoolExecutor(args.workers) as ex:
        res = list(ex.map(fn, jobs, chunksize=4))
    rows = [r for rr, _ in res for r in rr]; errors = [e for _, e in res if e is not None]
    pd.DataFrame(rows).to_parquet(out / "selection.parquet")
    (out / "errors.json").write_text(json.dumps(errors, default=str))
    T47._manifest(out, args, dict(amendment_1_hash=T47.STATE["amendment_1_hash"], n_instances=len(jobs),
                                  n_errors=len(errors), wall_s=time.time() - t0, classification_note="descriptive"))
    print(args.corpus, "instances", len(jobs), "errors", len(errors), "wall", round(time.time() - t0), "s")


if __name__ == "__main__":
    main()
