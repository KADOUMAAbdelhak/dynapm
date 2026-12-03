"""Campaign 2: what causes the SLO violations around placement moves (Phase 3a; EXPLORATORY, no new runs).

Inputs: results/live/campaign2/main/r*/ (maintainer.jsonl move events, requests.csv, run.json), the deployed
manifest live/k8s/online-boutique-burstable.yaml. A move is the Deployment patch (node selector, and the template
resources) followed by `kubectl rollout status`; its interval is [wall - ready_s, wall] on the run clock.

Phases per successful move (request start time relative to the move): pre [-30, 0) s, during [0, ready_s),
post1 [ready_s, ready_s + 15) s, post2 [ready_s + 15, ready_s + 45) s. For each phase: requests, failures by kind
(HTTP 500 from the frontend, client timeout at 5 s, connection reset/disconnect), p95 latency of successful
requests. Requests are split into tasks that depend on the moved service and tasks that do not (Online Boutique
call graph, DEPENDS below), so failures can be attributed to the moved service rather than to coinciding events.

Questions (Phase 3a): cold start (failures or slow requests after the new pod is Ready), re-routing (failures while
the old pod terminates, connection resets), Redis state loss (cart tasks after redis-cart moves), rollout parameters
(from the manifest: strategy fields), compression (move duration relative to the 60-s SLO window and the 75-s refresh).

  python live/explore_campaign2_move_causes.py --out results/live/campaign2/analysis/v1-explore-move-causes
"""
from __future__ import annotations

import argparse, glob, json, re
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
RUNS = REPO / "results/live/campaign2/main"
MANIFEST = REPO / "live/k8s/online-boutique-burstable.yaml"
# Online Boutique frontend handlers -> backends they call (upstream source, frontend/handlers.go)
DEPENDS = {
    "index": {"frontend", "productcatalogservice", "currencyservice", "adservice", "cartservice", "redis-cart"},
    "setCurrency": {"frontend"},
    "browseProduct": {"frontend", "productcatalogservice", "currencyservice", "recommendationservice", "adservice",
                      "cartservice", "redis-cart"},
    "addToCart": {"frontend", "productcatalogservice", "cartservice", "redis-cart"},
    "viewCart": {"frontend", "cartservice", "redis-cart", "recommendationservice", "productcatalogservice",
                 "currencyservice", "shippingservice"},
    "checkout": {"frontend", "checkoutservice", "cartservice", "redis-cart", "productcatalogservice", "currencyservice",
                 "shippingservice", "paymentservice", "emailservice", "recommendationservice"},
}
PHASES = [("pre", -30, 0), ("during", 0, None), ("post1", None, 15), ("post2", 15, 45)]
REFRESH_S, WINDOW_S, COMPRESSION = 75.0, 60.0, 288


def kind(row):
    if row.status in (200, 302) and not isinstance(row.error, str):
        return "ok"
    if isinstance(row.error, str) and "Timeout" in row.error:
        return "timeout"
    if isinstance(row.error, str):
        return "reset"
    return "http500" if row.status == 500 else f"http{row.status}"


def phase_bounds(name, lo, hi, ready):
    if name == "pre":
        return lo, hi
    if name == "during":
        return 0.0, ready
    if name == "post1":
        return ready, ready + hi
    return ready + lo, ready + hi


def runs(root=None, pattern="r*_rep*"):
    for d in sorted(Path(root or RUNS).glob(pattern)):
        if not (d / "manifest.json").exists():
            continue
        run = json.loads((d / "run.json").read_text())
        ev = [json.loads(l) for l in open(d / "maintainer.jsonl")]
        req = pd.read_csv(d / "requests.csv")
        req["kind"] = [kind(r) for r in req.itertuples()]
        req["lat"] = req.end_s - req.start_s
        yield d.name, run, ev, req


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out = Path(a.out); out.mkdir(parents=True, exist_ok=False)
    moves, ph = [], []
    for name, run, ev, req in runs():
        method = name.split("_")[-1]
        mv = [e for e in ev if e["event"] in ("move", "move_revert")]
        for e in mv:
            t1 = e["wall"] - run["t0"]; t0 = t1 - e["ready_s"]
            same = [x for x in mv if x is not e and abs((x["wall"] - x["ready_s"]) - (e["wall"] - e["ready_s"])) < 5]
            moves.append(dict(run=name, method=method, service=e["service"], event=e["event"], ok=e["ok"],
                              direction=f"{e.get('frm', e.get('tier'))}->{e.get('to', e.get('tier'))}", slot=e["slot"],
                              start_s=t0, ready_s=e["ready_s"], concurrent_moves=len(same)))
            if e["event"] != "move" or not e["ok"]:
                continue
            rel = req.start_s - t0
            dep = req.task.map(lambda t: e["service"] in DEPENDS[t])
            for pn, lo, hi in PHASES:
                a0, a1 = phase_bounds(pn, lo, hi, e["ready_s"])
                sel = (rel >= a0) & (rel < a1)
                for grp, m in (("dependent", sel & dep), ("independent", sel & ~dep)):
                    g = req[m]
                    okl = g.lat[g.kind == "ok"]
                    ph.append(dict(run=name, method=method, service=e["service"], direction=moves[-1]["direction"],
                                   phase=pn, tasks=grp, n=len(g), dur_s=a1 - a0,
                                   **{k: int((g.kind == k).sum()) for k in ("http500", "timeout", "reset")},
                                   p95_ok_s=float(np.percentile(okl, 95)) if len(okl) else np.nan))
    M, P = pd.DataFrame(moves), pd.DataFrame(ph)
    M.to_csv(out / "moves.csv", index=False); P.to_csv(out / "phases.csv", index=False)

    # summaries
    P["fail"] = P.http500 + P.timeout + P.reset
    agg = P.groupby(["phase", "tasks"])[["n", "fail", "http500", "timeout", "reset"]].sum()
    agg["fail_rate"] = agg.fail / agg.n
    by_svc = P[P.tasks == "dependent"].groupby(["service", "phase"])[["n", "fail", "timeout", "reset", "http500"]].sum()
    by_svc["fail_rate"] = by_svc.fail / by_svc.n
    lat = P.groupby(["phase", "tasks"]).p95_ok_s.median()
    ok = M[(M.event == "move") & M.ok]
    comp = dict(n_moves=int(len(ok)), ready_s_median=float(ok.ready_s.median()), ready_s_p90=float(ok.ready_s.quantile(.9)),
                ready_s_max=float(ok.ready_s.max()), share_of_window_median=float(ok.ready_s.median() / WINDOW_S),
                share_of_refresh_median=float(ok.ready_s.median() / REFRESH_S),
                trace_minutes_per_move_median=float(ok.ready_s.median() * COMPRESSION / 60),
                concurrent_moves_median=float(ok.concurrent_moves.median() + 1),
                n_reverts=int((M.event == "move_revert").sum()), n_failed_moves=int(((M.event == "move") & ~M.ok).sum()))
    man = MANIFEST.read_text()
    rollout = dict(strategy_fields_in_manifest=bool(re.search(r"strategy:|maxSurge|maxUnavailable", man)),
                   kubernetes_default="RollingUpdate, maxSurge 25% (rounds up to 1 pod), maxUnavailable 25% (rounds down "
                                      "to 0 pods): with 1 replica the new pod starts first and the old pod is terminated "
                                      "only after the new one is Ready (surge-first)",
                   termination_grace_s=sorted(set(int(x) for x in re.findall(r"terminationGracePeriodSeconds: (\d+)", man))),
                   prestop_hooks=bool(re.search(r"preStop", man)),
                   redis_volume="emptyDir" if re.search(r"redis-data\s*\n\s*emptyDir", man) else "other")
    redis = P[(P.service == "redis-cart") & (P.tasks == "dependent")].groupby("phase")[["n", "fail", "http500", "timeout", "reset"]].sum()
    (out / "summary.json").write_text(json.dumps(dict(compression=comp, rollout=rollout), indent=1))
    with open(out / "summary.txt", "w") as f:
        for t, x in (("failures by phase and task dependence", agg), ("dependent tasks, by moved service", by_svc),
                     ("median p95 latency of successful requests", lat), ("redis-cart moves, dependent tasks", redis)):
            f.write(f"== {t}\n{x.round(4).to_string()}\n\n")
        f.write(json.dumps(dict(compression=comp, rollout=rollout), indent=1))
    print((out / "summary.txt").read_text())


if __name__ == "__main__":
    main()
