"""Campaign 2 orchestrator (LIVE_DESIGN_v2 section 12; frozen design configs/dynapm_v2_live_campaign2.json).

As live/campaign.py (campaign 1, unchanged), with: the campaign 2 design and its frozen hash; the campaign 2
maintainer (live/maintainer2.py, via calibrate2.Runner2) with option A sizing, placement need = request and
template resources on moves; the edge node's allocatable CPU and Docker CPU limit checked against the design's
edge_node_cpus (edge_cpu + system pods' requests) before every run. The schedule is campaign 1's `plan` applied to the 12 segments and 2 repetitions.

  python live/campaign2.py --plan
  python live/campaign2.py --out results/live/campaign2/main [--resume] [--deadline HH:MM] [--smoke]
"""
from __future__ import annotations

import argparse, json, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
from live import calibrate as C                                           # noqa: E402
from live.calibrate2 import Runner2                                       # noqa: E402
from live.campaign import canonical_hash, edge_bytes, node_checks, plan, sha   # noqa: E402

DESIGN = REPO / "configs/dynapm_v2_live_campaign2.json"
FROZEN = REPO / "configs/dynapm_v2_live_campaign2.json.sha256"


def verify_campaign(require_clean=True, require_frozen=True):
    design = json.loads(DESIGN.read_text())
    h = canonical_hash(design)
    if not FROZEN.exists():
        if require_frozen:
            raise SystemExit("campaign 2 design is not frozen (no .sha256)")
    elif h != FROZEN.read_text().split()[0]:
        raise SystemExit(f"campaign 2 design hash mismatch: {h}")
    for rel, digest in design["hashes"].items():
        if sha(REPO / rel) != digest:
            raise SystemExit(f"hash mismatch: {rel}")
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "--untracked-files=no"],
                                capture_output=True, text=True).stdout.strip())
    if require_clean and dirty:
        raise SystemExit("source tree is dirty")
    return design, h, head, dirty


def edge_check(R, design):
    node = design["testbed"]["edge_node"]; want = design["placement"]["edge_node_cpus"]   # edge_cpu + system pods
    alloc = R.K("get", "node", node, "-o", "jsonpath={.status.allocatable.cpu}").strip()
    a_m = float(alloc[:-1]) if alloc.endswith("m") else float(alloc) * 1000
    nano = int(subprocess.run(["docker", "inspect", "-f", "{{.HostConfig.NanoCpus}}", node], capture_output=True, text=True).stdout.strip())
    if abs(a_m - want * 1000) > 0.5 or abs(nano / 1e9 - want) > 1e-6:
        raise C.Stop(f"edge capacity {alloc} / docker {nano / 1e9} differs from design {want} (run live/edge_capacity.sh)")


def maintainer_args(design, method):
    sz, pl, mt = design["sizing"], design["placement"], design["maintainer"]
    return ["--method", method, "--sizing", sz["mode"], "--headroom", str(sz["headroom_h"]),
            "--cpu-min", str(sz["cpu_min_m"]), "--cpu-max", str(sz["cpu_max_m"]),
            "--mem-min-mi", str(sz["mem_min_mi"]), "--mem-max-mi", str(sz["mem_max_mi"]),
            "--placement", "--placement-need", pl["need"], "--move-template-resources",
            "--edge-cpu", str(pl["edge_cpu"]), "--edge-fill", str(pl["edge_fill"]),
            "--edge-priority", ",".join(pl["priority"]), "--lag-seconds", str(mt["lag_seconds"]),
            "--cpu-scale", str(mt["cpu_scale"]), "--mem-scale", repr(mt["mem_scale"])]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--out")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--deadline")
    ap.add_argument("--smoke", action="store_true", help="plumbing test: first segment, 3 methods, 150 slots, scratch output")
    a = ap.parse_args()
    design, dh, head, dirty = verify_campaign(require_clean=not a.plan, require_frozen=not (a.plan or a.smoke))
    sched = plan(design)
    if a.plan:
        for r in sched:
            print(r)
        print(len(sched), "runs; design", dh)
        return
    if a.smoke:
        sched = [r for r in sched if r["rep"] == 1][:3]
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=a.resume)
    deadline = None
    if a.deadline:
        hh, mm = map(int, a.deadline.split(":")); lt = time.localtime()
        deadline = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
        deadline += 86400 if deadline <= time.time() else 0
    tb, ld = design["testbed"], design["load"]
    ra = argparse.Namespace(context=tb["kube_context"], prom=tb["prometheus_url"], out=str(out),
                            manifest=design["application"]["manifest"], resume=False, deadline=deadline)
    R = Runner2(ra)
    segs = {s["role"]: s for s in json.loads((REPO / design["segments"]["file"]).read_text())["segments"]}
    hist = {s["role"]: REPO / s["warmup_history"] for s in design["segments"]["measured"]}
    R.log(event="campaign_start", design_hash=dh, source_commit=head, source_dirty=dirty, n_runs=len(sched), smoke=a.smoke)
    try:
        for r in sched:
            name = f"r{r['index']:02d}_rep{r['rep']}_{r['segment']}_{r['method']}"
            d = out / name
            if a.resume and (d / "manifest.json").exists():
                R.log(event="reuse", name=name); continue
            if d.exists():
                d.rename(out / f"{name}.incomplete-{time.strftime('%Y%m%dT%H%M%S')}")
            verify_campaign(require_clean=True, require_frozen=not a.smoke)
            node_checks(R, design)
            edge_check(R, design)
            u = segs[r["segment"]]["measured_u"][:150] if a.smoke else segs[r["segment"]]["measured_u"]
            rates = C.rates_from_u(u, ld["r_max"])
            b0, t_start = edge_bytes(design), time.time()
            meta, usage = R.run(name, rates, maintainer_args(design, r["method"]), history=hist[r["segment"]], seed=r["seed"])
            b1 = edge_bytes(design)
            gaps = [s for s, c in meta["usage_coverage"].items() if min(c.values()) < 0.9 and s not in meta["container_restarts"]]
            man = dict(run=r, name=name, campaign_design_hash=dh, source_commit=head, smoke=a.smoke,
                       wall_start=t_start, wall_end=time.time(), edge_eth0_before=b0, edge_eth0_after=b1,
                       outputs={f.name: sha(f) for f in sorted(d.iterdir()) if f.is_file()},
                       summary={k: meta[k] for k in ("offered", "n_requests", "failed", "frac_ok", "n_windows", "container_restarts")})
            (d / "manifest.json").write_text(json.dumps(man, indent=1, default=float))
            R.log(event="campaign_run", name=name, **man["summary"])
            if gaps:
                raise C.Stop(f"usage gap without restart in {name}: {gaps}")
        R.log(event="campaign_done")
    except C.Pause as e:
        R.log(event="PAUSED", reason=str(e)); (out / "PAUSED").write_text(str(e)); sys.exit(3)
    except C.Stop as e:
        R.log(event="STOPPED", reason=str(e)); (out / "STOPPED").write_text(str(e)); sys.exit(2)


if __name__ == "__main__":
    main()
