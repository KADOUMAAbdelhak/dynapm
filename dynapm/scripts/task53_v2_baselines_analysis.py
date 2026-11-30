"""Family F3 analysis (addendum b43d74ab...): modern baselines vs persistence, EWMA, DynAPM and the
global LightGBM, per corpus, with the main design's effect definitions, bootstrap, verdict rules
and Holm within F3 per corpus (task49 functions, unchanged). Written before any confirmatory
output of the modern baselines exists.

  python dynapm/scripts/task53_v2_baselines_analysis.py --tag main --eval materna=<tag> google-e=<tag> google-g=<tag>
"""
from __future__ import annotations

import argparse, hashlib, json, sys, time
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import wilcoxon

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from dynapm.scripts import task47_v2_confirmatory as T47                     # noqa: E402
from dynapm.scripts import task49_v2_confirmatory_analysis as T49            # noqa: E402
from dynapm.scripts import task52_v2_baselines as T52                       # noqa: E402

TESTED = {"only:dlinear": "only:lgbm_global[weekly]", "only:patchtst": "only:lgbm_global[weekly]",
          "only:itransformer": "only:lgbm_global[weekly]", "only:chronos2": "only:lgbm_global[drift_inst]"}
COMMON = ["only:persist", "only:ewma", "dynapm_v2"]


def f3(rows, clusters, design, B, seed, label):
    st = design["statistics"]; mre = st["mre"]
    piv = {m: g.set_index("key") for m, g in rows.groupby("method")}
    W, n_cl = T49.weights(clusters, B, seed)
    res = []
    for meth, lgbm in TESTED.items():
        if meth not in piv:
            continue
        for comp in COMMON + [lgbm]:
            a, b = piv[meth], piv[comp].loc[piv[meth].index]
            for ep in T49.ENDPOINTS:
                new, old = a[ep].to_numpy(float), b[ep].to_numpy(float)
                d, pt, bs = T49.effect(new, old, ep, W)
                lo, hi = np.percentile(bs, [2.5, 97.5])
                nz = d[d != 0]
                p = float(wilcoxon(nz, alternative="two-sided").pvalue) if nz.size else 1.0
                m = mre[T49.MRE_KEY[ep]]
                res.append(dict(corpus=label, family="F3", method=meth, comparator=comp, endpoint=ep, n=len(d),
                                n_clusters=n_cl, n_nonzero=int(nz.size), point=float(pt), ci_lo=float(lo), ci_hi=float(hi),
                                median_diff=float(np.median(d)), p_wilcoxon=p, mre=m, ni_margin=m / 2))
    adj = T49.holm([r["p_wilcoxon"] for r in res])
    for r, q in zip(res, adj):
        r["p_holm"] = float(q)
        if r["ci_lo"] > 0 and r["point"] >= r["mre"]:
            v = "superior (CI>0, >= MRE)"
        elif r["ci_lo"] > 0:
            v = "better, below MRE"
        elif r["ci_hi"] < 0 and r["ci_lo"] < -r["ni_margin"]:
            v = "worse (beyond NI margin)"
        elif r["ci_hi"] < 0:
            v = "worse, within NI margin"
        elif r["ci_lo"] > -r["ni_margin"]:
            v = "no difference, non-inferior"
        else:
            v = "inconclusive"
        r["verdict"] = v
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--eval", nargs="+", required=True, help="corpus=tag of the task52 eval stage")
    args = ap.parse_args()
    add, conf = T52.verify("confirmatory")
    design = T47.STATE["design"]; st = design["statistics"]
    B, seed = st["bootstrap_B"], st["bootstrap_seed"]
    out = T52.OUT / "analysis" / args.tag; out.mkdir(parents=True, exist_ok=False)
    t0, allres, inputs = time.time(), [], {}
    for spec in args.eval:
        c, tag = spec.split("=")
        p_new = T52.OUT / c / "eval" / tag / "rows.parquet"
        p_main = T47.OUT / c / "eval" / "main" / "rows.parquet"
        inputs[c] = {str(p_new): hashlib.sha256(p_new.read_bytes()).hexdigest(),
                     str(p_main): hashlib.sha256(p_main.read_bytes()).hexdigest()}
        rows = pd.concat([pd.read_parquet(p_main), pd.read_parquet(p_new)], ignore_index=True)
        rows["key"] = rows.trace + "|" + rows.vm_id
        keys = rows[rows.method == "dynapm_v2"].key.to_numpy()
        rows = rows[rows.key.isin(keys)]
        if c == "materna":
            plans = [("primary: VM-identity clusters", pd.Series(keys).str.split("|").str[1].to_numpy())]
        else:
            plans = [("primary: instance", keys),
                     ("secondary: collection clusters", pd.Series(keys).str.split("|").str[1].str.split(":").str[0].to_numpy())]
        for name, cl in plans:
            for r in f3(rows, cl, design, B, seed, c):
                r["clustering"] = name; allres.append(r)
        print(c, "done", round(time.time() - t0), "s", flush=True)
    pd.DataFrame(allres).to_csv(out / "tests.csv", index=False)
    (out / "manifest.json").write_text(json.dumps(dict(
        frozen_design_hash=T47.STATE["hash"], addendum_hash=T47.STATE["addendum_hash"], config_hash=T47.STATE.get("config_hash"),
        source_commit=T47._git("rev-parse", "HEAD"), B=B, seed=seed, inputs_sha256=inputs, wall_s=time.time() - t0), indent=1))


if __name__ == "__main__":
    main()
