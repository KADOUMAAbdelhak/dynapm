"""Supplementary, author-requested analyses of the live campaign (28 Nov 2026), after the frozen analysis
(live/analyze_campaign.py, results in analysis/v1). Descriptive or diagnostic unless stated; none replaces
the frozen co-primary result.

  1. Exact segment-level sign-flip test (2^S sign patterns of the per-segment mean differences; two-sided;
     minimum attainable p = 2 / 2^S) next to the bootstrap p (frozen) and the mixed-model p.
  2. p99 latency: median over runs of the per-run p99 (failures = infinite) and the share of runs whose p99
     is a failure; request failure share. DEVIATION from the frozen plan (which lists p95/p99 latency).
  3. Latency by tier of the frontend (cloud/edge, at the scheduled send), actuation-latency distributions
     (resize API call, move-to-Ready), per-segment tables.
  4. Sensitivity diagnostics: floor-bound share of reserved CPU/memory per service and method; edge-node
     usage, requests and headroom; placement demand bound (sum of CPU requests >= sum of h x profile p95,
     the quantity the placement rule compares with edge_cpu x edge_fill); usage-vs-load fit per service;
     minimum detectable effect from the observed variance components.

  python live/analyze_campaign_supp.py --campaign results/live/campaign/main --out results/live/campaign/analysis/v1-supp
"""
from __future__ import annotations

import argparse, itertools, json, sys
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
from live.analyze_campaign import (CO_PRIMARY, COMPARATORS, DESIGN, TARGET, integrate, mixed, paired,   # noqa: E402
                                   request_steps, sha, shipped_requests, value_at)
from live.campaign import canonical_hash, plan                                                       # noqa: E402

METHODS = ("static-appd", "pw-6h", "dynapm-v2")
SENTINEL = 1e8          # slo_windows / run_metrics code failures as 1e9 s


# ------------------------------------------------------------------ inference helpers
def sign_flip(seg_means) -> tuple[float, float]:
    """Exact two-sided sign-flip test of mean(seg_means) = 0; returns (p, minimum attainable p)."""
    m = np.asarray(seg_means, dtype=float)
    t = abs(m.mean())
    flips = [abs((np.array(s) * m).mean()) for s in itertools.product((1, -1), repeat=len(m))]
    p = float(np.mean([f >= t - 1e-12 for f in flips]))
    return p, 2.0 / 2 ** len(m)


def var_components(diffs: pd.DataFrame) -> tuple[float, float, int]:
    """Balanced one-way random-effects moment estimates: (sigma2_segment, sigma2_within, R)."""
    g = diffs.groupby("segment")["diff"]
    R = int(g.count().min())
    msw = float(g.var(ddof=1).mean())
    msb = R * float(g.mean().var(ddof=1))
    return max(0.0, (msb - msw) / R), msw, R


def mde(s2_seg, s2_w, S, R, alpha=0.05, power=0.8, dist="t"):
    se = np.sqrt(s2_seg / S + s2_w / (S * R))
    q = (lambda x: stats.t.ppf(x, S - 1)) if dist == "t" else stats.norm.ppf
    return float((q(1 - alpha / 2) + q(power)) * se), float(se)


# ------------------------------------------------------------------ per-run timelines
def tier_timeline(events, service):
    """[(t, tier)]: every service starts on the cloud tier; a move takes effect when its pod is Ready (wall)."""
    tl = [(-np.inf, "cloud")]
    for e in events:
        if e["event"] == "move" and e["service"] == service and e.get("ok"):
            tl.append((e["wall"], e["to"]))
    return sorted(tl, key=lambda x: x[0])


def tier_at(tl, t):
    v = tl[0][1]
    for ti, tier in tl:
        if ti <= t:
            v = tier
        else:
            break
    return v


def load_run(d: Path):
    man = json.loads((d / "manifest.json").read_text())
    for f, h in man["outputs"].items():
        if sha(d / f) != h:
            raise SystemExit(f"output hash mismatch: {d.name}/{f}")
    run = json.loads((d / "run.json").read_text())
    events = [json.loads(l) for l in (d / "maintainer.jsonl").read_text().splitlines() if l.strip()]
    return man, run, events


def run_diag(d: Path, shipped: dict, design: dict):
    man, run, events = load_run(d)
    args = events[0]["args"]
    t0, slot_s, n = run["t0"], args["slot_seconds"], run["n_slots"]
    t1 = t0 + n * slot_s
    cpu_min, mem_min = design["sizing"]["cpu_min_m"], design["sizing"]["mem_min_mi"]
    edge_cpu = design["placement"]["edge_cpu"]
    budget = edge_cpu * design["placement"]["edge_fill"]
    meta = dict(name=d.name, rep=man["run"]["rep"], segment=man["run"]["segment"], method=man["run"]["method"])
    steps = request_steps(events, shipped, t0)

    # floor-bound reservation per service
    floor_rows = []
    for s, st in steps.items():
        at_floor_c = [(t, c if c == cpu_min else 0.0, m if m == mem_min else 0.0) for t, c, m in st]
        floor_rows.append(dict(**meta, service=s,
                               core_h=integrate(st, t0, t1, 1) / 1000 / 3600,
                               floor_core_h=integrate(at_floor_c, t0, t1, 1) / 1000 / 3600,
                               gib_h=integrate(st, t0, t1, 2) / 1024 / 3600,
                               floor_gib_h=integrate(at_floor_c, t0, t1, 2) / 1024 / 3600))

    # edge usage, requests, headroom; placement-demand bound at each refresh
    usage = json.loads((d / "usage.json").read_text())
    rates = np.asarray(json.loads((d / "rates.json").read_text()), dtype=float)[:n]
    mids = t0 + (np.arange(n) + 0.5) * slot_s
    tls = {s: tier_timeline(events, s) for s in shipped}
    edge_used, edge_req = np.zeros(n), np.zeros(n)
    fit_rows = []
    for s in shipped:
        cpu = np.asarray(usage[s]["cpu"], dtype=float)[:n] * 10.0            # % of one core -> millicores
        on_edge = np.array([tier_at(tls[s], t) == "edge" for t in mids])
        req = np.array([value_at(steps[s], t, 1) for t in mids])
        edge_used += np.where(on_edge, np.nan_to_num(cpu), 0.0) / 1000
        edge_req += np.where(on_edge, req, 0.0) / 1000
        fit_rows.append(pd.DataFrame(dict(service=s, method=meta["method"], rate=rates, cpu_m=cpu)))
    refresh_slots = sorted({e["slot"] for e in events if e["event"] == "refresh"})
    demand = []
    for k in refresh_slots:
        t = t0 + (k + 1) * slot_s + args["lag_seconds"] + 5.0      # just after the refresh's resizes
        demand.append(sum(value_at(steps[s], t, 1) for s in shipped) / 1000)
    n_edge_end = sum(tier_at(tls[s], t1) == "edge" for s in shipped)
    edge = dict(**meta, edge_used_mean=float(edge_used.mean()), edge_used_p95=float(np.percentile(edge_used, 95)),
                edge_used_max=float(edge_used.max()), edge_req_max=float(edge_req.max()),
                headroom_min_cores=float(edge_cpu - edge_used.max()),
                placement_demand_bound_max=float(max(demand)), placement_demand_bound_mean=float(np.mean(demand)),
                placement_budget=budget, services_on_edge_at_end=int(n_edge_end))

    # requests: tier latency and p99
    r = pd.read_csv(d / "requests.csv")
    succ = r.status.between(200, 399) & r.error.isna()
    lat = np.where(succ, r.latency_from_schedule_s, np.inf)
    lat_c = np.where(np.isinf(lat), 1e9, lat)
    tier = np.array([tier_at(tls["frontend"], t0 + o) for o in r.offset_s.to_numpy()])
    tier_rows = []
    for tv in ("cloud", "edge"):
        sel = tier == tv
        if sel.any():
            tier_rows.append(dict(**meta, tier=tv, n=int(sel.sum()), failed=int((~succ[sel]).sum()),
                                  lat_success=r.latency_from_schedule_s[sel & succ].to_numpy()))
    p99 = float(np.percentile(lat_c, 99))
    lat_row = dict(**meta, p99_s=p99, p99_failure_bound=p99 >= SENTINEL,
                   p99_success_only_s=float(np.percentile(r.latency_from_schedule_s[succ], 99)),
                   request_failure_share=float((~succ).mean()))

    act = [dict(**meta, kind="resize_api_s", v=e["api_s"]) for e in events if e["event"] == "resize"] + \
          [dict(**meta, kind="move_ready_s", v=e["ready_s"]) for e in events if e["event"] == "move"]
    return floor_rows, edge, tier_rows, lat_row, act, pd.concat(fit_rows)


def q(x, p):
    return float(np.percentile(x, p)) if len(x) else np.nan


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--campaign", required=True)
    ap.add_argument("--primary", required=True, help="analysis/v1 directory of the frozen analysis")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    design = json.loads(DESIGN.read_text())
    dh = canonical_hash(design)
    if dh != (REPO / "configs/dynapm_v2_live_campaign.json.sha256").read_text().split()[0]:
        raise SystemExit("campaign design hash mismatch")
    out = Path(a.out)
    if out.exists():
        raise SystemExit(f"{out} exists (never overwritten)")
    camp, prim = Path(a.campaign), Path(a.primary)
    shipped = shipped_requests((REPO / "live/k8s" / design["application"]["manifest"]).read_text())
    runs = pd.read_csv(prim / "runs.csv")
    primary = json.loads((prim / "analysis.json").read_text())

    floors, edges, tiers, lats, acts, fits = [], [], [], [], [], []
    for r in plan(design):
        d = camp / f"r{r['index']:02d}_rep{r['rep']}_{r['segment']}_{r['method']}"
        f, e, t, l, ac, fi = run_diag(d, shipped, design)
        floors += f; edges.append(e); tiers += t; lats.append(l); acts += ac; fits.append(fi)
    res = dict(campaign_design_hash=dh, note="supplementary; author-requested 28 Nov 2026; not part of the frozen analysis")

    # 1. sign-flip and mixed model next to the frozen bootstrap/Holm
    tests = []
    for x in primary["co_primary"]:
        comp = x["comparison"].split(" - ")[1]
        dd = paired(runs, x["endpoint"], comp)
        p_sf, p_min = sign_flip(dd.groupby("segment")["diff"].mean().to_numpy())
        tests.append(dict(endpoint=x["endpoint"], comparison=x["comparison"], estimate=x["estimate"],
                          ci_lo=x["ci_lo"], ci_hi=x["ci_hi"], p_boot=x["p_boot"], p_holm=x["p_holm"],
                          p_signflip=p_sf, p_signflip_min=p_min, p_mixed=x["mixed_model"].get("p"),
                          mixed_ci=[x["mixed_model"].get("lo"), x["mixed_model"].get("hi")]))
    res["co_primary_tests"] = tests

    # 2. p99 (deviation): median p99, failure-bound share, request failure share
    L = pd.DataFrame(lats)
    p99 = []
    for (seg, m), g in list(L.groupby(["segment", "method"])) + [(("all", m), g) for m, g in L.groupby("method")]:
        p99.append(dict(segment=seg, method=m, n_runs=len(g), median_p99_s=float(g.p99_s.median()),
                        share_runs_p99_failure=float(g.p99_failure_bound.mean()),
                        median_p99_success_only_s=float(g.p99_success_only_s.median()),
                        request_failure_share_mean=float(g.request_failure_share.mean())))
    res["p99"] = p99

    # 3a. latency by frontend tier
    T = pd.DataFrame(tiers)
    tier_sum = []
    for (m, tv), g in T.groupby(["method", "tier"]):
        x = np.concatenate(g.lat_success.to_list())
        n, fl = int(g.n.sum()), int(g.failed.sum())
        tier_sum.append(dict(method=m, tier=tv, n_requests=n, failure_share=fl / n, success_median_s=q(x, 50),
                             success_p95_s=q(x, 95), success_p99_s=q(x, 99)))
    res["latency_by_frontend_tier"] = tier_sum
    # 3b. actuation latency
    A = pd.DataFrame(acts)
    res["actuation"] = [dict(kind=k, method=m, n=len(g), p50=q(g.v, 50), p90=q(g.v, 90), p99=q(g.v, 99), max=float(g.v.max()))
                        for (k, m), g in A.groupby(["kind", "method"])]
    # 3c. per segment: means and paired differences
    cols = ["slo_violation_rate", "reserved_core_hours", "reserved_gib_hours", "request_failure_rate",
            "p95_latency_s", "time_underprov_cpu", "resizes", "edge_eth0_bytes"]
    seg_tab = runs.groupby(["segment", "method"])[cols].agg(["mean", "std"])
    seg_tab.columns = [f"{c}_{s}" for c, s in seg_tab.columns]
    res["per_segment_means"] = seg_tab.reset_index().to_dict(orient="records")
    seg_diff = []
    for ep in CO_PRIMARY:
        for comp in COMPARATORS:
            dd = paired(runs, ep, comp)
            for seg, g in dd.groupby("segment"):
                seg_diff.append(dict(endpoint=ep, comparison=f"{TARGET} - {comp}", segment=seg, mean=float(g["diff"].mean()),
                                     sd=float(g["diff"].std(ddof=1)), min=float(g["diff"].min()), max=float(g["diff"].max()),
                                     n_pos=int((g["diff"] > 0).sum()), n_neg=int((g["diff"] < 0).sum())))
    res["per_segment_paired"] = seg_diff

    # 4a. floor-bound reservation
    F = pd.DataFrame(floors)
    fb = F.groupby(["service", "method"])[["core_h", "floor_core_h", "gib_h", "floor_gib_h"]].sum()
    fb["floor_share_cpu"] = fb.floor_core_h / fb.core_h
    fb["floor_share_mem"] = fb.floor_gib_h / fb.gib_h
    res["floor_bound_by_service_method"] = fb.reset_index().to_dict(orient="records")
    tot = F.groupby("method")[["core_h", "floor_core_h", "gib_h", "floor_gib_h"]].sum()
    res["floor_bound_by_method"] = {m: dict(cpu=float(r.floor_core_h / r.core_h), mem=float(r.floor_gib_h / r.gib_h))
                                    for m, r in tot.iterrows()}
    # 4b. edge usage and placement demand
    E = pd.DataFrame(edges)
    res["edge"] = E.groupby("method")[["edge_used_mean", "edge_used_p95", "edge_used_max", "edge_req_max",
                                       "headroom_min_cores", "placement_demand_bound_max", "placement_demand_bound_mean",
                                       "services_on_edge_at_end"]].agg(["mean", "max", "min"]).round(4).to_dict()
    res["edge"] = {f"{k[0]}|{k[1]}": v for k, v in res["edge"].items()}
    res["edge_budget_cores"] = design["placement"]["edge_cpu"] * design["placement"]["edge_fill"]
    res["edge_overall"] = dict(placement_demand_bound_max=float(E.placement_demand_bound_max.max()),
                               edge_used_max=float(E.edge_used_max.max()), edge_used_p95_max=float(E.edge_used_p95.max()),
                               min_services_on_edge_at_end=int(E.services_on_edge_at_end.min()))
    # 4c. usage-vs-load fit per service (pooled slots, all runs): cpu_m = a + b * rate
    Fi = pd.concat(fits).dropna()
    h = design["sizing"]["headroom_h"]
    fit = []
    for s, g in Fi.groupby("service"):
        b, a0 = np.polyfit(g.rate, g.cpu_m, 1)
        top = g[g.rate >= g.rate.quantile(0.9)]
        fit.append(dict(service=s, intercept_m=float(a0), slope_m_per_rps=float(b),
                        p95_usage_m_all=q(g.cpu_m, 95), p95_usage_m_top_decile_rate=q(top.cpu_m, 95),
                        rate_for_h_mean_at_floor=float((design["sizing"]["cpu_min_m"] / h - a0) / b) if b > 0 else np.inf,
                        rate_for_h_mean_at_2x_floor=float((2 * design["sizing"]["cpu_min_m"] / h - a0) / b) if b > 0 else np.inf))
    res["usage_vs_load"] = fit
    # 4d. variance components and MDE (campaign 1 design and projections)
    md = []
    for ep in CO_PRIMARY:
        for comp in COMPARATORS:
            dd = paired(runs, ep, comp)
            s2s, s2w, R = var_components(dd)
            for (S, Rr, lab) in ((4, 5, "campaign 1 (4 x 5)"), (10, 2, "10 x 2"), (12, 2, "12 x 2"), (12, 3, "12 x 3")):
                for alpha in (0.05, 0.0125):
                    m_t, se = mde(s2s, s2w, S, Rr, alpha, 0.8, "t")
                    m_z, _ = mde(s2s, s2w, S, Rr, alpha, 0.8, "z")
                    md.append(dict(endpoint=ep, comparison=f"{TARGET} - {comp}", design=lab, alpha=alpha,
                                   sigma2_segment=s2s, sigma2_within=s2w, se=se, mde80_t=m_t, mde80_z=m_z,
                                   signflip_min_p=2.0 / 2 ** S))
    res["mde"] = md

    out.mkdir(parents=True)
    F.to_csv(out / "floor_by_run_service.csv", index=False)
    E.to_csv(out / "edge_by_run.csv", index=False)
    L.to_csv(out / "latency_by_run.csv", index=False)
    pd.DataFrame(res["usage_vs_load"]).to_csv(out / "usage_vs_load.csv", index=False)
    res["source"] = dict(script_sha256=sha(__file__), primary_analysis_sha256=sha(prim / "analysis.json"))
    (out / "supp.json").write_text(json.dumps(res, indent=1, default=float))
    print("written", out)


if __name__ == "__main__":
    main()
