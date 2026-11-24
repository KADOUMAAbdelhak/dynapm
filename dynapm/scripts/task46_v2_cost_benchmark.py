"""DynAPM v2 maintenance-cost benchmark (DEVELOPMENT ONLY; run on an otherwise idle machine).

Measures, for one snapshot and fold of the cross-fitted global model, the cost of each
retraining policy (training, retraining, inference, drift detector, model size, peak
memory) and, for the development VMs, the cost of the fixed candidates and the skill gate.
Each global policy runs in its own process so that peak memory is per policy.
Costs are reported per instance-day served. Output: results/v2_dev/cost/<tag>/.
"""
from __future__ import annotations

import argparse, json, multiprocessing as mp, os, pickle, resource, sys, time, warnings
from pathlib import Path

warnings.filterwarnings("ignore")
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from dynapm.scripts.task45_v2_development import OUT, _manifest, _dev_keys, _prepared  # noqa: E402


def _global_job(args):
    policy, kw, compact, group, fold, threads = args
    warnings.filterwarnings("ignore")
    from dynapm.v2.global_model import run_fold, DAY_MIN
    with open(OUT / "compact" / compact / "compact.pkl", "rb") as f:
        items = [c for c in pickle.load(f) if c.group == group]
    start = min(int(c.t.min()) for c in items); end = max(int(c.t.max()) for c in items)
    tau0 = (start + 7 * DAY_MIN) // 60 * 60
    rss0 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    w0, c0 = time.perf_counter(), time.process_time()
    _, log = run_fold(items, fold, policy, tau0=tau0, end=end, params={"objective": "regression_l1"},
                      threads=threads, scale=True, **kw)
    wall, cpu = time.perf_counter() - w0, time.process_time() - c0
    served = [c for c in items if c.fold == fold]
    inst_days = sum(max(0, (min(int(c.t.max()), end) - max(int(c.t.min()), tau0))) / DAY_MIN for c in served)
    return dict(policy=policy, kw=kw, group=group, fold=fold, fits=len(log["retrain_times"]),
                retrain_times=log["retrain_times"], train_rows=log["train_rows"],
                fit_wall_s=sum(log["fit_wall_s"]), fit_cpu_s=sum(log["fit_cpu_s"]),
                fit_wall_each=log["fit_wall_s"], predict_cpu_s=log["predict_cpu_s"],
                detector_cpu_s=log["detector_cpu_s"], model_bytes=log["model_bytes"],
                run_wall_s=wall, run_cpu_s=cpu, peak_rss_mb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20,
                rss_before_mb=rss0 / 2**20, n_served=len(served), n_pool=log["n_pool"], instance_days=inst_days)


def _local_job(args):
    key, hl, gate = args
    warnings.filterwarnings("ignore")
    from dynapm.v2 import policy as P
    w0 = time.perf_counter(); pr = _prepared(key, hl); prep = time.perf_counter() - w0
    w0 = time.perf_counter(); rep, sel = P.gated_replay(pr, {n: pr.fixed[n] for n in gate["cands"]}, P.GateConfig(**gate["cfg"]))
    g = time.perf_counter() - w0
    days = (int(pr.arr.grid.size) - int(pr.arr.stream_first)) / 288
    return dict(trace=key[0], vm_id=key[1], prepare_wall_s=prep, gate_wall_s=g, stream_days=days)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--compact", default="materna-v2-scaled")
    ap.add_argument("--group", default="Materna-Trace-2")
    ap.add_argument("--fold", type=int, default=1)
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--ewma-half-life", type=float, default=1.0)
    ap.add_argument("--gate", default='{"cands":["persist","weekly","blend","ewma"],"cfg":{"K":168,"margin":0.0,"n_min":72,"rule":"dominance"}}')
    args = ap.parse_args()
    out = OUT / "cost" / args.tag; out.mkdir(parents=True, exist_ok=False)
    ctx = mp.get_context("spawn")
    base = (args.compact, args.group, args.fold, args.threads)
    rows = []
    for policy, kw in [("never", {}), ("weekly", {}), ("drift_inst", dict(inst_frac=0.05, adwin_delta=0.05, min_gap_h=24)),
                       ("daily", {}), ("incremental", {})]:
        with ctx.Pool(1) as p:                        # one fresh process per policy: clean peak memory
            r = p.map(_global_job, [(policy, kw) + base])[0]
        rows.append(r); print(policy, r["fits"], round(r["fit_wall_s"], 1), "s", flush=True)
        if policy == "drift_inst":
            with ctx.Pool(1) as p:
                b = p.map(_global_job, [("budget", dict(budget=max(0, r["fits"] - 1))) + base])[0]
            rows.append(b); print("budget", b["fits"], round(b["fit_wall_s"], 1), "s", flush=True)
    (out / "global_costs.json").write_text(json.dumps(rows, indent=1))
    gate = json.loads(args.gate)
    with ctx.Pool(1) as p:                            # sequential, single process: per-VM wall times
        loc = p.map(_local_job, [(k, args.ewma_half_life, gate) for k in _dev_keys()])
    (out / "local_costs.json").write_text(json.dumps(loc, indent=1))
    _manifest(out, args, dict(load_avg_at_end=os.getloadavg(), cpu_count=os.cpu_count()))


if __name__ == "__main__":
    main()
