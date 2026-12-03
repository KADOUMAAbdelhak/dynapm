"""Descriptive outputs of the modern-baselines addendum (b43d74ab..., 'descriptive'); no tests, no verdicts.

1. gap closed: per corpus and endpoint, (method - persistence) / (oracle - persistence) on corpus means over the
   instances DynAPM is scored on. Oracle = per-read oracle over all DynAPM candidates as corrected by Amendment 2
   (eval/oracle_amend2, 'oracle:all'). The modern models are not among the oracle's candidates, so a share can
   exceed 100% or be negative.
2. cost per instance-day: training wall and host-CPU seconds (all weekly fits), inference wall, model size, from
   the merged run logs and piece manifests; instance-days = served 6-hour commit slots / 4. On MPS the host-CPU
   time excludes GPU time. Peak memory was not recorded by the runs and is reported as not available.
3. per tier: endpoint means per bootstrap-CPU volatility tier. Volatility = population std (ddof 0) of the
   instance's bootstrap CPU (the frozen tier definition of the Materna and Google cohorts); tertiles within the
   corpus cohort (Materna: the 1,576 retained VMs incl. the 18 development VMs; Google: the cell's 1,000
   instances); <= q1 low, <= q2 medium, else high.

  python dynapm/scripts/task57_v2_baselines_descriptive.py --tag main
"""
from __future__ import annotations

import argparse, hashlib, json, sys, time, warnings
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from dynapm.scripts import task52_v2_baselines as T52  # noqa: E402

CORPORA = ("materna", "google-e", "google-g")
MODELS = ("dlinear", "itransformer", "patchtst", "chronos2")
REF = ("only:persist", "only:ewma", "dynapm_v2", "only:lgbm_global[weekly]", "only:lgbm_global[drift_inst]")
F = ["cpu_class_accuracy", "memory_class_accuracy", "cpu_p95_mae", "mem_p95_mae"]
MAIN = REPO / "results/v2_confirmatory"
CHRONOS_WEIGHTS = Path.home() / ".cache/huggingface/hub/models--amazon--chronos-2/snapshots" / \
    "29ec3766d36d6f73f0696f85560a422f50e8498c/model.safetensors"


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def rows(c):
    main = pd.read_parquet(MAIN / c / "eval/main/rows.parquet")
    keys = set(main[main.method == "dynapm_v2"].trace + "|" + main[main.method == "dynapm_v2"].vm_id)
    parts = [main[main.method.isin(REF)], pd.read_parquet(MAIN / c / "eval/oracle_amend2/rows.parquet")]
    parts += [pd.read_parquet(T52.OUT / c / "eval" / f"conf-{m}" / "rows.parquet") for m in MODELS]
    r = pd.concat(parts, ignore_index=True)
    r["key"] = r.trace + "|" + r.vm_id
    r = r[r.key.isin(keys)]
    n = r.groupby("method").size()
    if (n != len(keys)).any():
        raise SystemExit(f"{c}: incomplete rows {n[n != len(keys)].to_dict()}")
    return r


def gap(c, r):
    m = r.groupby("method")[F].mean()
    out = []
    for meth in [*REF[1:], *[f"only:{x}" for x in MODELS]]:
        for f in F:
            den = m.loc["oracle:all", f] - m.loc["only:persist", f]
            out.append(dict(corpus=c, method=meth, endpoint=f, method_mean=m.loc[meth, f],
                            persist_mean=m.loc["only:persist", f], oracle_mean=m.loc["oracle:all", f],
                            share_closed=(m.loc[meth, f] - m.loc["only:persist", f]) / den if den else np.nan))
    return out


def cost(c):
    items = T52._items(c, "v1")
    keys = T52.served_keys(c, "confirmatory", items)
    inst_days = sum(int(np.sum(it.is_commit)) for it in items if it.key in keys) / 4
    out = []
    for m in MODELS:
        stage = "fm" if m == "chronos2" else "train"
        d = T52.OUT / c / stage / f"conf-{m}"
        man = json.loads((d / "manifest.json").read_text())
        piece_wall = sum(v["wall_s"] for v in man["merged_from"].values())
        if m == "chronos2":
            pm = [json.loads((T52.OUT / c / "fm" / t / "manifest.json").read_text()) for t in man["merged_from"]]
            row = dict(train_wall_s=0.0, train_cpu_s=0.0, n_fits=0, infer_wall_s=sum(p["wall_s"] for p in pm),
                       infer_cpu_s=sum(p["cpu_s"] for p in pm), model_bytes=CHRONOS_WEIGHTS.stat().st_size)
        else:
            logs = json.loads((d / "logs.json").read_text())
            fits = [f for l in logs for f in l["fits"]]
            row = dict(train_wall_s=sum(f["fit_wall_s"] for f in fits), train_cpu_s=sum(f["fit_cpu_s"] for f in fits),
                       n_fits=len(fits), infer_wall_s=sum(l["predict_wall_s"] for l in logs), infer_cpu_s=np.nan,
                       model_bytes=max(f["size_bytes"] for f in fits))
        out.append(dict(corpus=c, model=m, device=man["merged_from"][next(iter(man["merged_from"]))]["args"]["device"],
                        n_instances=len(keys), instance_days=inst_days, piece_wall_s=piece_wall, **row,
                        peak_memory="not recorded",
                        wall_s_per_instance_day=(row["train_wall_s"] + row["infer_wall_s"]) / inst_days,
                        piece_wall_s_per_instance_day=piece_wall / inst_days))
    return out


def _vol_materna(key):
    from dynapm.eval.replay import prepare_vm_inputs
    from dynapm.v2.arrays import build_arrays
    a = build_arrays(prepare_vm_inputs(key[0], key[1], repo_root=REPO, with_predictors=False, with_residuals=False), key)
    return "|".join(a.key), float(np.nanstd(a.extra["bootstrap"]["CPU usage [%]"].to_numpy(float)))


def _vol_google(job):
    from dynapm.v2 import google_inputs as G
    canonical, cell, entity, slim = job
    a = G.arrays(canonical, cell, entity, slim)
    return "|".join(a.key), float(np.nanstd(a.extra["bootstrap"]["CPU usage [%]"].to_numpy(float)))


def volatility(c, workers):
    with ProcessPoolExecutor(workers) as ex:
        if c == "materna":
            v = list(ex.map(_vol_materna, [it.key for it in T52._items(c, "v1")], chunksize=8))
        else:
            from dynapm.v2 import google_inputs as G
            bound = G.stage(REPO, c[-1]); slim = {"design": bound["design"]}
            v = list(ex.map(_vol_google, ((cn, c[-1], e, slim) for e, cn in G.entity_frames(bound)), chunksize=8))
    v = pd.DataFrame(v, columns=["key", "volatility"])
    q1, q2 = v.volatility.quantile([1 / 3, 2 / 3])
    v["tier"] = np.where(v.volatility <= q1, "low", np.where(v.volatility <= q2, "medium", "high"))
    return v, dict(q1=float(q1), q2=float(q2), n_cohort=len(v))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    T52.verify("confirmatory")
    out = T52.OUT / "analysis" / a.tag / "descriptive"; out.mkdir(parents=True, exist_ok=False)
    t0 = time.time(); G, C, P, V, cut = [], [], [], [], {}
    for c in CORPORA:
        r = rows(c)
        G += gap(c, r); C += cost(c)
        v, cut[c] = volatility(c, a.workers)
        V.append(v.assign(corpus=c))
        r = r.merge(v[["key", "tier"]], on="key", how="left", validate="many_to_one")
        if r.tier.isna().any():
            raise SystemExit(f"{c}: {r.tier.isna().sum()} rows without a tier")
        t = r.groupby(["tier", "method"])[F].mean().reset_index()
        t["n_instances"] = t.tier.map(r[r.method == "dynapm_v2"].groupby("tier").size())
        P.append(t.assign(corpus=c))
        print(c, "done", round(time.time() - t0), "s", flush=True)
    pd.DataFrame(G).to_csv(out / "gap_closed.csv", index=False)
    pd.DataFrame(C).to_csv(out / "cost.csv", index=False)
    pd.concat(P).to_csv(out / "per_tier.csv", index=False)
    pd.concat(V).to_csv(out / "volatility.csv", index=False)
    (out / "manifest.json").write_text(json.dumps(dict(
        classification="DESCRIPTIVE_ADDENDUM_F3", addendum_hash=T52.T47.STATE["addendum_hash"],
        config_hash=T52.T47.STATE.get("config_hash"), source_commit=T52.T47._git("rev-parse", "HEAD"),
        source_dirty=bool(T52.T47._git("status", "--porcelain", "--untracked-files=no")), tier_cutoffs=cut,
        outputs={p.name: sha(p) for p in sorted(out.glob("*.csv"))}, wall_s=time.time() - t0), indent=1))


if __name__ == "__main__":
    main()
