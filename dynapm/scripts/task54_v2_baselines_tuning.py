"""Development tuning of the modern baselines (addendum b43d74ab..., section 'trained_models.grid').

Development VMs only (task52 --scope dev). Tuning policy: 'never' (one fit per trace and fold at the first
training time), so every configuration is compared on the same fits; the confirmatory policy is weekly.
Selection rule (frozen): mean development fidelity rank over the four fields, ranks of the development-VM
means (class correctness: higher is better; p95 MAE: lower is better); ties broken by lower fit time.

  python dynapm/scripts/task54_v2_baselines_tuning.py run --model patchtst --device mps
  python dynapm/scripts/task54_v2_baselines_tuning.py rank --model patchtst
"""
from __future__ import annotations

import argparse, itertools, json, subprocess, sys
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[2]
PY = str(REPO / ".venv/bin/python")
T52 = str(REPO / "dynapm/scripts/task52_v2_baselines.py")
OUT = REPO / "results/v2_baselines/materna"
FIELDS = [("cpu_class_accuracy", False), ("memory_class_accuracy", False), ("cpu_p95_mae", True), ("mem_p95_mae", True)]


def grid(model):
    add = json.loads((REPO / "configs/dynapm_v2_addendum_baselines.json").read_text())["trained_models"]["grid"]
    if model == "dlinear":
        return [dict(lr=lr) for lr in add["lr"]]
    if model == "itransformer":
        return [dict(lr=lr, width=w, layers=l) for lr, w, l in itertools.product(add["lr"], add["width_patchtst_itransformer"], add["layers"])]
    if model == "patchtst":
        return [dict(lr=lr, width=w, layers=l, patch_len_h=p) for lr, w, l, p in
                itertools.product(add["lr"], add["width_patchtst_itransformer"], add["layers"], add["patch_len_h"])]
    raise ValueError(model)


def cid(model, cfg):
    return model + "-" + "-".join(f"{k}{v}" for k, v in sorted(cfg.items()))


def run(args):
    for cfg in grid(args.model):
        tag = "tune-" + cid(args.model, cfg)
        if (OUT / "eval" / tag / "manifest.json").exists():
            print("skip", tag, flush=True); continue
        for stale in (OUT / "train" / tag, OUT / "eval" / tag):
            if stale.exists():
                stale.rename(stale.with_name(stale.name + ".incomplete"))
        subprocess.run([PY, T52, "train", "--corpus", "materna", "--scope", "dev", "--model", args.model, "--policy", "never",
                        "--cfg", json.dumps(cfg), "--tag", tag, "--device", args.device], check=True)
        subprocess.run([PY, T52, "eval", "--corpus", "materna", "--scope", "dev", "--tag", tag, "--workers", "3",
                        "--preds", f"{args.model}={OUT / 'train' / tag / 'predictions.pkl'}"], check=True)
        print("done", tag, flush=True)


def rank(args):
    rows = []
    for cfg in grid(args.model):
        tag = "tune-" + cid(args.model, cfg)
        p = OUT / "eval" / tag / "rows.parquet"
        if not p.exists():
            continue
        df = pd.read_parquet(p)
        logs = json.loads((OUT / "train" / tag / "logs.json").read_text())
        fit_s = sum(f["fit_wall_s"] for l in logs for f in l["fits"])
        rows.append(dict(config=json.dumps(cfg, sort_keys=True), n_vms=len(df), fit_wall_s=fit_s,
                         **{f: float(df[f].mean()) for f, _ in FIELDS}))
    t = pd.DataFrame(rows)
    for f, lower in FIELDS:
        t[f"rank_{f}"] = t[f].rank(ascending=lower, method="average")
    t["mean_rank"] = t[[f"rank_{f}" for f, _ in FIELDS]].mean(1)
    t = t.sort_values(["mean_rank", "fit_wall_s"]).reset_index(drop=True)
    out = OUT / "tuning" / f"{args.model}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    t.to_csv(out, index=False)
    print(t.to_string())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=("run", "rank"))
    ap.add_argument("--model", required=True, choices=("dlinear", "itransformer", "patchtst"))
    ap.add_argument("--device", default="mps")
    a = ap.parse_args()
    {"run": run, "rank": rank}[a.action](a)


if __name__ == "__main__":
    main()
