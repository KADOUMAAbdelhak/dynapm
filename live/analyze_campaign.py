"""Analysis of the live campaign (frozen design configs/dynapm_v2_live_campaign.json, section "analysis").

Co-primary endpoints per run:
  * SLO-violation rate: share of the run's 1-min windows whose p95 latency (from the scheduled send,
    failures = infinite) exceeds 500 ms (recomputed from requests.csv with the runner's own
    `slo_windows` and checked against run.json);
  * reserved core-hours: time integral over the measured window [t0, t0 + slots x slot_s] of the
    summed CPU requests of the 11 app containers, reconstructed from the maintainer log: each service
    starts at its shipped template request; a resize sets the request from its wall time; a move
    starts a new pod from the template, so from the move start (wall - ready_s) until the following
    re-apply resize the request is the template value again (the old pod's overlap is not counted).

Pre-declared analysis: comparisons DynAPM-v2 - Static AppD and DynAPM-v2 - PW-6h; paired difference per
(segment, repetition); estimate = mean over segments of the per-segment mean difference; 95% percentile
interval from a segment-level bootstrap (resample segments, then repetitions within each drawn segment),
B 10,000, seed 20251022; Holm over the 2 endpoints x 2 comparisons. Secondary: mixed model (difference ~ 1,
segment random intercept), unadjusted.

Implementation choices fixed here (the frozen design does not state them), written before the pooled
results were computed: the p-value for Holm is the two-sided bootstrap p from the same bootstrap
distribution, p = min(1, 2 min(P*(theta <= 0), P*(theta >= 0))), floored at 1/B, so a Holm-rejection at
0.05 agrees with the unadjusted interval excluding 0 before adjustment; differences are DynAPM-v2 minus the
comparator, so negative is better for both co-primary endpoints.

Secondary endpoints are computed per run and summarised with the same paired estimate and bootstrap interval,
without multiplicity adjustment (descriptive).

  python live/analyze_campaign.py --campaign results/live/campaign/main --out results/live/campaign/analysis/v1
"""
from __future__ import annotations

import argparse, hashlib, json, re, sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
from live.calibrate import slo_windows                                  # noqa: E402

DESIGN = REPO / "configs/dynapm_v2_live_campaign.json"
TARGET = "dynapm-v2"
COMPARATORS = ("static-appd", "pw-6h")
CO_PRIMARY = ("slo_violation_rate", "reserved_core_hours")


def sha(p) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


# ------------------------------------------------------------------ shipped template requests
def _cpu_m(q: str) -> float:
    return float(q[:-1]) if q.endswith("m") else float(q) * 1000


def _mem_mi(q: str) -> float:
    units = {"Ki": 1 / 1024, "Mi": 1, "Gi": 1024}
    for u, f in units.items():
        if q.endswith(u):
            return float(q[:-2]) * f
    return float(q) / 2 ** 20


def shipped_requests(manifest_text: str) -> dict:
    """{deployment: (cpu_m, mem_mi)} of the app container (server/redis) of every Deployment."""
    out = {}
    for doc in re.split(r"^---\s*$", manifest_text, flags=re.M):
        if not re.search(r"^kind:\s*Deployment\s*$", doc, flags=re.M):
            continue
        name = re.search(r"^metadata:\s*\n(?:\s+.*\n)*?\s+name:\s*(\S+)", doc, flags=re.M).group(1)
        m = re.search(r"- name:\s*(?:server|redis)\s*\n(?:.*\n)*?\s+requests:\s*\n\s+cpu:\s*(\S+)\s*\n\s+memory:\s*(\S+)", doc)
        out[name] = (_cpu_m(m.group(1)), _mem_mi(m.group(2)))
    return out


# ------------------------------------------------------------------ per-run reconstruction
def request_steps(events, shipped, t0):
    """{service: [(t, cpu_m, mem_mi), ...]} step functions of the requests, sorted by time."""
    steps = {s: [(t0, c, m)] for s, (c, m) in shipped.items()}
    for e in events:
        if e["event"] == "resize" and e.get("ok"):
            steps[e["service"]].append((e["wall"], float(e["cpu_m"]), float(e["mem_mi"])))
        elif e["event"] == "move":
            c, m = shipped[e["service"]]
            steps[e["service"]].append((e["wall"] - e["ready_s"], c, m))
    for s in steps:
        steps[s].sort(key=lambda x: x[0])
    return steps


def integrate(step, t_a, t_b, k):
    """Integral over [t_a, t_b] (seconds) of component k (1 cpu, 2 mem) of a step function."""
    total = 0.0
    for i, (t, *_v) in enumerate(step):
        lo = max(t, t_a)
        hi = min(step[i + 1][0] if i + 1 < len(step) else np.inf, t_b)
        if hi > lo:
            total += step[i][k] * (hi - lo)
    return total


def value_at(step, t, k):
    v = step[0][k]
    for s in step:
        if s[0] <= t:
            v = s[k]
        else:
            break
    return v


def run_metrics(d: Path, shipped: dict) -> dict:
    run = json.loads((d / "run.json").read_text())
    man = json.loads((d / "manifest.json").read_text())
    for f, h in man["outputs"].items():
        if sha(d / f) != h:
            raise SystemExit(f"output hash mismatch: {d.name}/{f}")
    slo = slo_windows(d / "requests.csv")
    if slo["n_windows"] != run["n_windows"] or abs(slo["frac_ok"] - run["frac_ok"]) > 1e-12:
        raise SystemExit(f"SLO windows differ from run.json: {d.name}")
    events = [json.loads(l) for l in (d / "maintainer.jsonl").read_text().splitlines() if l.strip()]
    args = events[0]["args"]
    t0, slot_s, n = run["t0"], args["slot_seconds"], run["n_slots"]
    t1 = t0 + n * slot_s
    steps = request_steps(events, shipped, t0)
    core_s = sum(integrate(st, t0, t1, 1) for st in steps.values()) / 1000.0
    gib_s = sum(integrate(st, t0, t1, 2) for st in steps.values()) / 1024.0

    usage = json.loads((d / "usage.json").read_text())
    mids = t0 + (np.arange(n) + 0.5) * slot_s
    used_core_s, used_gib_s, under, cells = 0.0, 0.0, 0, 0
    for s, u in usage.items():
        cpu = np.asarray(u["cpu"], dtype=float)[:n] / 100.0          # % of one core -> cores
        mem = np.asarray(u["mem"], dtype=float)[:n] / 100.0          # % of 1 GiB -> GiB
        req = np.array([value_at(steps[s], t, 1) for t in mids]) / 1000.0
        ok = np.isfinite(cpu)
        used_core_s += float(np.nansum(cpu) * slot_s)
        used_gib_s += float(np.nansum(mem) * slot_s)
        under += int((cpu[ok] > req[ok]).sum()); cells += int(ok.sum())

    r = pd.read_csv(d / "requests.csv")
    succ = r.status.between(200, 399) & r.error.isna()
    lat = np.where(succ, r.latency_from_schedule_s, np.inf)
    lat_c = np.where(np.isinf(lat), 1e9, lat)
    dur = n * slot_s
    end = next((e for e in events if e["event"] == "end"), {})
    resizes = [e for e in events if e["event"] == "resize"]
    moves = [e for e in events if e["event"] == "move"]
    refresh = [e for e in events if e["event"] == "refresh"]
    eth = sum(man["edge_eth0_after"][k] - man["edge_eth0_before"][k] for k in ("rx_bytes", "tx_bytes"))
    return dict(
        name=d.name, rep=man["run"]["rep"], segment=man["run"]["segment"], method=man["run"]["method"],
        seed=man["run"]["seed"], n_windows=slo["n_windows"],
        slo_violation_rate=1.0 - slo["frac_ok"],
        reserved_core_hours=core_s / 3600.0,
        request_failure_rate=float((~succ).mean()),
        p95_latency_s=float(np.percentile(lat_c, 95)), p99_latency_s=float(np.percentile(lat_c, 99)),
        throughput_rps=float(succ.sum() / dur),
        reserved_gib_hours=gib_s / 3600.0,
        used_core_hours=used_core_s / 3600.0, used_gib_hours=used_gib_s / 3600.0,
        overprov_core_hours=(core_s - used_core_s) / 3600.0, overprov_gib_hours=(gib_s - used_gib_s) / 3600.0,
        time_underprov_cpu=under / cells if cells else np.nan,
        resizes=len(resizes), moves=len(moves),
        edge_eth0_bytes=float(eth),
        maintainer_cpu_s=float(end.get("user_s", np.nan) + end.get("sys_s", np.nan)),
        maintainer_peak_rss_mib=float(end.get("maxrss_bytes", np.nan)) / 2 ** 20,
        refresh_wall_s_median=float(np.median([e["wall_s"] for e in refresh])) if refresh else np.nan,
        resize_api_s_median=float(np.median([e["api_s"] for e in resizes])) if resizes else np.nan,
        move_ready_s_median=float(np.median([e["ready_s"] for e in moves])) if moves else np.nan,
        container_restarts=int(sum(sum(v.values()) if isinstance(v, dict) else v
                                   for v in man["summary"]["container_restarts"].values())),
    )


# ------------------------------------------------------------------ inference
def paired(df: pd.DataFrame, metric: str, comparator: str) -> pd.DataFrame:
    """Rows (segment, rep, diff = target - comparator)."""
    w = df.pivot_table(index=["segment", "rep"], columns="method", values=metric, aggfunc="first")
    out = (w[TARGET] - w[comparator]).rename("diff").reset_index()
    if out["diff"].isna().any():
        raise SystemExit(f"unpaired runs for {metric} {comparator}")
    return out


def estimate(diffs: pd.DataFrame) -> float:
    return float(diffs.groupby("segment")["diff"].mean().mean())


def bootstrap(diffs: pd.DataFrame, B: int, seed: int) -> np.ndarray:
    """Segment-level bootstrap: draw segments with replacement, then repetitions within each drawn segment."""
    rng = np.random.default_rng(seed)
    groups = [g["diff"].to_numpy() for _, g in diffs.groupby("segment")]
    S = len(groups)
    out = np.empty(B)
    for b in range(B):
        segs = rng.integers(0, S, S)
        out[b] = np.mean([groups[s][rng.integers(0, len(groups[s]), len(groups[s]))].mean() for s in segs])
    return out


def boot_p(th: np.ndarray) -> float:
    p = 2 * min((th <= 0).mean(), (th >= 0).mean())
    return float(min(1.0, max(p, 1.0 / len(th))))


def holm(p: dict) -> dict:
    keys = sorted(p, key=p.get)
    m, run_max, out = len(keys), 0.0, {}
    for i, k in enumerate(keys):
        run_max = max(run_max, min(1.0, (m - i) * p[k]))
        out[k] = run_max
    return out


def mixed(diffs: pd.DataFrame) -> dict:
    import statsmodels.formula.api as smf
    try:
        f = smf.mixedlm("diff ~ 1", diffs, groups=diffs["segment"]).fit(reml=True)
        lo, hi = f.conf_int().loc["Intercept"]
        return dict(est=float(f.params["Intercept"]), lo=float(lo), hi=float(hi), p=float(f.pvalues["Intercept"]),
                    segment_var=float(f.cov_re.iloc[0, 0]), converged=bool(f.converged))
    except Exception as e:                                    # reported, never hidden
        return dict(error=repr(e))


def analyse(df: pd.DataFrame, metrics, B: int, seed: int) -> list:
    rows = []
    for metric in metrics:
        for comp in COMPARATORS:
            dd = paired(df, metric, comp)
            th = bootstrap(dd, B, seed)
            per_seg = dd.groupby("segment")["diff"].agg(["mean", "std", "count"])
            rows.append(dict(endpoint=metric, comparison=f"{TARGET} - {comp}", estimate=estimate(dd),
                             ci_lo=float(np.percentile(th, 2.5)), ci_hi=float(np.percentile(th, 97.5)),
                             p_boot=boot_p(th), n_pairs=len(dd),
                             per_segment={s: dict(mean=float(r["mean"]), sd=float(r["std"]), n=int(r["count"]))
                                          for s, r in per_seg.iterrows()},
                             mixed_model=mixed(dd)))
    return rows


SECONDARY = ("request_failure_rate", "p95_latency_s", "p99_latency_s", "throughput_rps", "reserved_gib_hours",
             "overprov_core_hours", "overprov_gib_hours", "time_underprov_cpu", "resizes", "moves",
             "edge_eth0_bytes", "maintainer_cpu_s", "maintainer_peak_rss_mib", "refresh_wall_s_median",
             "resize_api_s_median", "move_ready_s_median", "container_restarts")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--campaign", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    design = json.loads(DESIGN.read_text())
    from live.campaign import canonical_hash, plan
    dh = canonical_hash(design)
    frozen = (REPO / "configs/dynapm_v2_live_campaign.json.sha256").read_text().split()[0]
    if dh != frozen:
        raise SystemExit("campaign design hash mismatch")
    B, seed = 10_000, 20251022
    if "B 10,000, seed 20251022" not in design["analysis"]["interval"]:
        raise SystemExit("bootstrap settings differ from the frozen design")
    out = Path(a.out)
    if out.exists():
        raise SystemExit(f"{out} exists (never overwritten)")
    camp = Path(a.campaign)
    mpath = REPO / "live/k8s" / design["application"]["manifest"]
    shipped = shipped_requests(mpath.read_text())

    sched = plan(design)
    rows = []
    for r in sched:
        d = camp / f"r{r['index']:02d}_rep{r['rep']}_{r['segment']}_{r['method']}"
        man = json.loads((d / "manifest.json").read_text())
        if man["campaign_design_hash"] != dh or man["smoke"]:
            raise SystemExit(f"run not from the frozen campaign: {d.name}")
        rows.append(run_metrics(d, shipped))
    df = pd.DataFrame(rows)

    primary = analyse(df, CO_PRIMARY, B, seed)
    adj = holm({(x["endpoint"], x["comparison"]): x["p_boot"] for x in primary})
    for x in primary:
        x["p_holm"] = adj[(x["endpoint"], x["comparison"])]
        x["holm_reject_0.05"] = x["p_holm"] < 0.05
    secondary = analyse(df, SECONDARY, B, seed)

    out.mkdir(parents=True)
    df.to_csv(out / "runs.csv", index=False)
    means = df.groupby(["segment", "method"])[list(CO_PRIMARY) + list(SECONDARY)].mean()
    means.to_csv(out / "means_by_segment_method.csv")
    res = dict(campaign_design_hash=dh, n_runs=len(df), bootstrap=dict(B=B, seed=seed),
               sign="difference = dynapm-v2 minus comparator; negative = lower for dynapm-v2",
               p_value="two-sided bootstrap p from the same distribution, floored at 1/B; Holm over 4 tests",
               shipped_requests=shipped, co_primary=primary, secondary=secondary,
               source={"analysis_script_sha256": sha(__file__)})
    (out / "analysis.json").write_text(json.dumps(res, indent=1, default=float))
    for x in primary:
        print(f"{x['endpoint']:22s} {x['comparison']:26s} est {x['estimate']:+.4f} "
              f"[{x['ci_lo']:+.4f}, {x['ci_hi']:+.4f}] p_boot {x['p_boot']:.4f} p_holm {x['p_holm']:.4f}")


if __name__ == "__main__":
    main()
