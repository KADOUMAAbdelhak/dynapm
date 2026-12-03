"""Descriptive 'never vs weekly' for the trained modern baselines (addendum b43d74ab..., 'descriptive'); no tests.

Per corpus, model and endpoint over the instances DynAPM is scored on: the mean under each policy, the paired
mean difference (weekly minus never; for class correctness higher is better, for p95 MAE lower is better), the
share of instances where weekly is better / equal / worse, and the training cost of each policy
(sum of fit wall and host-CPU seconds, number of fits).

  python dynapm/scripts/task58_v2_never_vs_weekly.py --tag main
"""
from __future__ import annotations

import argparse, hashlib, json, sys, time
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from dynapm.scripts import task52_v2_baselines as T52  # noqa: E402

CORPORA = ("materna", "google-e", "google-g")
MODELS = ("dlinear", "itransformer", "patchtst")
F = {"cpu_class_accuracy": 1, "memory_class_accuracy": 1, "cpu_p95_mae": -1, "mem_p95_mae": -1}


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    a = ap.parse_args()
    T52.verify("confirmatory")
    out = T52.OUT / "analysis" / a.tag / "never_vs_weekly"; out.mkdir(parents=True, exist_ok=False)
    res, cost, inputs = [], [], {}
    for c in CORPORA:
        main = pd.read_parquet(REPO / "results/v2_confirmatory" / c / "eval/main/rows.parquet")
        keys = set(main[main.method == "dynapm_v2"].trace + "|" + main[main.method == "dynapm_v2"].vm_id)
        for m in MODELS:
            r = {}
            for pol, tag in (("weekly", f"conf-{m}"), ("never", f"conf-{m}-never")):
                p = T52.OUT / c / "eval" / tag / "rows.parquet"; inputs[str(p)] = sha(p)
                d = pd.read_parquet(p); d.index = d.trace + "|" + d.vm_id
                if set(d.index) != keys:
                    raise SystemExit(f"{c} {tag}: instance set differs from DynAPM's")
                r[pol] = d.loc[sorted(keys)]
                logs = json.loads((T52.OUT / c / "train" / tag / "logs.json").read_text())
                fits = [f for l in logs for f in l["fits"]]
                cost.append(dict(corpus=c, model=m, policy=pol, n_fits=len(fits),
                                 train_wall_s=sum(f["fit_wall_s"] for f in fits), train_cpu_s=sum(f["fit_cpu_s"] for f in fits)))
            for f, sgn in F.items():
                w, n = r["weekly"][f].to_numpy(float), r["never"][f].to_numpy(float)
                d = (w - n) * sgn
                res.append(dict(corpus=c, model=m, endpoint=f, n=len(d), weekly_mean=float(np.mean(w)), never_mean=float(np.mean(n)),
                                weekly_minus_never=float(np.mean(w - n)), weekly_better_share=float(np.mean(d > 0)),
                                equal_share=float(np.mean(d == 0)), weekly_worse_share=float(np.mean(d < 0))))
    pd.DataFrame(res).to_csv(out / "fidelity.csv", index=False)
    pd.DataFrame(cost).to_csv(out / "cost.csv", index=False)
    (out / "manifest.json").write_text(json.dumps(dict(
        classification="DESCRIPTIVE_ADDENDUM_F3", addendum_hash=T52.T47.STATE["addendum_hash"],
        config_hash=T52.T47.STATE.get("config_hash"), source_commit=T52.T47._git("rev-parse", "HEAD"),
        source_dirty=bool(T52.T47._git("status", "--porcelain", "--untracked-files=no")), inputs_sha256=inputs,
        outputs={p.name: sha(p) for p in sorted(out.glob("*.csv"))}, written=time.strftime("%Y-%m-%d %H:%M %Z")), indent=1))


if __name__ == "__main__":
    main()
