"""Live profile maintainer and LCM consumers for the emulated cloud-edge testbed.

Runs as a management-plane process (outside the cluster's capacity; its own CPU and
memory are measured). Every compressed refresh tick it:
  1. reads per-pod CPU (cores) and memory working set (bytes) from Prometheus at
     trace-slot resolution, for the slots elapsed since the previous tick;
  2. appends them to the service's history (warm-up history + live slots);
  3. computes the method's profile content with the validated replay code
     (`dynapm.v2`), using only slots up to now;
  4. writes the ApplicationProfile status (dynamic fields + provenance);
  5. calls the consumers: sizing (in-place resize) and placement (edge or cloud).
All actions and their latencies are logged as JSON lines.
"""
from __future__ import annotations

import argparse, json, math, os, resource, subprocess, sys, threading, time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dynapm.v2.arrays import arrays_from_series, DAY            # noqa: E402
from dynapm.v2 import simulate as S, policy as P, candidates as C  # noqa: E402

KUBECTL = str(Path.home() / "dynapm/.local-tools/system-v1/bin/kubectl")
CONTAINER = {"redis-cart": "redis"}            # all other Online Boutique containers are named "server"
REFRESH_SLOTS = 72                             # 6 trace-hours


def kubectl(ctx, *args, input=None, check=True):
    r = subprocess.run([KUBECTL, "--context", ctx, *args], input=input, capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(r.stderr.strip()[:400])
    return r.stdout


def prom_range(url, query, start, end, step):
    q = urlencode(dict(query=query, start=f"{start:.3f}", end=f"{end:.3f}", step=f"{step:.4f}"))
    with urlopen(f"{url}/api/v1/query_range?{q}", timeout=30) as r:
        data = json.load(r)["data"]["result"]
    return data


def cpu_m(q: str) -> float:
    return float(q[:-1]) if q.endswith("m") else float(q) * 1000


def mem_mi(q: str) -> float:
    units = {"Ki": 1 / 1024, "Mi": 1, "Gi": 1024}
    for u, f in units.items():
        if q.endswith(u):
            return float(q[:-2]) * f
    return float(q) / 2**20


def shipped_ratios(deployments: dict) -> dict:
    """{service: {"cpu": limit/request, "mem": limit/request}} from the Deployment templates (the
    shipped descriptor; in-place resizes change pods, never the template)."""
    out = {}
    for d in deployments["items"]:
        name = d["metadata"]["name"]
        c = next(x for x in d["spec"]["template"]["spec"]["containers"] if x["name"] == CONTAINER.get(name, "server"))
        r, l = c["resources"]["requests"], c["resources"]["limits"]
        out[name] = {"cpu": cpu_m(l["cpu"]) / cpu_m(r["cpu"]), "mem": mem_mi(l["memory"]) / mem_mi(r["memory"])}
    return out


def burstable_limits(cpu_req_m: int, mem_req_mi: int, ratio: dict) -> tuple:
    """Limit = request x shipped limit/request ratio (VPA default), rounded up to 10 m / 4 Mi."""
    return (int(math.ceil(cpu_req_m * ratio["cpu"] / 10 - 1e-9) * 10),
            int(math.ceil(mem_req_mi * ratio["mem"] / 4 - 1e-9) * 4))


def service_of(pod: str) -> str:
    return pod.rsplit("-", 2)[0]


@dataclass
class ServiceState:
    name: str
    cpu: list
    mem: list
    boot_slots: int
    profile: dict | None = None
    applied: tuple | None = None                  # (cpu_m, mem_mi) last applied by the sizing consumer
    tier: str = "cloud"
    pending_tier: list = field(default_factory=list)
    last_move_slot: int = -10**9


class Maintainer:
    def __init__(self, a):
        self.a = a
        hist = json.loads(Path(a.history).read_text())         # {service: {"cpu": [...], "mem": [...]}}
        self.start_label = hist.get("_start", "2026-01-01T00:00:00")
        self.svc = {s: ServiceState(s, list(v["cpu"]), list(v["mem"]), len(v["cpu"]))
                    for s, v in hist.items() if not s.startswith("_")}
        self.log = open(a.log, "a")
        self.t0 = None
        self.slot = 0
        self.edge_capacity = a.edge_cpu * a.edge_fill
        from dynapm.scripts.task47_v2_confirmatory import verify_freeze
        st = verify_freeze(require_clean=not a.allow_dirty)
        self.design = st["design"]
        self.oracle_series = json.loads(Path(a.oracle).read_text()) if a.method == "oracle-calibration" else None
        self.ratios = shipped_ratios(json.loads(kubectl(a.context, "-n", "ob", "get", "deployments", "-o", "json"))) \
            if a.sizing == "burstable" else None
        self.emit(event="start", method=a.method, frozen_design_hash=st["hash"], source_commit=st["head"],
                  source_dirty=st["dirty"], cpu_scale=a.cpu_scale, mem_scale=a.mem_scale, args=vars(a))

    _lock = threading.Lock()

    def emit(self, **kw):
        kw["wall"] = time.time()
        with self._lock:
            self.log.write(json.dumps(kw, default=float) + "\n"); self.log.flush()

    # ---------------------------------------------------------------- telemetry
    def pull(self, from_slot, to_slot):
        """App-container usage per trace slot (live/telemetry.py), appended to each service's history."""
        from live.telemetry import slot_usage
        u = slot_usage(self.a.prom, self.t0, self.a.slot_seconds, from_slot, to_slot, list(self.svc),
                       self.a.cpu_scale, self.a.mem_scale)
        for s, st in self.svc.items():
            st.cpu.extend(u[s]["cpu"]); st.mem.extend(u[s]["mem"])

    # ---------------------------------------------------------------- content
    def content(self, st: ServiceState):
        if self.a.method == "oracle-calibration":
            return self.oracle(st, self.slot)
        a = arrays_from_series(("live", st.name), self.start_label, st.cpu, st.mem, st.boot_slots)
        now = len(st.cpu) - 1
        m = self.a.method
        if m == "static-appd":
            return S.to_fields(a, S.window_profile(a, a.boot_last, a.boot_last + 1)), {"source": "warm-up"}
        if m == "pw-6h":
            return S.to_fields(a, S.window_profile(a, now, DAY)), {"source": "persist"}
        if m == "dynapm-v2":
            return self.dynapm_v2(a, now)
        raise ValueError(m)

    def oracle(self, st, tick):
        """Calibration only (LIVE_DESIGN section 6): true p95 over the next 24 trace-hours, (tick, tick+288],
        from a usage recording of the same calibration segment. Never used in a measured run."""
        o = self.oracle_series[st.name]
        out = {}
        for r, key in (("cpu", "cpu_p95"), ("mem", "mem_p95")):
            x = np.asarray(o[r][tick + 1:tick + 1 + DAY], float)
            x = x[np.isfinite(x)]
            if x.size < 12:                                   # end of the recording: last available hour
                x = np.asarray(o[r], float); x = x[np.isfinite(x)][-12:]
            out[key] = float(np.percentile(x, 95))
        return dict(cpu_class="n/a", memory_class="n/a", **out), {"source": "oracle-calibration"}

    def dynapm_v2(self, a, now):
        """Frozen DynAPM-v2 content method (frozen design JSON) on history up to `now`.

        The gate is stateful, so it is replayed over every commit up to `now` in order; the
        array holds no slot after `now`, so only matured forecasts can enter the skill."""
        c = self.design["content_method_dynapm_v2"]; gc = c["gate"]
        pr = P.prepare(a, ewma_half_life_days=c["ewma_half_life_days"])
        fc = {n: pr.fixed[n] for n in c["candidates"]}
        g = P.GateConfig(K=gc["K_matured_forecasts"], margin=gc["margin"], n_min=gc["n_min"], rule=gc["rule"],
                         per_field=c["per_field"], w_class=gc["w_class"], eps_class=gc["eps_class"], eps_mae=gc["eps_mae"])
        content, sel = P.gate(pr, fc, g)
        commits = [c for c, _ in pr.commits if c <= now]
        if not commits:
            return S.to_fields(a, S.window_profile(a, a.boot_last, DAY)), {"source": "init"}
        last = commits[-1]
        out = None
        for c in commits:                                      # replay the selector up to now
            out = content(c)
        chosen = [x for x in sel["chosen"] if x[0] == last]
        return S.to_fields(a, out), {"source": "gated", "chosen": chosen}

    # ---------------------------------------------------------------- consumers
    def write_profile(self, st, fields, prov):
        body = {"status": {"dynamic": {"cpu_class": fields["cpu_class"], "memory_class": fields["memory_class"],
                                       "cpu_p95": f"{fields['cpu_p95'] / self.a.cpu_scale:.6f}",
                "memory_p95": f"{fields['mem_p95'] / self.a.mem_scale:.0f}"},
                           "provenance": {"method": self.a.method, **prov}, "refreshed_at": f"{self.slot}"}}
        kubectl(self.a.context, "-n", "ob", "patch", "applicationprofile", st.name, "--subresource=status",
                "--type=merge", "-p", json.dumps(body))

    def size(self, st, fields, force=False):
        cores = fields["cpu_p95"] / self.a.cpu_scale; mem_bytes = fields["mem_p95"] / self.a.mem_scale
        cpu = min(self.a.cpu_max, max(self.a.cpu_min, math.ceil(self.a.headroom * cores * 1000 / 10) * 10))
        mem_mi = min(self.a.mem_max_mi, max(self.a.mem_min_mi, math.ceil(self.a.headroom * mem_bytes / 2**20 / 4) * 4))
        if (cpu, mem_mi) == st.applied and not force:
            return                                                 # no change, no actuation (churn)
        st.applied = (cpu, mem_mi)
        lcpu, lmem = burstable_limits(cpu, mem_mi, self.ratios[st.name]) if self.ratios else (cpu, mem_mi)
        pods = [p for p in json.loads(kubectl(self.a.context, "-n", "ob", "get", "pods", "-l", f"app={st.name}", "-o", "json"))["items"]
                if not p["metadata"].get("deletionTimestamp")]          # terminating pods are not resized
        for pod in pods:
            res = {"requests": {"cpu": f"{cpu}m", "memory": f"{mem_mi}Mi"}, "limits": {"cpu": f"{lcpu}m", "memory": f"{lmem}Mi"}}
            patch = {"spec": {"containers": [{"name": CONTAINER.get(st.name, "server"), "resources": res}]}}
            t = time.time()
            r = subprocess.run([KUBECTL, "--context", self.a.context, "-n", "ob", "patch", "pod", pod["metadata"]["name"],
                                "--subresource", "resize", "--type", "strategic", "-p", json.dumps(patch)],
                               capture_output=True, text=True)
            self.emit(event="resize", service=st.name, pod=pod["metadata"]["name"], cpu_m=cpu, mem_mi=mem_mi,
                      cpu_limit_m=lcpu, mem_limit_mi=lmem,
                      ok=r.returncode == 0, err=r.stderr.strip()[:200], api_s=time.time() - t, slot=self.slot)

    def place(self):
        """Greedy edge placement by fixed priority while forecast CPU fits; hysteresis + dwell."""
        order = self.a.edge_priority.split(",")
        used, want = 0.0, {}
        for s in order:
            st = self.svc.get(s)
            if st is None or st.profile is None:
                continue
            need = self.a.headroom * st.profile["cpu_p95"] / self.a.cpu_scale
            if used + need <= self.edge_capacity:
                want[s] = "edge"; used += need
            else:
                want[s] = "cloud"
        movers = []
        for s, st in self.svc.items():
            target = want.get(s, "cloud")
            st.pending_tier = (st.pending_tier + [target])[-2:]
            stable = len(st.pending_tier) == 2 and len(set(st.pending_tier)) == 1
            dwell_ok = self.slot - st.last_move_slot >= 2 * REFRESH_SLOTS
            if target != st.tier and stable and dwell_ok:
                movers.append((st, target))
        threads = [threading.Thread(target=self.move, args=m) for m in movers]   # moves run concurrently
        for th in threads:
            th.start()
        for th in threads:
            th.join()

    def move(self, st, tier):
        aff = {"spec": {"template": {"spec": {"nodeSelector": {"dynapm/tier": tier}}}}}
        t = time.time()
        kubectl(self.a.context, "-n", "ob", "patch", "deployment", st.name, "--type=merge", "-p", json.dumps(aff))
        r = subprocess.run([KUBECTL, "--context", self.a.context, "-n", "ob", "rollout", "status", f"deployment/{st.name}",
                            "--timeout=120s"], capture_output=True, text=True)
        self.emit(event="move", service=st.name, frm=st.tier, to=tier, ok=r.returncode == 0,
                  ready_s=time.time() - t, slot=self.slot)
        st.tier, st.last_move_slot = tier, self.slot
        if st.profile is not None:
            self.size(st, st.profile, force=True)              # a new pod starts from the template; re-apply

    # ---------------------------------------------------------------- main loop
    def run(self):
        self.t0 = self.a.t0
        ru0 = resource.getrusage(resource.RUSAGE_SELF)
        n_slots = self.a.slots
        tick, pulled = 0, 0
        while tick < n_slots:
            # tick T commits at slot T, after slot T has completed: data through slot T inclusive
            due = self.t0 + (tick + 1) * self.a.slot_seconds + self.a.lag_seconds
            delay = due - time.time()
            if delay > 0:
                time.sleep(delay)
            self.pull(pulled, tick + 1); pulled = tick + 1
            self.slot = tick
            c0, w0 = time.process_time(), time.time()
            for st in self.svc.values():
                fields, prov = self.content(st)
                st.profile = fields
                self.write_profile(st, fields, prov)
                self.size(st, fields)
            if self.a.placement:
                self.place()
            self.emit(event="refresh", slot=tick, cpu_s=time.process_time() - c0, wall_s=time.time() - w0)
            tick += REFRESH_SLOTS
        ru = resource.getrusage(resource.RUSAGE_SELF)
        self.emit(event="end", user_s=ru.ru_utime - ru0.ru_utime, sys_s=ru.ru_stime - ru0.ru_stime,
                  maxrss_bytes=ru.ru_maxrss)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--context", required=True)
    ap.add_argument("--prom", required=True)
    ap.add_argument("--history", required=True)
    ap.add_argument("--method", choices=("static-appd", "pw-6h", "dynapm-v2", "oracle-calibration"), required=True)
    ap.add_argument("--cpu-scale", type=float, default=100.0,
                    help="series unit per core (default: percent of one core); pending author decision")
    ap.add_argument("--mem-scale", type=float, default=100.0 / 2**30,
                    help="series unit per byte (default: percent of 1 GiB); pending author decision")
    ap.add_argument("--allow-dirty", action="store_true", help="integration tests only")
    ap.add_argument("--t0", type=float, required=True, help="wall time of live slot 0 (load generator t0)")
    ap.add_argument("--slots", type=int, required=True)
    ap.add_argument("--slot-seconds", type=float, default=300 / 288)
    ap.add_argument("--lag-seconds", type=float, default=8.0, help="wait for a cAdvisor sample after the last slot (idle containers: up to ~7.5 s)")
    ap.add_argument("--headroom", type=float, default=1.2)
    ap.add_argument("--cpu-min", type=int, default=50); ap.add_argument("--cpu-max", type=int, default=2000)
    ap.add_argument("--mem-min-mi", type=int, default=32); ap.add_argument("--mem-max-mi", type=int, default=1024)
    ap.add_argument("--placement", action="store_true")
    ap.add_argument("--sizing", choices=("guaranteed", "burstable"), default="guaranteed",
                    help="limits = requests, or limits keep the shipped limit/request ratio (VPA default)")
    ap.add_argument("--edge-cpu", type=float, default=1.5)
    ap.add_argument("--edge-fill", type=float, default=0.9)
    ap.add_argument("--edge-priority", default="frontend,currencyservice,productcatalogservice,cartservice,redis-cart,"
                    "recommendationservice,adservice,shippingservice,checkoutservice,paymentservice,emailservice")
    ap.add_argument("--oracle", help="calibration only: usage recording {service: {cpu, mem}} in live units")
    ap.add_argument("--log", required=True)
    Maintainer(ap.parse_args()).run()


if __name__ == "__main__":
    main()
