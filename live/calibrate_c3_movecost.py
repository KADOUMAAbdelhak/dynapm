"""Drained move-cost calibration for campaign 3 (DESIGN_v2_campaign3 section 3b.7; protocol fixed in 8389221).

Three runs on the calibration segment (load seeds 1-3) with the campaign-3 manifest, the calibration-only oracle
profile (option A sizing, h 1.1) and the move probe of live/maintainer3.py (one drained move every 90 s from slot 144,
priority order without redis-cart, each to the other tier). Edge node unconstrained (1.5 CPU). Then:
  python live/move_cost_calibration.py --runs results/live/campaign3/movecost --pattern "probe_s*" --out ...

  python live/calibrate_c3_movecost.py --out results/live/campaign3/movecost [--resume] [--deadline HH:MM] [--smoke]
"""
from __future__ import annotations

import argparse, json, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
from live import calibrate as C                                     # noqa: E402
from live.calibrate2 import Runner2                                 # noqa: E402
from live.campaign import sha                                       # noqa: E402

DESIGN2 = REPO / "configs/dynapm_v2_live_campaign2.json"
SEGMENTS = REPO / "results/live/segments/v2-campaign2/segments.json"
ORACLE = REPO / "results/live/calibration/v1/cal_usage/usage.json"
K_C2 = REPO / "results/live/campaign2/analysis/v1-move-cost/K_by_service.csv"
SEEDS = (1, 2, 3)


class Runner3(Runner2):
    maintainer_py = HERE / "maintainer3.py"


def args_for(design):
    sz, pl, mt = design["sizing"], design["placement"], design["maintainer"]
    return ["--method", "oracle-calibration", "--oracle", str(ORACLE), "--sizing", sz["mode"], "--headroom", str(sz["headroom_h"]),
            "--cpu-min", str(sz["cpu_min_m"]), "--cpu-max", str(sz["cpu_max_m"]),
            "--mem-min-mi", str(sz["mem_min_mi"]), "--mem-max-mi", str(sz["mem_max_mi"]),
            "--placement-need", pl["need"], "--move-template-resources",
            "--edge-cpu", "1.5", "--edge-fill", str(pl["edge_fill"]), "--edge-priority", ",".join(pl["priority"]),
            "--lag-seconds", str(mt["lag_seconds"]), "--cpu-scale", str(mt["cpu_scale"]), "--mem-scale", repr(mt["mem_scale"]),
            "--move-cost", str(K_C2), "--cross-rtt-s", "0.045", "--probe-interval-s", "90", "--probe-start-slot", "144"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--deadline")
    ap.add_argument("--smoke", action="store_true", help="plumbing: one 400-slot run, scratch output")
    a = ap.parse_args()
    design = json.loads(DESIGN2.read_text())
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "--untracked-files=no"],
                                capture_output=True, text=True).stdout.strip())
    if dirty and not a.smoke:
        raise SystemExit("source tree is dirty")
    deadline = None
    if a.deadline:
        hh, mm = map(int, a.deadline.split(":")); lt = time.localtime()
        deadline = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
        deadline += 86400 if deadline <= time.time() else 0
    out = Path(a.out); out.mkdir(parents=True, exist_ok=a.resume)
    tb, ld = design["testbed"], design["load"]
    R = Runner3(argparse.Namespace(context=tb["kube_context"], prom=tb["prometheus_url"], out=str(out),
                                   manifest="online-boutique-c3.yaml", resume=False, deadline=deadline))
    seg = next(s for s in json.loads(SEGMENTS.read_text())["segments"] if s["role"] == "calibration")
    u = seg["measured_u"][:400] if a.smoke else seg["measured_u"]
    rates = C.rates_from_u(u, ld["r_max"])
    R.log(event="movecost_start", source_commit=head, source_dirty=dirty, smoke=a.smoke)
    try:
        for seed in (SEEDS[:1] if a.smoke else SEEDS):
            name = f"probe_s{seed}"
            d = out / name
            if a.resume and (d / "manifest.json").exists():
                R.log(event="reuse", name=name); continue
            if d.exists():
                d.rename(out / f"{name}.incomplete-{time.strftime('%Y%m%dT%H%M%S')}")
            t = time.time()
            meta, _ = R.run(name, rates, args_for(design), history=None, seed=seed)
            man = dict(name=name, seed=seed, source_commit=head, smoke=a.smoke, wall_start=t, wall_end=time.time(),
                       manifest_file="live/k8s/online-boutique-c3.yaml", manifest_sha256=sha(HERE / "k8s/online-boutique-c3.yaml"),
                       outputs={f.name: sha(f) for f in sorted(d.iterdir()) if f.is_file()},
                       summary={k: meta.get(k) for k in ("offered", "n_requests", "failed", "frac_ok", "container_restarts")})
            (d / "manifest.json").write_text(json.dumps(man, indent=1, default=float))
            R.log(event="movecost_run", name=name, **man["summary"])
        R.log(event="movecost_done")
    except C.Pause as e:
        R.log(event="PAUSED", reason=str(e)); (out / "PAUSED").write_text(str(e)); sys.exit(3)
    except C.Stop as e:
        R.log(event="STOPPED", reason=str(e)); (out / "STOPPED").write_text(str(e)); sys.exit(2)


if __name__ == "__main__":
    main()
