"""Campaign 2 maintainer (LIVE_DESIGN_v2 section 12): the campaign 1 maintainer (live/maintainer.py, unchanged)
with three pre-declared changes, each behind its own option:

  --sizing burstable-fixed     limit = max(shipped limit, ceil(request x shipped limit/request ratio)), per
                               container and resource, rounded up to 10 m / 4 Mi: requests follow the profile
                               (floor set by --cpu-min), limits never drop below the shipped values (option A).
  --placement-need request     the placement rule adds up each service's applied CPU request (what the
                               scheduler checks against the edge node's allocatable CPU) instead of
                               h x profile p95; with a tight edge this keeps pods schedulable.
  --move-template-resources    a move patches the Deployment template's resources to the applied
                               requests/limits as well as its nodeSelector, so the new pod starts at the sized
                               values (a shipped-size pod may not fit a tight edge).
Every placement decision is logged ("placement" event: per-service need, total demand, budget, choice).
"""
from __future__ import annotations

import argparse, json, math, subprocess, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live.maintainer import (CONTAINER, KUBECTL, REFRESH_SLOTS, Maintainer, burstable_limits, cpu_m,  # noqa: E402
                             kubectl, mem_mi, shipped_ratios)


def shipped_limits(deployments: dict) -> dict:
    """{service: (cpu_limit_m, mem_limit_mi)} of the app container in the Deployment templates."""
    out = {}
    for d in deployments["items"]:
        name = d["metadata"]["name"]
        c = next(x for x in d["spec"]["template"]["spec"]["containers"] if x["name"] == CONTAINER.get(name, "server"))
        lim = c["resources"]["limits"]
        out[name] = (cpu_m(lim["cpu"]), mem_mi(lim["memory"]))
    return out


def fixed_limits(cpu_req_m: int, mem_req_mi: int, ratio: dict, shipped: tuple) -> tuple:
    """Option A: never below the shipped limit; scaled with the request (shipped ratio) above it."""
    lc, lm = burstable_limits(cpu_req_m, mem_req_mi, ratio)
    return (int(max(lc, math.ceil(shipped[0] / 10 - 1e-9) * 10)), int(max(lm, math.ceil(shipped[1] / 4 - 1e-9) * 4)))


def sized(a, fields) -> tuple:
    """(cpu_m, mem_mi) requests from the profile, exactly as the campaign 1 sizing consumer."""
    cores = fields["cpu_p95"] / a.cpu_scale; mem_bytes = fields["mem_p95"] / a.mem_scale
    cpu = min(a.cpu_max, max(a.cpu_min, math.ceil(a.headroom * cores * 1000 / 10) * 10))
    mem = min(a.mem_max_mi, max(a.mem_min_mi, math.ceil(a.headroom * mem_bytes / 2**20 / 4) * 4))
    return cpu, mem


class Maintainer2(Maintainer):
    def __init__(self, a):
        super().__init__(a)
        self.lims = None
        if a.sizing == "burstable-fixed":
            deps = json.loads(kubectl(a.context, "-n", "ob", "get", "deployments", "-o", "json"))
            self.ratios, self.lims = shipped_ratios(deps), shipped_limits(deps)
        self.applied_limits = {}

    def limits_for(self, s, cpu, mem):
        if self.lims is not None:
            return fixed_limits(cpu, mem, self.ratios[s], self.lims[s])
        return burstable_limits(cpu, mem, self.ratios[s]) if self.ratios else (cpu, mem)

    def size(self, st, fields, force=False):
        cpu, mem = sized(self.a, fields)
        if (cpu, mem) == st.applied and not force:
            return
        st.applied = (cpu, mem)
        lcpu, lmem = self.limits_for(st.name, cpu, mem)
        self.applied_limits[st.name] = (lcpu, lmem)
        pods = [p for p in json.loads(kubectl(self.a.context, "-n", "ob", "get", "pods", "-l", f"app={st.name}", "-o", "json"))["items"]
                if not p["metadata"].get("deletionTimestamp")]
        for pod in pods:
            res = {"requests": {"cpu": f"{cpu}m", "memory": f"{mem}Mi"}, "limits": {"cpu": f"{lcpu}m", "memory": f"{lmem}Mi"}}
            patch = {"spec": {"containers": [{"name": CONTAINER.get(st.name, "server"), "resources": res}]}}
            t = time.time()
            r = subprocess.run([KUBECTL, "--context", self.a.context, "-n", "ob", "patch", "pod", pod["metadata"]["name"],
                                "--subresource", "resize", "--type", "strategic", "-p", json.dumps(patch)],
                               capture_output=True, text=True)
            self.emit(event="resize", service=st.name, pod=pod["metadata"]["name"], cpu_m=cpu, mem_mi=mem,
                      cpu_limit_m=lcpu, mem_limit_mi=lmem,
                      ok=r.returncode == 0, err=r.stderr.strip()[:200], api_s=time.time() - t, slot=self.slot)

    def need(self, st) -> float:
        if self.a.placement_need == "request":
            return st.applied[0] / 1000.0
        return self.a.headroom * st.profile["cpu_p95"] / self.a.cpu_scale

    def place(self):
        order = self.a.edge_priority.split(",")
        used, want, needs = 0.0, {}, {}
        for s in order:
            st = self.svc.get(s)
            if st is None or st.profile is None:
                continue
            needs[s] = self.need(st)
            if used + needs[s] <= self.edge_capacity:
                want[s] = "edge"; used += needs[s]
            else:
                want[s] = "cloud"
        self.emit(event="placement", slot=self.slot, need=needs, demand_total=sum(needs.values()), budget=self.edge_capacity,
                  edge_need_used=used, want=want, mode=self.a.placement_need)
        movers = []
        for s, st in self.svc.items():
            target = want.get(s, "cloud")
            st.pending_tier = (st.pending_tier + [target])[-2:]
            stable = len(st.pending_tier) == 2 and len(set(st.pending_tier)) == 1
            dwell_ok = self.slot - st.last_move_slot >= 2 * REFRESH_SLOTS
            if target != st.tier and stable and dwell_ok:
                movers.append((st, target))
        threads = [threading.Thread(target=self.move, args=m) for m in movers]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

    def move_patch(self, st, tier) -> tuple:
        """(patch type, patch) for the Deployment."""
        spec = {"nodeSelector": {"dynapm/tier": tier}}
        if self.a.move_template_resources and st.applied is not None:
            cpu, mem = st.applied; lcpu, lmem = self.applied_limits.get(st.name, self.limits_for(st.name, cpu, mem))
            spec["containers"] = [{"name": CONTAINER.get(st.name, "server"), "resources": {
                "requests": {"cpu": f"{cpu}m", "memory": f"{mem}Mi"}, "limits": {"cpu": f"{lcpu}m", "memory": f"{lmem}Mi"}}}]
            return "strategic", {"spec": {"template": {"spec": spec}}}
        return "merge", {"spec": {"template": {"spec": spec}}}

    def move(self, st, tier):
        kind, patch = self.move_patch(st, tier)
        t = time.time()
        kubectl(self.a.context, "-n", "ob", "patch", "deployment", st.name, f"--type={kind}", "-p", json.dumps(patch))
        r = subprocess.run([KUBECTL, "--context", self.a.context, "-n", "ob", "rollout", "status", f"deployment/{st.name}",
                            "--timeout=120s"], capture_output=True, text=True)
        self.emit(event="move", service=st.name, frm=st.tier, to=tier, ok=r.returncode == 0,
                  ready_s=time.time() - t, slot=self.slot, template_resources=kind == "strategic",
                  template_cpu_m=st.applied[0] if kind == "strategic" else None,
                  template_mem_mi=st.applied[1] if kind == "strategic" else None,
                  err=r.stderr.strip()[:200])
        if r.returncode != 0:
            # the new pod never became Ready (e.g. unschedulable): put the Deployment back on its tier, so the
            # old pod keeps serving and no pod is left Pending; the service stays where it was (dwell applies)
            kind_b, back = self.move_patch(st, st.tier)
            tb = time.time()
            kubectl(self.a.context, "-n", "ob", "patch", "deployment", st.name, f"--type={kind_b}", "-p", json.dumps(back))
            rb = subprocess.run([KUBECTL, "--context", self.a.context, "-n", "ob", "rollout", "status", f"deployment/{st.name}",
                                 "--timeout=120s"], capture_output=True, text=True)
            self.emit(event="move_revert", service=st.name, tier=st.tier, ok=rb.returncode == 0, ready_s=time.time() - tb,
                      slot=self.slot, err=rb.stderr.strip()[:200])
            st.last_move_slot = self.slot
            return
        st.tier, st.last_move_slot = tier, self.slot
        if st.profile is not None:
            self.size(st, st.profile, force=True)


def parser():
    ap = argparse.ArgumentParser()
    ap.add_argument("--context", required=True)
    ap.add_argument("--prom", required=True)
    ap.add_argument("--history", required=True)
    ap.add_argument("--method", choices=("static-appd", "pw-6h", "dynapm-v2", "oracle-calibration"), required=True)
    ap.add_argument("--cpu-scale", type=float, default=100.0)
    ap.add_argument("--mem-scale", type=float, default=100.0 / 2**30)
    ap.add_argument("--allow-dirty", action="store_true", help="integration tests only")
    ap.add_argument("--t0", type=float, required=True)
    ap.add_argument("--slots", type=int, required=True)
    ap.add_argument("--slot-seconds", type=float, default=300 / 288)
    ap.add_argument("--lag-seconds", type=float, default=8.0)
    ap.add_argument("--headroom", type=float, default=1.2)
    ap.add_argument("--cpu-min", type=int, default=50); ap.add_argument("--cpu-max", type=int, default=2000)
    ap.add_argument("--mem-min-mi", type=int, default=32); ap.add_argument("--mem-max-mi", type=int, default=1024)
    ap.add_argument("--placement", action="store_true")
    ap.add_argument("--sizing", choices=("guaranteed", "burstable", "burstable-fixed"), default="guaranteed")
    ap.add_argument("--placement-need", choices=("p95", "request"), default="p95")
    ap.add_argument("--move-template-resources", action="store_true")
    ap.add_argument("--edge-cpu", type=float, default=1.5)
    ap.add_argument("--edge-fill", type=float, default=0.9)
    ap.add_argument("--edge-priority", default="frontend,currencyservice,productcatalogservice,cartservice,redis-cart,"
                    "recommendationservice,adservice,shippingservice,checkoutservice,paymentservice,emailservice")
    ap.add_argument("--oracle")
    ap.add_argument("--log", required=True)
    return ap


def main():
    Maintainer2(parser().parse_args()).run()


if __name__ == "__main__":
    main()
