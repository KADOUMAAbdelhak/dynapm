"""Live campaign orchestrator (LIVE_DESIGN_v2; frozen campaign design configs/dynapm_v2_live_campaign.json).

Verifies, before the campaign and before every run, the campaign design hash, the sha256 of every
live module and input it names (manifests, segments, warm-up histories, calibration), the
DynAPM-v2 frozen design (the maintainer checks it again at start) and a clean source tree.
Then runs the pre-declared schedule (`plan`): repetition-major, segments rotated by repetition,
methods ordered by a 3x3 Latin square on (repetition + segment); within a segment and repetition
all methods get the same request schedule (seed). Each run: guards (mains power, disk, nodes Ready,
Prometheus, netem and kubelet housekeeping on the nodes), namespace reset (Burstable manifests,
all services on the cloud tier), the measured window with the maintainer, per-run manifest with
output hashes. A usage gap (< 90% of slots) on a service without a container restart stops the
campaign (measurement fault); gaps explained by restarts are outcomes.

  python live/campaign.py --plan                       # print the schedule
  python live/campaign.py --out results/live/campaign/main [--resume] [--deadline HH:MM] [--smoke]
"""
from __future__ import annotations

import argparse, hashlib, json, subprocess, sys, time
from pathlib import Path
from types import SimpleNamespace

import numpy as np

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
from live import calibrate as C                                       # noqa: E402

DESIGN = REPO / "configs/dynapm_v2_live_campaign.json"
FROZEN = REPO / "configs/dynapm_v2_live_campaign.json.sha256"   # canonical hash, committed at the freeze


def sha(p) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def canonical_hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def plan(design) -> list:
    """The run schedule: list of dicts (index, rep, segment, method, seed)."""
    segs = [s["role"] for s in design["segments"]["measured"]]
    methods = design["methods"]["order_base"]
    out = []
    for rep in range(1, design["replication"]["repetitions"] + 1):
        k = (rep - 1) % len(segs)
        for j, seg in enumerate(segs[k:] + segs[:k]):
            row = (rep - 1 + segs.index(seg)) % len(methods)
            for m in methods[row:] + methods[:row]:
                out.append(dict(index=len(out), rep=rep, segment=seg, method=m,
                                seed=100 * rep + segs.index(seg) + 1))
    return out


def verify_campaign(require_clean=True, require_frozen=True):
    design = json.loads(DESIGN.read_text())
    h = canonical_hash(design)
    if not FROZEN.exists():
        if require_frozen:
            raise SystemExit("campaign design is not frozen (no .sha256)")
    elif h != FROZEN.read_text().split()[0]:
        raise SystemExit(f"campaign design hash mismatch: {h}")
    for rel, digest in design["hashes"].items():
        if sha(REPO / rel) != digest:
            raise SystemExit(f"hash mismatch: {rel}")
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "--untracked-files=no"],
                                capture_output=True, text=True).stdout.strip())
    if require_clean and dirty:
        raise SystemExit("source tree is dirty")
    return design, h, head, dirty


def node_checks(R, design):
    """netem on edge<->cloud and 1 s cAdvisor housekeeping on every worker (lost on a Docker restart)."""
    nodes = json.loads(R.K("get", "nodes", "-o", "json"))["items"]
    for n in nodes:
        name, tier = n["metadata"]["name"], n["metadata"]["labels"].get("dynapm/tier")
        if tier in ("edge", "cloud"):
            q = subprocess.run(["docker", "exec", name, "tc", "qdisc", "show", "dev", "eth0"], capture_output=True, text=True).stdout
            if "netem" not in q or f"delay {design['testbed']['wan']['delay_ms']}ms" not in q:
                raise C.Stop(f"netem missing on {name} (run live/netem.sh)")
            f = subprocess.run(["docker", "exec", name, "cat", "/var/lib/kubelet/kubeadm-flags.env"], capture_output=True, text=True).stdout
            if "--housekeeping-interval=1s" not in f:
                raise C.Stop(f"kubelet housekeeping flag missing on {name}")


def edge_bytes(design):
    node = design["testbed"]["edge_node"]
    v = {}
    for k in ("rx_bytes", "tx_bytes"):
        r = subprocess.run(["docker", "exec", node, "cat", f"/sys/class/net/eth0/statistics/{k}"], capture_output=True, text=True)
        v[k] = int(r.stdout.strip()) if r.returncode == 0 else None
    return v


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--out")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--deadline", help="HH:MM (today, or tomorrow if past): start no run that cannot finish by then")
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
    ra = SimpleNamespace(context=tb["kube_context"], prom=tb["prometheus_url"], out=str(out), manifest=design["application"]["manifest"],
                         resume=False, deadline=deadline)
    R = C.Runner(ra)
    segs = {s["role"]: s for s in json.loads((REPO / design["segments"]["file"]).read_text())["segments"]}
    hist = {s["role"]: REPO / s["warmup_history"] for s in design["segments"]["measured"]}
    R.log(event="campaign_start", design_hash=dh, source_commit=head, source_dirty=dirty, n_runs=len(sched), smoke=a.smoke)
    sz = design["sizing"]; pl = design["placement"]; mt = design["maintainer"]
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
            u = segs[r["segment"]]["measured_u"][:150] if a.smoke else segs[r["segment"]]["measured_u"]
            rates = C.rates_from_u(u, ld["r_max"])
            margs = ["--method", r["method"], "--sizing", sz["mode"], "--headroom", str(sz["headroom_h"]),
                     "--cpu-min", str(sz["cpu_min_m"]), "--cpu-max", str(sz["cpu_max_m"]),
                     "--mem-min-mi", str(sz["mem_min_mi"]), "--mem-max-mi", str(sz["mem_max_mi"]),
                     "--placement", "--edge-cpu", str(pl["edge_cpu"]), "--edge-fill", str(pl["edge_fill"]),
                     "--edge-priority", ",".join(pl["priority"]), "--lag-seconds", str(mt["lag_seconds"]),
                     "--cpu-scale", str(mt["cpu_scale"]), "--mem-scale", repr(mt["mem_scale"])]
            b0, t_start = edge_bytes(design), time.time()
            meta, usage = R.run(name, rates, margs, history=hist[r["segment"]], seed=r["seed"])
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
