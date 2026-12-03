"""Campaign 3 maintainer (DESIGN_v2_campaign3 section 3b): the campaign-2 maintainer (live/maintainer2.py, unchanged)
with the cost-aware placement consumer and the field-specific DynAPM content.

Placement (every method, `place`):
  - pinned services (redis-cart) are never moved;
  - mandatory moves: if the services on the edge no longer fit edge_cpu x edge_fill at their applied requests, evict
    edge services to the cloud in reverse priority order until they fit;
  - optional moves: the cloud services that fit in priority order form the candidate set (campaign 2's greedy rule);
    a candidate moves only if H x gain_s > K_s, where gain_s is its marginal latency saving per dependent request
    within the target placement (fewer tier crossings x the edge-cloud round trip), H the profile horizon in testbed
    seconds and K_s the move cost per dependent request/s calibrated from campaign 2; candidates that fail are
    dropped one at a time (lowest net value first) and the gains recomputed;
  - hysteresis (same target at 2 consecutive refreshes) and dwell (2 refresh intervals) as in campaign 2;
  - moves run one at a time in a worker thread, mandatory first; each waits for Ready and for the old pod to be gone;
    moves not started by the next refresh are dropped and re-decided.
Content `dynapm-fs`: class fields from the frozen skill gate (as dynapm-v2), p95 fields from the pre-trained global
LightGBM (live/train_live_global.py) at the last commit, persistence fallback where it has no forecast.
"""
from __future__ import annotations

import argparse, csv, json, pickle, queue, subprocess, sys, threading, time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live.maintainer import KUBECTL, REFRESH_SLOTS, kubectl, DAY, S, P, arrays_from_series  # noqa: E402,F401
from live.maintainer2 import Maintainer2, parser as parser2  # noqa: E402

PINNED = {"redis-cart": "cloud"}
TASK_WEIGHTS = {"index": 1, "setCurrency": 2, "browseProduct": 10, "addToCart": 2, "viewCart": 3, "checkout": 1}
# call edges per request (upstream Online Boutique handlers; each edge counted once per request)
CALLS = {
    "index": [("user", "frontend"), ("frontend", "currencyservice"), ("frontend", "productcatalogservice"),
              ("frontend", "cartservice"), ("cartservice", "redis-cart"), ("frontend", "adservice")],
    "setCurrency": [("user", "frontend")],
    "browseProduct": [("user", "frontend"), ("frontend", "productcatalogservice"), ("frontend", "currencyservice"),
                      ("frontend", "cartservice"), ("cartservice", "redis-cart"), ("frontend", "recommendationservice"),
                      ("recommendationservice", "productcatalogservice"), ("frontend", "adservice")],
    "addToCart": [("user", "frontend"), ("frontend", "productcatalogservice"), ("frontend", "cartservice"),
                  ("cartservice", "redis-cart")],
    "viewCart": [("user", "frontend"), ("frontend", "currencyservice"), ("frontend", "cartservice"), ("cartservice", "redis-cart"),
                 ("frontend", "recommendationservice"), ("recommendationservice", "productcatalogservice"),
                 ("frontend", "shippingservice"), ("frontend", "productcatalogservice")],
    "checkout": [("user", "frontend"), ("frontend", "checkoutservice"), ("checkoutservice", "cartservice"),
                 ("cartservice", "redis-cart"), ("checkoutservice", "productcatalogservice"),
                 ("checkoutservice", "currencyservice"), ("checkoutservice", "shippingservice"),
                 ("checkoutservice", "paymentservice"), ("checkoutservice", "emailservice"),
                 ("frontend", "recommendationservice"), ("recommendationservice", "productcatalogservice"),
                 ("frontend", "currencyservice")],
}


def crossings(task: str, tiers: dict) -> int:
    t = dict(tiers, user="edge")                      # users enter through the edge node
    return sum(t[a] != t[b] for a, b in CALLS[task])


def gain_per_dependent_request(s: str, tiers: dict, rtt_s: float) -> float:
    """Latency saved per request that depends on s by having s on the edge rather than the cloud, all other
    services at their tiers in `tiers` (marginal value of s within that placement)."""
    on, off = dict(tiers, **{s: "edge"}), dict(tiers, **{s: "cloud"})
    dep = [k for k, e in CALLS.items() if any(s in x for x in e)]
    w = sum(TASK_WEIGHTS[k] for k in dep)
    if not w:
        return 0.0
    saved = sum(TASK_WEIGHTS[k] * (crossings(k, off) - crossings(k, on)) for k in dep)
    return rtt_s * saved / w


EPS = 1e-9


def decide(order, tiers, needs, capacity, K, horizon_s, rtt_s, pinned=PINNED):
    """One refresh of the cost-aware rule. Returns (targets, detail). Pure: no cluster access.

    1. mandatory: evict edge services in reverse priority until the edge fits;
    2. candidate set: cloud services added in priority order while they fit (campaign 2's greedy rule);
    3. each candidate's value = horizon x its marginal gain within the target placement; while some candidate's
       value does not exceed its move cost K, drop the one with the lowest value - K and recompute."""
    target = dict(tiers); detail = {}
    for s, t in pinned.items():
        if s in target:
            target[s] = t
    movable = [s for s in order if s in tiers and s not in pinned]
    on_edge = [s for s in movable if tiers[s] == "edge"]
    used = sum(needs[s] for s in on_edge) + sum(needs[s] for s in pinned if target.get(s) == "edge")
    for s in reversed(on_edge):
        if used <= capacity + EPS:
            break
        target[s] = "cloud"; used -= needs[s]; detail[s] = dict(kind="mandatory", need=needs[s])
    cand = []
    for s in movable:
        if target[s] == "cloud" and s not in detail and used + needs[s] <= capacity + EPS:
            cand.append(s); used += needs[s]
    dropped = []
    while cand:
        plan = dict(target, **{s: "edge" for s in cand})
        val = {s: horizon_s * gain_per_dependent_request(s, plan, rtt_s) - K[s] for s in cand}
        worst = min(cand, key=lambda s: (val[s], -order.index(s)))
        if val[worst] > 0:
            break
        cand.remove(worst); used -= needs[worst]; dropped.append(worst)
        detail[worst] = dict(kind="optional", need=needs[worst], net_value=val[worst], K=K[worst], move=False)
    plan = dict(target, **{s: "edge" for s in cand})
    for s in cand:
        g = gain_per_dependent_request(s, plan, rtt_s)
        detail[s] = dict(kind="optional", need=needs[s], gain_s=g, net_value=horizon_s * g - K[s], K=K[s], move=True)
        target[s] = "edge"
    return target, dict(detail=detail, edge_used=used, capacity=capacity, dropped=dropped)


def load_K(path) -> dict:
    with open(path) as f:
        return {r["service"]: float(r["median"]) for r in csv.DictReader(f)}


class Maintainer3(Maintainer2):
    def __init__(self, a):
        super().__init__(a)
        self.K = load_K(a.move_cost)
        self.horizon_s = DAY * a.slot_seconds
        self.learner, self.model_load_s = None, None
        if a.method == "dynapm-fs":
            t = time.time()
            with open(Path(a.global_model) / "learner.pkl", "rb") as f:
                self.learner = pickle.load(f)
            self.model_load_s = time.time() - t
        self.moves = queue.Queue()
        self.mover = threading.Thread(target=self._move_worker, daemon=True); self.mover.start()
        if a.probe_interval_s:
            threading.Thread(target=self._probe, daemon=True).start()
        self.emit(event="c3_start", K=self.K, horizon_s=self.horizon_s, rtt_s=a.cross_rtt_s, pinned=PINNED,
                  model_load_s=self.model_load_s, global_model=a.global_model)

    # ---------------------------------------------------------------- content
    def content(self, st):
        if self.a.method != "dynapm-fs":
            return super().content(st)
        a = arrays_from_series(("live", st.name), self.start_label, st.cpu, st.mem, st.boot_slots)
        now = len(st.cpu) - 1
        fields, prov = self.dynapm_v2(a, now)
        t = time.perf_counter()
        p95, src = self.global_p95(a, now)
        fields = dict(fields)
        for r, key in (("cpu", "cpu_p95"), ("mem", "mem_p95")):
            if p95.get(r) is not None:
                fields[key] = p95[r]
        prov = dict(prov, p95_source=src, p95_predict_s=time.perf_counter() - t)
        return fields, prov

    def global_p95(self, a, now):
        """p95 forecast of the global model at the last commit <= now; persistence where unavailable."""
        from dynapm.v2.global_model import compact_from_prepared, scaled
        c = self.design["content_method_dynapm_v2"]
        pr = P.prepare(a, ewma_half_life_days=c["ewma_half_life_days"])
        commits = [x for x, _ in pr.commits if x <= now]
        if not commits:
            return {}, "init"
        last = commits[-1]
        i = int(np.searchsorted(pr.D, last))
        if i >= len(pr.D) or pr.D[i] != last:
            return {}, "persist (no decision row)"
        cs = scaled(compact_from_prepared(pr, "live", a.key[1]))
        out = self.learner.predict(cs.X[i:i + 1], {r: (cs.base[r][0][i:i + 1], cs.base[r][1][i:i + 1]) for r in cs.base})
        res = {}
        for r, (mu, sd) in cs.scale.items():
            v = float(out[r][1][0]) * sd + mu
            res[r] = v if np.isfinite(v) else None
        if any(v is None for v in res.values()):
            per = S.to_fields(a, S.window_profile(a, now, DAY))
            res = {r: (v if v is not None else per[f"{r}_p95"]) for r, v in res.items()}
            return res, "global+persist"
        return res, "global"

    # ---------------------------------------------------------------- placement
    def place(self):
        order = self.a.edge_priority.split(",")
        live = [s for s in order if s in self.svc and self.svc[s].profile is not None]
        needs = {s: self.need(self.svc[s]) for s in live}
        tiers = {s: self.svc[s].tier for s in live}
        target, det = decide(live, tiers, needs, self.edge_capacity, self.K, self.horizon_s, self.a.cross_rtt_s)
        self.emit(event="placement", slot=self.slot, need=needs, tiers=tiers, target=target, **det)
        while True:                                   # moves not started since the last refresh are dropped
            try:
                self.emit(event="move_dropped", service=self.moves.get_nowait()[0].name, slot=self.slot)
            except queue.Empty:
                break
        mand, opt = [], []
        for s in live:
            st = self.svc[s]
            st.pending_tier = (st.pending_tier + [target[s]])[-2:]
            stable = len(st.pending_tier) == 2 and len(set(st.pending_tier)) == 1
            dwell_ok = self.slot - st.last_move_slot >= 2 * REFRESH_SLOTS
            if target[s] != st.tier and stable and dwell_ok and s not in PINNED:
                (mand if det["detail"].get(s, {}).get("kind") == "mandatory" else opt).append((st, target[s]))
        for m in mand + opt:
            self.moves.put(m)

    def _probe(self):
        """Move-cost calibration only (DESIGN_v2_campaign3 3b.7): from --probe-start-slot, one move every
        --probe-interval-s, services in priority order except pinned ones, each to the other tier."""
        order = [s for s in self.a.edge_priority.split(",") if s in self.svc and s not in PINNED]
        while self.t0 is None:
            time.sleep(0.5)
        nxt = self.t0 + self.a.probe_start_slot * self.a.slot_seconds
        i = 0
        while nxt < self.t0 + (self.a.slots - 60) * self.a.slot_seconds:
            time.sleep(max(0.0, nxt - time.time()))
            while not self.moves.empty() or self.moving:
                time.sleep(0.5)
            st = self.svc[order[i % len(order)]]
            self.moves.put((st, "edge" if st.tier == "cloud" else "cloud"))
            self.emit(event="probe_move", service=st.name, slot=self.slot)
            i += 1; nxt += self.a.probe_interval_s

    moving = False

    def _move_worker(self):
        while True:
            st, tier = self.moves.get()
            self.moving = True
            self.move(st, tier)
            t = time.time()
            while time.time() - t < 60:               # wait until the old pod is gone (drained)
                pods = json.loads(kubectl(self.a.context, "-n", "ob", "get", "pods", "-l", f"app={st.name}", "-o", "json"))["items"]
                if len(pods) <= 1 and not any(p["metadata"].get("deletionTimestamp") for p in pods):
                    break
                time.sleep(1)
            self.emit(event="move_drained", service=st.name, drain_s=time.time() - t, slot=self.slot)
            self.moving = False


def parser():
    ap = parser2()
    for act in ap._actions:
        if act.dest == "method":
            act.choices = ("static-appd", "pw-6h", "dynapm-v2", "dynapm-fs", "oracle-calibration")
    ap.add_argument("--move-cost", required=True, help="K_by_service.csv from live/move_cost_calibration.py")
    ap.add_argument("--cross-rtt-s", type=float, required=True, help="edge-cloud round trip measured at bring-up")
    ap.add_argument("--global-model", help="directory with learner.pkl (dynapm-fs)")
    ap.add_argument("--probe-interval-s", type=float, default=0.0, help="move-cost calibration only (3b.7)")
    ap.add_argument("--probe-start-slot", type=int, default=144)
    return ap


def main():
    Maintainer3(parser().parse_args()).run()


if __name__ == "__main__":
    main()
