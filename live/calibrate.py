"""Calibration and warm-up recordings for the live campaign (LIVE_DESIGN_v2 sections 5-6).

Never runs a measured segment. Steps (each run starts from a fresh namespace reset with every
service pinned to the cloud tier and the shipped Guaranteed requests):
  1. r_max sweep: constant rates in ascending steps, 4 min each (first minute not scored);
     r_max = the largest step whose three scored 1-min windows all meet the SLO; stop at the
     first failing step.
  2. usage recording: the calibration segment's measured window (5 trace-days) at
     rate = r_min + (r_max - r_min) * u / 100, shipped requests, no maintainer.
  3. headroom: for each h in {1.1, 1.2, 1.3, 1.5}, the same segment with the oracle profile
     (true next-24 h p95 from step 2) driving both consumers (sizing + placement);
     h = the smallest value meeting the SLO in >= 95% of 1-min windows. All values are recorded.
  4. warm-ups: each measured segment's 7 warm-up trace-days at the same mapping, shipped
     requests, no maintainer; per-service usage (% of one core, % of 1 GiB) per trace slot is
     saved as the maintainer's warm-up history.
SLO: p95 latency (from the scheduled send time) <= 500 ms per 1-min window; failed requests
count as infinite latency. Guards before every run: mains power, >= 10 GB free disk, nodes Ready,
Prometheus reachable. A guard failure stops the runner (no measured run is ever started).
"""
from __future__ import annotations

import argparse, hashlib, json, math, shutil, subprocess, sys, threading, time
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
from live import loadgen                                              # noqa: E402
from live.maintainer import KUBECTL, prom_range, service_of          # noqa: E402

SLOT = 300 / 288
SERVICES = ["frontend", "currencyservice", "productcatalogservice", "cartservice", "redis-cart",
            "recommendationservice", "adservice", "shippingservice", "checkoutservice", "paymentservice",
            "emailservice"]
RMAX_STEPS = [5, 10, 15, 20, 30, 40, 50, 60, 80]
H_VALUES = [1.1, 1.2, 1.3, 1.5]
R_MIN = 1.0
SLO_S, SLO_FRAC = 0.5, 0.95
PY = sys.executable


class Stop(Exception):
    pass


class Runner:
    def __init__(self, a):
        self.a = a
        self.out = Path(a.out); self.out.mkdir(parents=True, exist_ok=True)
        self.logf = open(self.out / "runner.jsonl", "a")

    def log(self, **kw):
        kw["wall"] = time.time()
        self.logf.write(json.dumps(kw, default=float) + "\n"); self.logf.flush()
        print(json.dumps(kw, default=float)[:300], flush=True)

    def K(self, *args, check=True, input=None):
        r = subprocess.run([KUBECTL, "--context", self.a.context, *args], capture_output=True, text=True, input=input)
        if check and r.returncode:
            raise RuntimeError(f"kubectl {' '.join(args[:4])}: {r.stderr.strip()[:300]}")
        return r.stdout

    # ------------------------------------------------------------ guards
    def guards(self):
        if "AC Power" not in subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True).stdout:
            raise Stop("not on mains power")
        free = shutil.disk_usage(str(Path.home())).free / 1e9
        if free < 10:
            raise Stop(f"free disk {free:.1f} GB < 10 GB")
        nodes = self.K("get", "nodes", "--no-headers")
        if any(l.split()[1] != "Ready" for l in nodes.strip().splitlines()):
            raise Stop("node not Ready")
        try:
            prom_range(self.a.prom, "up", time.time() - 10, time.time(), 5)
        except Exception:
            subprocess.Popen([KUBECTL, "--context", self.a.context, "-n", "monitoring", "port-forward", "svc/prometheus",
                              f"{self.a.prom.rsplit(':', 1)[1]}:9090"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(5)
            prom_range(self.a.prom, "up", time.time() - 10, time.time(), 5)
        self.log(event="guards_ok", free_gb=free)

    # ------------------------------------------------------------ reset
    def reset(self):
        t = time.time()
        self.K("delete", "namespace", "ob", "--wait=true", "--timeout=300s", check=False)
        self.K("create", "namespace", "ob")
        self.K("apply", "-f", str(HERE / "k8s/online-boutique.yaml"))
        prof = "\n---\n".join(json.dumps({"apiVersion": "dynapm.io/v1alpha1", "kind": "ApplicationProfile",
                                          "metadata": {"name": s, "namespace": "ob"}, "spec": {"service": s, "method": "calibration"}})
                              for s in SERVICES)
        self.K("apply", "-f", "-", input=prof)
        patch = json.dumps({"spec": {"template": {"spec": {"nodeSelector": {"dynapm/tier": "cloud"}}}}})
        for s in SERVICES:
            self.K("-n", "ob", "patch", "deployment", s, "--type=merge", "-p", patch)
        self.K("-n", "ob", "wait", "--for=condition=Available", "deployment", "--all", "--timeout=600s")
        for s in SERVICES:
            self.K("-n", "ob", "rollout", "status", f"deployment/{s}", "--timeout=300s")
        time.sleep(20)
        pods = json.loads(self.K("-n", "ob", "get", "pods", "-o", "json"))["items"]
        nodes = {p["metadata"]["name"]: p["spec"].get("nodeName") for p in pods if not p["metadata"].get("deletionTimestamp")}
        self.log(event="reset", s=time.time() - t, pods=nodes)

    # ------------------------------------------------------------ one run
    def run(self, name, rates, maintainer_args=None):
        """Load (and optionally the maintainer) from a shared wall-clock slot 0."""
        self.guards(); self.reset()
        d = self.out / name; d.mkdir(parents=True, exist_ok=False)
        (d / "rates.json").write_text(json.dumps(rates))
        t0 = time.time() + 5.0
        proc = None
        if maintainer_args is not None:
            hist = d / "history_stub.json"
            hist.write_text(json.dumps({"_start": "2026-01-01T00:00:00", **{s: {"cpu": [], "mem": []} for s in SERVICES}}))
            proc = subprocess.Popen([PY, "-u", str(HERE / "maintainer.py"), "--context", self.a.context, "--prom", self.a.prom,
                                     "--history", str(hist), "--t0", f"{t0:.3f}", "--slots", str(len(rates)),
                                     "--log", str(d / "maintainer.jsonl"), *maintainer_args],
                                    stdout=open(d / "maintainer.out", "w"), stderr=subprocess.STDOUT)
        workers = int(min(400, max(96, 6 * max(rates))))
        n = loadgen.run(rates, SLOT, str(d / "requests.csv"), workers=workers, seed=1, t0_wall=t0)
        if proc is not None:
            rc = proc.wait(timeout=600)
            if rc:
                raise Stop(f"maintainer exited {rc} in {name}")
        time.sleep(4)
        usage = self.usage(t0, len(rates))
        (d / "usage.json").write_text(json.dumps(usage))
        cover = {s: {k: float(np.isfinite(np.asarray(v[k], float)).mean()) for k in ("cpu", "mem")} for s, v in usage.items()}
        self.log(event="usage_coverage", name=name, min_cpu=min(c["cpu"] for c in cover.values()),
                 min_mem=min(c["mem"] for c in cover.values()))
        if any(c["cpu"] < 0.9 or c["mem"] < 0.9 for c in cover.values()):
            raise Stop(f"usage coverage below 90% in {name}: {cover}")
        slo = slo_windows(d / "requests.csv")
        meta = dict(name=name, t0=t0, n_slots=len(rates), offered=n, workers=workers, **slo)
        (d / "run.json").write_text(json.dumps(meta, default=float))
        self.log(event="run", **{k: v for k, v in meta.items() if k != "windows"})
        return meta, usage

    def usage(self, t0, n):
        """Per-service CPU (% of one core) and working-set memory (% of 1 GiB) per trace slot."""
        out = {s: {"cpu": [math.nan] * n, "mem": [math.nan] * n} for s in SERVICES}
        for i0 in range(0, n, 5000):
            i1 = min(n, i0 + 5000)
            s0, s1 = t0 + i0 * SLOT, t0 + (i1 - 1) * SLOT
            for key, q, scale in (("cpu", 'sum by (pod)(rate(container_cpu_usage_seconds_total{namespace="ob"}[6s]))', 100.0),
                                  ("mem", 'sum by (pod)(container_memory_working_set_bytes{namespace="ob"})', 100.0 / 2**30)):
                for r in prom_range(self.a.prom, q, s0, s1, SLOT):
                    s = service_of(r["metric"].get("pod", ""))
                    if s not in out:
                        continue
                    for ts, v in r["values"]:
                        i = i0 + int(round((float(ts) - s0) / SLOT))
                        if i0 <= i < i1:
                            cur = out[s][key][i]
                            out[s][key][i] = float(v) * scale + (0.0 if math.isnan(cur) else cur)
        return out


def slo_windows(csv_path):
    r = pd.read_csv(csv_path)
    lat = np.where(r.status.between(200, 399) & r.error.isna(), r.latency_from_schedule_s, np.inf)   # 302 = POST redirect (success)
    w = (r.offset_s // 60).astype(int)
    rows = []
    for k, g in pd.Series(lat).groupby(w.to_numpy()):
        x = g.to_numpy(); p95 = float(np.percentile(np.where(np.isinf(x), 1e9, x), 95))   # failures = infinite latency
        rows.append(dict(window=int(k), n=len(x), failed=int(np.isinf(x).sum()), p95_s=p95, ok=bool(p95 <= SLO_S)))
    ok = [x["ok"] for x in rows]
    return dict(windows=rows, n_windows=len(rows), frac_ok=float(np.mean(ok)) if ok else 0.0,
                failed=int(np.isinf(lat).sum()), n_requests=len(lat))


def rates_from_u(u, r_max):
    return [round(R_MIN + (r_max - R_MIN) * float(x) / 100.0, 4) for x in u]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--context", required=True)
    ap.add_argument("--prom", default="http://localhost:19090")
    ap.add_argument("--segments", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--smoke", action="store_true", help="plumbing test only: 1 rate step, 150-slot runs, h 1.2, one warm-up")
    a = ap.parse_args()
    global RMAX_STEPS, H_VALUES
    if a.smoke:
        RMAX_STEPS, H_VALUES = [5], [1.2]
    R = Runner(a)
    seg = json.loads(Path(a.segments).read_text())["segments"]
    cal = next(s for s in seg if s["role"] == "calibration")
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "--untracked-files=no"],
                                capture_output=True, text=True).stdout.strip())
    R.log(event="start", source_commit=head, source_dirty=dirty,
          segments_sha256=hashlib.sha256(Path(a.segments).read_bytes()).hexdigest(), r_min=R_MIN, rmax_steps=RMAX_STEPS,
          h_values=H_VALUES)
    res = dict(source_commit=head, source_dirty=dirty, r_min=R_MIN, segments=a.segments)
    try:
        # 1. r_max
        R.guards(); R.reset()
        steps, r_max = [], None
        for r in RMAX_STEPS:
            name = f"rmax_{r}"; d = R.out / name; d.mkdir(parents=True, exist_ok=False)
            n_slots = int(round(240 / SLOT))
            loadgen.run([float(r)] * n_slots, SLOT, str(d / "requests.csv"), workers=int(min(400, max(96, 6 * r))), seed=1)
            slo = slo_windows(d / "requests.csv")
            scored = [w for w in slo["windows"] if w["window"] >= 1 and w["n"] > 0][:3]
            ok = len(scored) == 3 and all(w["ok"] for w in scored)
            steps.append(dict(rate=r, scored=scored, ok=ok)); R.log(event="rmax_step", rate=r, ok=ok,
                                                                     p95=[w["p95_s"] for w in scored])
            if not ok:
                break
            r_max = r
        res["rmax_steps"] = steps; res["r_max"] = r_max
        (R.out / "calibration.json").write_text(json.dumps(res, default=float, indent=1))
        if r_max is None:
            raise Stop("no rate step met the SLO")
        # 2. usage recording on the calibration segment
        rates = rates_from_u(cal["measured_u"][:150] if a.smoke else cal["measured_u"], r_max)
        meta, usage = R.run("cal_usage", rates)
        res["usage_run"] = {k: v for k, v in meta.items() if k != "windows"}
        oracle_path = R.out / "cal_usage" / "usage.json"
        # 3. headroom
        hres = []
        for h in H_VALUES:
            meta, _ = R.run(f"cal_h{h}", rates, ["--method", "oracle-calibration", "--oracle", str(oracle_path),
                                                 "--headroom", str(h), "--placement"])
            hres.append(dict(h=h, frac_ok=meta["frac_ok"], n_windows=meta["n_windows"], failed=meta["failed"],
                             n_requests=meta["n_requests"]))
            res["headroom_runs"] = hres
            (R.out / "calibration.json").write_text(json.dumps(res, default=float, indent=1))
        passing = [x["h"] for x in hres if x["frac_ok"] >= SLO_FRAC]
        res["h"] = min(passing) if passing else None
        (R.out / "calibration.json").write_text(json.dumps(res, default=float, indent=1))
        R.log(event="calibration_done", r_max=r_max, h=res["h"])
        # 4. warm-ups (need r_max only)
        for s in seg:
            if s["role"] == "calibration" or (a.smoke and s["role"] != "tier-low"):
                continue
            meta, usage = R.run(f"warmup_{s['role']}", rates_from_u(s["warmup_u"][:150] if a.smoke else s["warmup_u"], r_max))
            hist = {"_start": "2026-01-01T00:00:00", "_segment": s["key"], "_role": s["role"], **usage}
            (R.out / f"history_{s['role']}.json").write_text(json.dumps(hist))
        R.log(event="all_done")
    except Stop as e:
        R.log(event="STOPPED", reason=str(e))
        (R.out / "STOPPED").write_text(str(e))
        sys.exit(2)


if __name__ == "__main__":
    main()
