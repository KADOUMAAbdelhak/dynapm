"""Train the global LightGBM used live in campaign 3 (DESIGN_v2_campaign3 sections 3b.4, 3b.5 decision 1).

One fit, before the campaign, on trace data disjoint from every live-segment source (segments come from the Materna
development VMs and Google cell e): the Materna confirmatory VMs + Google cell g, from the frozen compacts. Frozen
hyperparameters of the main design (global_model_rq2: LightGBM residual on persistence, per-instance bootstrap
standardisation, objective regression_l1); every origin whose 24-h truth is complete. No retraining during runs.
This departs from replay (cross-fitted, drift_inst retraining) and is stated as such.

  python live/train_live_global.py --out results/live/campaign3/global_model
"""
from __future__ import annotations

import argparse, hashlib, json, pickle, sys, time
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
COMPACTS = {"materna": REPO / "results/v2_confirmatory/materna/compact/frozen/compact.pkl",
            "google-g": REPO / "results/v2_confirmatory/google-g/compact/frozen/compact.pkl"}


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--threads", type=int, default=8)
    a = ap.parse_args()
    from dynapm.scripts.task47_v2_confirmatory import verify_freeze
    from dynapm.v2.global_model import scaled, _stack
    from dynapm.v2.candidates import Learner
    from dynapm.v2.arrays import RESOURCES
    st = verify_freeze()
    design = st["design"]; g = design["global_model_rq2"]
    dev = {(d["trace"], str(d["vm_id"])) for d in design["data"]["development"]["instances"]}
    items = []
    for c, p in COMPACTS.items():
        with open(p, "rb") as f:
            its = pickle.load(f)
        if c == "materna":
            its = [x for x in its if tuple(x.key) not in dev]
        items += [scaled(x) for x in its]
        print(c, len(its), "instances", flush=True)
    if any(tuple(x.key) in dev for x in items) or any(str(x.key[0]).startswith("google-e") for x in items):
        raise SystemExit("a segment-source instance is in the training pool")
    X, Y, B, t = _stack(items, lambda c: c.is_origin)
    out = Path(a.out); out.mkdir(parents=True, exist_ok=False)
    w0, c0 = time.perf_counter(), time.process_time()
    learner = Learner("lgbm", True, dict(g["params"], objective="regression_l1"), a.threads).fit(
        X, {r: Y[r] for r in RESOURCES}, {r: B[r] for r in RESOURCES})
    fit = dict(wall_s=time.perf_counter() - w0, cpu_s=time.process_time() - c0, rows=int(len(X)),
               size_bytes=learner.size_bytes())
    with open(out / "learner.pkl", "wb") as f:
        pickle.dump(learner, f, protocol=5)
    (out / "manifest.json").write_text(json.dumps(dict(
        purpose="campaign-3 live global model (trained once; no retraining during runs)",
        frozen_design_hash=st["hash"], source_commit=st["head"], source_dirty=st["dirty"],
        training_pool={c: str(p.relative_to(REPO)) for c, p in COMPACTS.items()}, compact_sha256={c: sha(p) for c, p in COMPACTS.items()},
        excluded="Materna development VMs (segment source); Google cell e (segment source)",
        n_instances=len(items), params=dict(g["params"], objective="regression_l1"), residual=True, scaled=True,
        fit=fit, learner_sha256=sha(out / "learner.pkl")), indent=1))
    print(json.dumps(fit))


if __name__ == "__main__":
    main()
