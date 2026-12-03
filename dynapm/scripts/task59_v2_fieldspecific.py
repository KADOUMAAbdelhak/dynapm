"""Field-specific DynAPM (exploratory; rule configs/dynapm_v2_phase2_fieldspecific_rule.json, 3003282b...).

  select   apply the rule on the 18 Materna development VMs and write the selection record
           (results/v2_phase2/fieldspecific/selection.json); refuses to overwrite
  replay   compose the configuration on the confirmatory instances of all corpora and compare it with
           persistence, PW-6h, dynapm_v2 and the Amendment-2 oracle (descriptive: paired effects with the main
           design's effect definitions and cluster bootstrap, medians next to means; no Holm family, no verdicts)

Composition: endpoints are scored per field at the same verified reads (dynapm.v2.simulate.score), so the
configuration's class endpoints are dynapm_v2's and its p95 endpoints are only:<chosen>'s on every instance.

  python dynapm/scripts/task59_v2_fieldspecific.py select
  python dynapm/scripts/task59_v2_fieldspecific.py replay --tag main
"""
from __future__ import annotations

import argparse, hashlib, json, sys, time
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from dynapm.scripts import task47_v2_confirmatory as T47              # noqa: E402
from dynapm.scripts import task49_v2_confirmatory_analysis as T49     # noqa: E402

RULE = REPO / "configs/dynapm_v2_phase2_fieldspecific_rule.json"
OUT = REPO / "results/v2_phase2/fieldspecific"
BASE = REPO / "results/v2_baselines"
MAIN = REPO / "results/v2_confirmatory"
CORPORA = ("materna", "google-e", "google-g")
CLASS = ["cpu_class_accuracy", "memory_class_accuracy"]
P95 = ["cpu_p95_mae", "mem_p95_mae"]
COMPARATORS = ["only:persist", "pw_6h", "dynapm_v2", "oracle:all"]
FS = "dynapm_fs"


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def check_rule():
    h = (RULE.with_suffix(".json.sha256")).read_text().split()[0]
    if sha(RULE) != h:
        raise SystemExit("rule file does not match its hash")
    return h


def dev_rows():
    dv = pd.read_parquet(MAIN / "materna/eval/devcheck/rows.parquet")
    fm = pd.read_parquet(BASE / "materna/eval/fm-dev/rows.parquet")
    r = pd.concat([dv[dv.method == "only:lgbm_global[drift_inst]"],
                   pd.read_parquet(BASE / "materna/eval/dev-dlinear-weekly/rows.parquet"),
                   pd.read_parquet(BASE / "materna/eval/dev-itransformer-weekly/rows.parquet"),
                   fm[fm.method == "only:chronos2@0.8"].assign(method="only:chronos2")])
    keys = set(dv.trace + "|" + dv.vm_id)
    if (r.groupby("method").apply(lambda g: set(g.trace + "|" + g.vm_id) != keys)).any():
        raise SystemExit("development rows do not cover the 18 development VMs for every candidate")
    return r


def select(a):
    h = check_rule()
    p = OUT / "selection.json"
    if p.exists():
        raise SystemExit("selection record exists; not overwritten")
    m = dev_rows().groupby("method")[P95].mean()
    rk = m.rank(method="average"); m["mean_rank"] = rk.mean(axis=1)
    m = m.sort_values("mean_rank")
    if (m.mean_rank == m.mean_rank.iloc[0]).sum() > 1:
        raise SystemExit("tie on mean rank: apply the cost tie-break by hand and record it")
    chosen = m.index[0]
    OUT.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(dict(rule_sha256=h, chosen_p95_source=chosen, dev_means=m.round(6).to_dict(orient="index"),
                                 source_commit=T47._git("rev-parse", "HEAD"), written=time.strftime("%Y-%m-%d %H:%M %Z")), indent=1) + "\n")
    print(m.to_string()); print("chosen", chosen)


def corpus_rows(c, src):
    main = pd.read_parquet(MAIN / c / "eval/main/rows.parquet")
    orc = pd.read_parquet(MAIN / c / "eval/oracle_amend2/rows.parquet")
    r = pd.concat([main[main.method.isin(["only:persist", "pw_6h", "dynapm_v2", src])], orc[orc.method == "oracle:all"]])
    r["key"] = r.trace + "|" + r.vm_id
    keys = r[r.method == "dynapm_v2"].key
    piv = {m: g.set_index("key").loc[keys] for m, g in r.groupby("method")}
    a, b = piv["dynapm_v2"], piv[src]
    if (a.n_eval_points_verified.to_numpy() != b.n_eval_points_verified.to_numpy()).any():
        raise SystemExit(f"{c}: dynapm_v2 and {src} are scored on different reads")
    fs = a.copy()
    fs[P95] = b[P95].to_numpy()
    for f in ("cpu_p95", "mem_p95"):
        fs[f"n_{f}_value_changes"] = b[f"n_{f}_value_changes"].to_numpy()
    fs["n_field_value_changes"] = fs[[f"n_{f}_value_changes" for f in ("cpu_class", "memory_class", "cpu_p95", "mem_p95")]].sum(axis=1)
    piv[FS] = fs.assign(method=FS)
    return piv, keys.to_numpy()


def replay(a):
    h = check_rule()
    sel = json.loads((OUT / "selection.json").read_text())
    if sel["rule_sha256"] != h:
        raise SystemExit("selection record was made under another rule")
    src = sel["chosen_p95_source"]
    T47.STATE = T47.verify_freeze()
    st = T47.STATE["design"]["statistics"]; B, seed, mre = st["bootstrap_B"], st["bootstrap_seed"], st["mre"]
    out = OUT / a.tag; out.mkdir(parents=True, exist_ok=False)
    res, desc = [], []
    for c in CORPORA:
        piv, keys = corpus_rows(c, src)
        cl = pd.Series(keys).str.split("|").str[1].to_numpy() if c == "materna" else keys
        W, n_cl = T49.weights(cl, B, seed)
        for m in [FS, *COMPARATORS, src]:
            for f in CLASS + P95:
                x = piv[m][f].to_numpy(float)
                desc.append(dict(corpus=c, method=m, endpoint=f, mean=float(np.mean(x)), median=float(np.median(x))))
        for comp in COMPARATORS:
            for ep in T49.ENDPOINTS:
                new, old = piv[FS][ep].to_numpy(float), piv[comp][ep].to_numpy(float)
                d, pt, bs = T49.effect(new, old, ep, W)
                lo, hi = np.percentile(bs, [2.5, 97.5])
                res.append(dict(corpus=c, comparison=f"{FS} vs {comp}", endpoint=ep, n=len(d), n_clusters=n_cl, point=float(pt),
                                ci_lo=float(lo), ci_hi=float(hi), median_diff=float(np.median(d)), mre=mre[T49.MRE_KEY[ep]],
                                share_better=float(np.mean(d > 0)), share_equal=float(np.mean(d == 0))))
        print(c, "done", flush=True)
    pd.DataFrame(res).to_csv(out / "effects.csv", index=False)
    pd.DataFrame(desc).to_csv(out / "descriptive.csv", index=False)
    (out / "manifest.json").write_text(json.dumps(dict(
        classification="EXPLORATORY_PHASE2_FIELDSPECIFIC", rule_sha256=h, chosen_p95_source=src,
        frozen_design_hash=T47.STATE["hash"], source_commit=T47._git("rev-parse", "HEAD"),
        source_dirty=bool(T47._git("status", "--porcelain", "--untracked-files=no")), B=B, seed=seed,
        outputs={p.name: sha(p) for p in sorted(out.glob("*.csv"))}), indent=1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=("select", "replay"))
    ap.add_argument("--tag", default="main")
    a = ap.parse_args()
    {"select": select, "replay": replay}[a.action](a)


if __name__ == "__main__":
    main()
