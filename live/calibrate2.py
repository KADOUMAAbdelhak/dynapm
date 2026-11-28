"""Campaign 2 calibration (LIVE_DESIGN_v2 section 12). Never runs a measured segment.

Kept from campaign 1: r_max = 40 req/s (calibration v1), the calibration segment and its usage recording
(oracle; seeded from v1), the SLO and the >= 95% window rule, the warm-ups of campaign 1's four segments.
Steps (each run: guards, fresh namespace, every service on the cloud tier):
  1. headroom under option A sizing (burstable-fixed limits, CPU floor 10 m, placement need = request,
     template resources on moves), edge unconstrained (1.5 CPU): h in {1.1, 1.2, 1.3, 1.5}, all recorded;
     h = the smallest value with >= 95% of windows meeting the SLO. None passing: stop.
  2. floor check on the chosen h run: share of reserved CPU core-hours at the 10 m floor <= 30%; else stop.
  3. edge budget: edge_cpu x edge_fill = 0.5 x the median over refreshes of the total placement demand
     (sum of all services' applied CPU requests) in the chosen h run; edge_cpu rounded up to 0.01 CPU and
     applied with live/edge_capacity.sh as edge_cpu + the CPU requests of the system pods already on the edge
     node (kindnet, 100 m), so the application pods get edge_cpu both as allocatable and as Docker CPU.
  4. edge check run (oracle, chosen h, edge_cpu): at least 3 services on the cloud tier at the end, at least
     one move after the second refresh (slot >= 144), no failed move, >= 95% windows meeting the SLO; else stop.
  5. warm-ups of the new segments (shipped Guaranteed manifest, cloud tier, no maintainer), as in campaign 1.
The edge stays at edge_cpu afterwards (campaign 2 runs with it).

  python live/calibrate2.py --out results/live/calibration/v3-campaign2 [--resume] [--deadline HH:MM] [--smoke]
"""
from __future__ import annotations

import argparse, hashlib, json, math, shutil, subprocess, sys, time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
from live import calibrate as C, loadgen                                      # noqa: E402
from live.analyze_campaign import integrate, shipped_requests                 # noqa: E402

CONTEXT, CLUSTER, PROM = "kind-dynapm-live-it", "dynapm-live-it", "http://localhost:19090"
SEGMENTS = "results/live/segments/v2-campaign2/segments.json"
V1 = "results/live/calibration/v1"
H_VALUES = [1.1, 1.2, 1.3, 1.5]
CPU_MIN, EDGE_FILL, EDGE_FRACTION, FLOOR_MAX = 10, 0.9, 0.5, 0.30
MANIFEST_SIZED, MANIFEST_WARMUP = "online-boutique-burstable.yaml", "online-boutique.yaml"
SECOND_REFRESH_DONE = 144


def option_a_args(h, edge_cpu, oracle):
    return ["--method", "oracle-calibration", "--oracle", str(oracle), "--headroom", str(h), "--placement",
            "--sizing", "burstable-fixed", "--cpu-min", str(CPU_MIN), "--placement-need", "request",
            "--move-template-resources", "--edge-cpu", f"{edge_cpu}", "--edge-fill", str(EDGE_FILL)]


def request_steps2(events, shipped, t0):
    """Campaign 2 request timeline: shipped values at t0; a resize sets the request; a move with template
    resources starts the new pod at the template values it patched (shipped values otherwise)."""
    steps = {s: [(t0, c, m)] for s, (c, m) in shipped.items()}
    for e in events:
        if e["event"] == "resize" and e.get("ok"):
            steps[e["service"]].append((e["wall"], float(e["cpu_m"]), float(e["mem_mi"])))
        elif e["event"] == "move":
            if e.get("template_resources"):
                c, m = float(e["template_cpu_m"]), float(e["template_mem_mi"])
            else:
                c, m = shipped[e["service"]]
            steps[e["service"]].append((e["wall"] - e["ready_s"], c, m))
    for s in steps:
        steps[s].sort(key=lambda x: x[0])
    return steps


def floor_share(run_dir: Path, cpu_min=CPU_MIN) -> float:
    run = json.loads((run_dir / "run.json").read_text())
    ev = [json.loads(l) for l in (run_dir / "maintainer.jsonl").read_text().splitlines() if l.strip()]
    shipped = shipped_requests((HERE / "k8s" / MANIFEST_SIZED).read_text())
    t0 = run["t0"]; t1 = t0 + run["n_slots"] * C.SLOT
    steps = request_steps2(ev, shipped, t0)
    tot = sum(integrate(st, t0, t1, 1) for st in steps.values())
    fl = sum(integrate([(t, c if c == cpu_min else 0.0, m) for t, c, m in st], t0, t1, 1) for st in steps.values())
    return fl / tot


def edge_budget(run_dir: Path) -> dict:
    ev = [json.loads(l) for l in (run_dir / "maintainer.jsonl").read_text().splitlines() if l.strip()]
    demand = [e["demand_total"] for e in ev if e["event"] == "placement"]
    med = float(np.median(demand))
    budget = EDGE_FRACTION * med
    return dict(demand_median=med, demand=demand, budget=budget, edge_cpu=math.ceil(budget / EDGE_FILL * 100 - 1e-9) / 100)


def edge_checks(run_dir: Path) -> dict:
    ev = [json.loads(l) for l in (run_dir / "maintainer.jsonl").read_text().splitlines() if l.strip()]
    tier = {}
    for e in ev:
        if e["event"] == "move" and e.get("ok"):
            tier[e["service"]] = e["to"]
    services = shipped_requests((HERE / "k8s" / MANIFEST_SIZED).read_text())
    on_cloud = [s for s in services if tier.get(s, "cloud") == "cloud"]
    late = [e for e in ev if e["event"] == "move" and e["slot"] >= SECOND_REFRESH_DONE]
    failed = [e for e in ev if e["event"] == "move" and not e.get("ok")]
    return dict(on_cloud_at_end=on_cloud, n_on_cloud=len(on_cloud), late_moves=len(late), failed_moves=len(failed))


class Runner2(C.Runner):
    """campaign 1 Runner with the campaign 2 maintainer (live/maintainer2.py); run() is the campaign 1 run()
    with only the maintainer script changed."""
    maintainer_py = HERE / "maintainer2.py"

    def run(self, name, rates, maintainer_args=None, history=None, seed=1):
        if self.a.resume:
            done = self.load_done(name)
            if done is not None:
                return done
        need = 120.0 + len(rates) * C.SLOT + 20.0
        if self.a.deadline and time.time() + need > self.a.deadline:
            raise C.Pause(f"{name} needs ~{need / 60:.0f} min; deadline {time.strftime('%H:%M', time.localtime(self.a.deadline))}")
        self.guards(); self.reset()
        d = self.out / name
        if d.exists():
            d.rename(self.out / f"{name}.incomplete-{time.strftime('%Y%m%dT%H%M%S')}")
        d.mkdir(parents=True, exist_ok=False)
        (d / "rates.json").write_text(json.dumps(rates))
        t0 = time.time() + 5.0
        proc = None
        if maintainer_args is not None:
            if history is None:
                hist = d / "history_stub.json"
                hist.write_text(json.dumps({"_start": "2026-01-01T00:00:00", **{s: {"cpu": [], "mem": []} for s in C.SERVICES}}))
            else:
                hist = Path(history)
            proc = subprocess.Popen([C.PY, "-u", str(self.maintainer_py), "--context", self.a.context, "--prom", self.a.prom,
                                     "--history", str(hist), "--t0", f"{t0:.3f}", "--slots", str(len(rates)),
                                     "--log", str(d / "maintainer.jsonl"), *maintainer_args],
                                    stdout=open(d / "maintainer.out", "w"), stderr=subprocess.STDOUT)
        workers = int(min(400, max(96, 6 * max(rates))))
        n = loadgen.run(rates, C.SLOT, str(d / "requests.csv"), workers=workers, seed=seed, t0_wall=t0)
        if proc is not None:
            rc = proc.wait(timeout=600)
            if rc:
                raise C.Stop(f"maintainer exited {rc} in {name}")
        time.sleep(max(0.0, t0 + len(rates) * C.SLOT + 10.0 - time.time()))
        usage = self.usage(t0, len(rates))
        (d / "usage.json").write_text(json.dumps(usage))
        cover = {s: {k: float(np.isfinite(np.asarray(v[k], float)).mean()) for k in ("cpu", "mem")} for s, v in usage.items()}
        self.log(event="usage_coverage", name=name, min_cpu=min(c["cpu"] for c in cover.values()),
                 min_mem=min(c["mem"] for c in cover.values()))
        restarts = self.restarts() if maintainer_args is not None else {}
        if maintainer_args is None and any(c["cpu"] < 0.9 or c["mem"] < 0.9 for c in cover.values()):
            raise C.Stop(f"usage coverage below 90% in {name}: {cover}")
        slo = C.slo_windows(d / "requests.csv")
        meta = dict(name=name, t0=t0, n_slots=len(rates), offered=n, workers=workers, seed=seed, usage_coverage=cover,
                    container_restarts=restarts, **slo)
        (d / "run.json").write_text(json.dumps(meta, default=float))
        self.log(event="run", **{k: v for k, v in meta.items() if k != "windows"})
        return meta, usage

    def system_cpu_m(self, node="dynapm-live-it-worker3") -> float:
        """Summed CPU requests of the non-application pods scheduled on the edge node (DaemonSets)."""
        pods = json.loads(self.K("get", "pods", "-A", "--field-selector", f"spec.nodeName={node}", "-o", "json"))["items"]
        tot = 0.0
        for p in pods:
            if p["metadata"]["namespace"] == "ob":
                continue
            for c in p["spec"]["containers"]:
                q = c.get("resources", {}).get("requests", {}).get("cpu")
                if q:
                    tot += float(q[:-1]) if q.endswith("m") else float(q) * 1000
        return tot

    def set_edge(self, cpus):
        r = subprocess.run([str(HERE / "edge_capacity.sh"), CLUSTER, f"{cpus}"], capture_output=True, text=True)
        self.log(event="edge_capacity", cpus=cpus, ok=r.returncode == 0, out=r.stdout.strip()[-200:], err=r.stderr.strip()[-200:])
        if r.returncode:
            raise C.Stop(f"edge_capacity.sh {cpus} failed")


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--deadline")
    ap.add_argument("--smoke", action="store_true", help="plumbing: 150-slot runs, h 1.2, edge step, one warm-up")
    ap.add_argument("--allow-dirty", action="store_true", help="smoke only")
    ap.add_argument("--accept-edge-deviation", metavar="AUTHOR_DECISION",
                    help="author decision to continue past a failed edge check; recorded as a deviation in calibration.json")
    a = ap.parse_args()
    deadline = None
    if a.deadline:
        hh, mm = map(int, a.deadline.split(":")); lt = time.localtime()
        deadline = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
        deadline += 86400 if deadline <= time.time() else 0
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "--untracked-files=no"],
                                capture_output=True, text=True).stdout.strip())
    if dirty and not (a.smoke and a.allow_dirty):
        raise SystemExit("source tree is dirty")
    out = Path(a.out)
    if out.exists() and not a.resume:
        raise SystemExit(f"{out} exists (use --resume)")
    ra = argparse.Namespace(context=CONTEXT, prom=PROM, out=str(out), manifest=MANIFEST_SIZED, resume=a.resume, deadline=deadline)
    R = Runner2(ra)
    seg = json.loads((REPO / SEGMENTS).read_text())["segments"]
    cal = next(s for s in seg if s["role"] == "calibration")
    v1 = json.loads((REPO / V1 / "calibration.json").read_text())
    r_max = v1["r_max"]
    oracle = REPO / V1 / "cal_usage" / "usage.json"
    hv = [1.2] if a.smoke else H_VALUES
    n = 150 if a.smoke else None
    rates = C.rates_from_u(cal["measured_u"][:n] if n else cal["measured_u"], r_max)
    res_path = out / "calibration.json"
    res = json.loads(res_path.read_text()) if (a.resume and res_path.exists()) else {}
    res.update(source_commit=head, source_dirty=dirty, smoke=a.smoke, r_max=r_max, r_max_from=V1,
               oracle=str(oracle.relative_to(REPO)), oracle_sha256=sha(oracle), segments=SEGMENTS,
               segments_sha256=sha(REPO / SEGMENTS), cpu_min_m=CPU_MIN, edge_fill=EDGE_FILL, edge_fraction=EDGE_FRACTION,
               floor_max=FLOOR_MAX, h_values=hv)
    R.log(event="start", **{k: v for k, v in res.items() if k in ("source_commit", "source_dirty", "smoke", "r_max")})

    def save():
        res_path.write_text(json.dumps(res, indent=1, default=float))
    try:
        # 1. headroom, edge unconstrained
        R.set_edge(1.5)
        R.a.manifest = MANIFEST_SIZED
        hres = []
        for h in hv:
            meta, _ = R.run(f"cal_h{h}", rates, option_a_args(h, 1.5, oracle))
            hres.append(dict(h=h, frac_ok=meta["frac_ok"], n_windows=meta["n_windows"], failed=meta["failed"],
                             n_requests=meta["n_requests"], container_restarts=meta.get("container_restarts"),
                             floor_share_cpu=floor_share(out / f"cal_h{h}")))
            res["headroom_runs"] = hres; save()
        passing = [x["h"] for x in hres if x["frac_ok"] >= C.SLO_FRAC]
        res["h"] = h = (min(passing) if passing else (hv[0] if a.smoke else None)); save()
        if h is None:
            raise C.Stop("no h meets the SLO under option A sizing")
        # 2. floor check
        fs = next(x["floor_share_cpu"] for x in hres if x["h"] == h)
        res["floor_check"] = dict(floor_share_cpu=fs, max=FLOOR_MAX, ok=fs <= FLOOR_MAX); save()
        if fs > FLOOR_MAX and not a.smoke:
            raise C.Stop(f"floor-bound share {fs:.3f} > {FLOOR_MAX}")
        # 3. edge budget
        eb = edge_budget(out / f"cal_h{h}")
        eb["system_cpu_m"] = R.system_cpu_m()
        eb["edge_node_cpus"] = round(eb["edge_cpu"] + eb["system_cpu_m"] / 1000, 3)
        res["edge_budget"] = eb; save()
        R.set_edge(eb["edge_node_cpus"])
        # 4. edge check
        meta, _ = R.run("cal_edge", rates, option_a_args(h, eb["edge_cpu"], oracle))
        ec = edge_checks(out / "cal_edge")
        ec.update(frac_ok=meta["frac_ok"], container_restarts=meta.get("container_restarts"),
                  ok=ec["n_on_cloud"] >= 3 and ec["late_moves"] >= 1 and ec["failed_moves"] == 0 and meta["frac_ok"] >= C.SLO_FRAC)
        res["edge_check"] = ec; save()
        R.log(event="edge_check", **ec)
        if not ec["ok"] and not a.smoke:
            if not a.accept_edge_deviation:
                raise C.Stop(f"edge check failed: {ec}")
            res["edge_check_deviation"] = dict(author_decision=a.accept_edge_deviation, recorded=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                                               failed_criteria=[k for k, bad in (("n_on_cloud", ec["n_on_cloud"] < 3),
                                                                                 ("late_moves", ec["late_moves"] < 1),
                                                                                 ("failed_moves", ec["failed_moves"] != 0),
                                                                                 ("frac_ok", meta["frac_ok"] < C.SLO_FRAC)) if bad])
            save(); R.log(event="edge_check_deviation", **res["edge_check_deviation"])
        # 5. warm-ups
        R.a.manifest = MANIFEST_WARMUP
        hist = {}
        for s in seg:
            if s["role"] == "calibration":
                continue
            if s.get("campaign1_role"):
                src = REPO / V1 / f"history_{s['campaign1_role']}.json"
                hist[s["role"]] = dict(path=str(src.relative_to(REPO)), sha256=sha(src), reused_from_campaign1=True)
                continue
            if a.smoke and len([x for x in hist.values() if not x.get("reused_from_campaign1")]) >= 1:
                continue
            p = out / f"history_{s['role']}.json"
            if not (a.resume and p.exists()):
                meta, usage = R.run(f"warmup_{s['role']}", C.rates_from_u(s["warmup_u"][:n] if n else s["warmup_u"], r_max))
                p.write_text(json.dumps({"_start": "2026-01-01T00:00:00", "_segment": s["key"], "_role": s["role"], **usage}))
            hist[s["role"]] = dict(path=str(p.relative_to(REPO)) if p.is_absolute() else str(p), sha256=sha(p), reused_from_campaign1=False)
            res["histories"] = hist; save()
        res["histories"] = hist; save()
        R.log(event="all_done", h=h, edge_cpu=eb["edge_cpu"], edge_node_cpus=eb["edge_node_cpus"])
    except C.Pause as e:
        save(); R.log(event="PAUSED", reason=str(e)); (out / "PAUSED").write_text(str(e)); sys.exit(3)
    except C.Stop as e:
        save(); R.log(event="STOPPED", reason=str(e)); (out / "STOPPED").write_text(str(e)); sys.exit(2)


if __name__ == "__main__":
    main()
