"""Write and hash the configuration record of the modern-baseline addendum (b43d74ab...).

Everything in it follows from development outputs by the frozen rules: the trained-model configurations
are the top rows of the tuning tables (task54 rank), the Chronos-2 p95 level is chosen on the development
VMs by p95 MAE. Refuses to run unless every grid has all its configurations scored. Confirmatory runs
(task52 --scope confirmatory) require this record and its hash.

  python dynapm/scripts/task56_v2_baselines_config.py            # print the record
  python dynapm/scripts/task56_v2_baselines_config.py --write    # write the record and its .sha256
"""
from __future__ import annotations

import argparse, hashlib, json, sys, time
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from dynapm.scripts import task52_v2_baselines as T52        # noqa: E402
from dynapm.scripts import task54_v2_baselines_tuning as T54  # noqa: E402

MAT = T52.OUT / "materna"


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def record():
    add, _ = T52.verify("dev")
    trained, tuning = {}, {}
    for m in ("dlinear", "itransformer", "patchtst"):
        p = MAT / "tuning" / f"{m}.csv"
        t = pd.read_csv(p)
        if len(t) != len(T54.grid(m)) or (t.n_vms != 18).any():
            raise SystemExit(f"{m}: {len(t)} of {len(T54.grid(m))} configurations scored")
        trained[m] = json.loads(t.config[0])
        top = t[t.mean_rank == t.mean_rank[0]]
        tuning[m] = dict(table=str(p.relative_to(REPO)), table_sha256=sha(p), n_configurations=len(t),
                         chosen_mean_rank=float(t.mean_rank[0]),
                         tie_broken_by_fit_time=[json.loads(c) for c in top.config[1:]])
    fm = pd.read_parquet(MAT / "eval/fm-dev/rows.parquet").groupby("method")[["cpu_p95_mae", "mem_p95_mae"]].mean()
    fm.index = [float(i.split("@")[1]) for i in fm.index]
    rk = fm.rank().mean(1)
    level = float(rk.idxmin())
    if float(fm.mean(1).idxmin()) != level:
        raise SystemExit("p95-level choice depends on how the two p95 MAEs are combined; stop and report")
    return dict(
        title="Configuration record of the modern-baselines addendum (family F3)",
        addendum_hash=T47_hash(), written=time.strftime("%Y-%m-%d %H:%M %Z"),
        trained_models={**trained, "policy": "weekly",
                        "drift_inst": "not run: the development benchmark showed the weekly policy alone needs about a day "
                                      "of compute, so the addendum's 'only if compute fits' condition is not met"},
        tuning=dict(policy="never (one fit per trace and fold at the first training time; the same fits for every "
                           "configuration)", vms="18 development VMs", rule="mean development fidelity rank over the "
                    "four fields, ties broken by lower total fit time", models=tuning,
                    note="one PatchTST configuration (layers 3, lr 3e-4, patch 12, width 64) ran across a 19-minute "
                         "lid-closed sleep (2026-12-01 08:56-09:15) and was paused at the author's request from 10:28 "
                         "to 13:42; its fit time, used only to break ties, is inflated"),
        foundation_model=dict(p95_level=level, choice_rule="p95 MAE on the development VMs; the two resources' p95 "
                              "MAEs combined by mean rank (the mean of the two MAEs gives the same level)",
                              dev_p95_mae={str(k): dict(cpu=round(float(v.cpu_p95_mae), 4), mem=round(float(v.mem_p95_mae), 4))
                                           for k, v in fm.iterrows()},
                              second_model="TiRex not run: no development benchmark of TiRex was made, so the addendum's "
                                           "inclusion condition (< 3 h for all corpora) was not shown"),
        execution=dict(pieces="training per trace/cell and fold, Chronos-2 per chunk of instances, merged with a "
                              "completeness and disjointness check (task52 merge, task55 queue); seeds depend only on "
                              "the fold, so pieces equal a single run (bit-identical in a development check)",
                       offline="HF_HUB_OFFLINE=1; pinned weights from the local cache",
                       timing="pieces whose wall time spans a sleep are flagged in results/v2_baselines/queue/ledger.csv"))


def T47_hash():
    return T52.T47.STATE["addendum_hash"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    r = record()
    print(json.dumps(r, indent=1))
    if a.write:
        if T52.CONF.exists():
            raise SystemExit("configuration record already exists; not overwritten")
        T52.CONF.write_text(json.dumps(r, indent=1) + "\n")
        T52.CONF.with_suffix(".sha256").write_text(T52.canon(r) + "  " + T52.CONF.name + "\n")
        print("hash", T52.canon(r))


if __name__ == "__main__":
    main()
