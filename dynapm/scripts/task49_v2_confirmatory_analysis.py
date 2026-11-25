"""DynAPM v2 confirmatory analysis (frozen design a97d2487... + Amendment 1).

Families (frozen `statistics`), per corpus, never pooled:
  F1: dynapm_v2 vs {persist, pw_6h, best fixed candidate (ewma), static, static_24h} x 4 fidelity endpoints
  F2: global model drift_inst vs {budget, never, daily, weekly} x 4 fidelity endpoints (global model alone)
Unit: instance, paired differences, oriented so that positive = the tested method is better.
  class correctness: mean paired difference in percentage points;
  p95 MAE: relative gain 100 * (mean MAE_comparator - mean MAE_method) / mean MAE_comparator
           (ratio of means, as for the development MRE anchors).
Intervals: 95% percentile bootstrap, B = 10,000, seed 20251022; clusters resampled with replacement.
  Materna primary: VM-identity clusters (VM IDs recur across the three traces).
  Google primary: instance; secondary: collection clusters.
Test: Wilcoxon two-sided, zero differences dropped; Holm within family.
Superiority: CI excludes zero and point estimate >= MRE. Non-inferiority: lower CI bound > -MRE/2.
Inputs: results/v2_confirmatory/<corpus>/eval/main/rows.parquet. Output: results/v2_confirmatory/analysis/<tag>/.
"""
from __future__ import annotations

import argparse, hashlib, json, subprocess, sys, time
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import wilcoxon

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from dynapm.scripts import task47_v2_confirmatory as T47   # noqa: E402

CORPORA = ("materna", "google-e", "google-g")
ENDPOINTS = ("cpu_class_accuracy", "memory_class_accuracy", "cpu_p95_mae", "mem_p95_mae")
MRE_KEY = {"cpu_class_accuracy": "cpu_class_pp", "memory_class_accuracy": "memory_class_pp",
           "cpu_p95_mae": "cpu_p95_mae_rel_pct", "mem_p95_mae": "mem_p95_mae_rel_pct"}
F1 = ("dynapm_v2", ["only:persist", "pw_6h", "only:ewma", "static", "static_24h"])
F2 = ("only:lgbm_global[drift_inst]", ["only:lgbm_global[budget]", "only:lgbm_global[never]",
                                       "only:lgbm_global[daily]", "only:lgbm_global[weekly]"])


def holm(p):
    p = np.asarray(p, float); o = np.argsort(p); m = len(p); adj = np.empty(m); run = 0.0
    for r, i in enumerate(o):
        run = max(run, min(1.0, (m - r) * p[i])); adj[i] = run
    return adj


def weights(clusters, B, seed):
    """Cluster bootstrap as multinomial cluster counts, expanded to instances: (B, n) int32."""
    codes, uniq = pd.factorize(clusters)
    rng = np.random.default_rng(seed)
    cnt = rng.multinomial(len(uniq), np.full(len(uniq), 1 / len(uniq)), size=B).astype(np.int32)
    return cnt[:, codes], len(uniq)


def wmedian(x, W):
    o = np.argsort(x, kind="stable"); xs = x[o]; c = np.cumsum(W[:, o], axis=1)
    half = c[:, -1:] / 2.0
    return xs[(c >= half).argmax(axis=1)]


def effect(new, comp, ep, W):
    if ep.endswith("_class_accuracy"):
        d = 100.0 * (new - comp)                      # pp, positive = better
        pt = d.mean(); bs = (W @ d) / W.sum(axis=1)
    else:
        d = comp - new                                # MAE units, positive = better
        pt = 100.0 * (comp.mean() - new.mean()) / comp.mean()
        bs = 100.0 * (1.0 - (W @ new) / (W @ comp))
    return d, pt, bs


def analyse(rows, clusters, design, B, seed, label):
    st = design["statistics"]; mre = st["mre"]
    piv = {m: g.set_index("key") for m, g in rows.groupby("method")}
    W, n_clusters = weights(clusters, B, seed)
    out = []
    for fam, (meth, comps) in (("F1", F1), ("F2", F2)):
        res = []
        for comp in comps:
            a, b = piv[meth], piv[comp].loc[piv[meth].index]
            for ep in ENDPOINTS:
                new, old = a[ep].to_numpy(float), b[ep].to_numpy(float)
                if np.isnan(new).any() or np.isnan(old).any():
                    raise SystemExit(f"NaN in {meth}/{comp}/{ep}")
                d, pt, bs = effect(new, old, ep, W)
                lo, hi = np.percentile(bs, [2.5, 97.5])
                med = float(np.median(d))            # pp for class, MAE units for p95
                mlo, mhi = np.percentile(wmedian(d, W), [2.5, 97.5])
                nz = d[d != 0]
                p = float(wilcoxon(nz, alternative="two-sided").pvalue) if nz.size else 1.0
                m = mre[MRE_KEY[ep]]
                res.append(dict(corpus=label, family=fam, method=meth, comparator=comp, endpoint=ep,
                                n=len(d), n_clusters=n_clusters, n_nonzero=int(nz.size),
                                point=float(pt), ci_lo=float(lo), ci_hi=float(hi),
                                median_diff=med, median_ci_lo=float(mlo), median_ci_hi=float(mhi),
                                better=int((d > 0).sum()), worse=int((d < 0).sum()),
                                mean_method=float(new.mean() * (100 if ep.endswith("_class_accuracy") else 1)),
                                mean_comparator=float(old.mean() * (100 if ep.endswith("_class_accuracy") else 1)),
                                p_wilcoxon=p, mre=m, ni_margin=m / 2))
        adj = holm([r["p_wilcoxon"] for r in res])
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
        out += res
    return out


def descriptive(rows, label):
    cols = list(ENDPOINTS) + ["n_refresh_events", "n_field_value_changes", "switches"]
    g = rows.groupby("method")[cols].agg(["mean", "median"])
    g.columns = [f"{a}_{b}" for a, b in g.columns]
    for ep in ("cpu_class_accuracy", "memory_class_accuracy"):
        g[[f"{ep}_mean", f"{ep}_median"]] *= 100
    g.insert(0, "corpus", label)
    return g.reset_index()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--B", type=int)
    args = ap.parse_args()
    state = T47.verify_freeze()
    design = state["design"]; st = design["statistics"]
    B = args.B or st["bootstrap_B"]; seed = st["bootstrap_seed"]
    out = T47.OUT / "analysis" / args.tag; out.mkdir(parents=True, exist_ok=False)
    t0 = time.time(); allres, desc, inputs = [], [], {}
    for c in CORPORA:
        p = T47.OUT / c / "eval" / "main" / "rows.parquet"
        inputs[c] = hashlib.sha256(p.read_bytes()).hexdigest()
        rows = pd.read_parquet(p)
        rows["key"] = rows.trace + "|" + rows.vm_id
        keys = rows[rows.method == "dynapm_v2"].key.to_numpy()
        if c == "materna":
            vm =pd.Series(keys).str.split("|").str[1].to_numpy()
            plans = [("primary: VM-identity clusters", vm)]
        else:
            plans = [("primary: instance", keys),
                     ("secondary: collection clusters", pd.Series(keys).str.split("|").str[1].str.split(":").str[0].to_numpy())]
        for name, cl in plans:
            for r in analyse(rows, cl, design, B, seed, c):
                r["clustering"] = name; allres.append(r)
        desc.append(descriptive(rows, c))
        print(c, "done", round(time.time() - t0), "s", flush=True)
    res = pd.DataFrame(allres); res.to_csv(out / "tests.csv", index=False)
    pd.concat(desc).to_csv(out / "descriptive.csv", index=False)
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (out / "manifest.json").write_text(json.dumps(dict(
        frozen_design_hash=state["hash"], source_commit=head, source_dirty=state["dirty"], B=B, seed=seed,
        inputs_sha256=inputs, wall_s=time.time() - t0,
        effect_orientation="positive = tested method better; class in pp, MAE as relative gain of means (%)"), indent=1))


if __name__ == "__main__":
    main()
