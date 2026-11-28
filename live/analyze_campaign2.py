"""Campaign 2 analysis (LIVE_DESIGN_v2 section 12), pre-declared before any campaign 2 run.

Same as the campaign 1 analysis (live/analyze_campaign.py): co-primary SLO-violation rate and reserved core-hours;
DynAPM-v2 minus Static AppD and minus PW-6h, paired per (segment, repetition); estimate = mean over segments of the
per-segment mean difference; segment-level bootstrap (segments, then repetitions), 95% percentile interval,
B 10,000, seed 20251022; two-sided bootstrap p, Holm over 2 endpoints x 2 comparisons; mixed model secondary.
Changes, all pre-declared:
  * reserved core-hours use the campaign 2 request timeline (a move with template resources starts the new pod
    at the patched values; live/calibrate2.request_steps2);
  * added secondary: SLO-violation rate over windows 3-25 (0-based window indices 2-24), excluding the windows of
    the first two refreshes, which are common to all methods;
  * reported beside the bootstrap p: the exact segment-level sign-flip test (2^12 patterns; minimum p 2/4096) and
    the mixed-model p;
  * p99 latency: median over runs of the per-run p99, share of runs whose p99 is a failure, request failure share;
  * placement: services on the cloud tier per refresh, moves after the second refresh, per method.

  python live/analyze_campaign2.py --campaign results/live/campaign2/main --out results/live/campaign2/analysis/v1
"""
from __future__ import annotations

import argparse, json, sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
import live.analyze_campaign as A                                           # noqa: E402
from live.analyze_campaign_supp import sign_flip                            # noqa: E402
from live.calibrate2 import request_steps2                                  # noqa: E402
from live.campaign import canonical_hash, plan                              # noqa: E402

DESIGN = REPO / "configs/dynapm_v2_live_campaign2.json"
LATE_FIRST, LATE_LAST = 2, 24


def late_slo(run: dict) -> float:
    w = [x for x in run["windows"] if LATE_FIRST <= x["window"] <= LATE_LAST]
    return 1.0 - float(np.mean([x["ok"] for x in w]))


def placement_metrics(d: Path) -> dict:
    ev = [json.loads(l) for l in (d / "maintainer.jsonl").read_text().splitlines() if l.strip()]
    pl = [e for e in ev if e["event"] == "placement"]
    mv = [e for e in ev if e["event"] == "move"]
    return dict(want_cloud_mean=float(np.mean([sum(v == "cloud" for v in e["want"].values()) for e in pl])) if pl else np.nan,
                moves_after_second_refresh=sum(e["slot"] >= 144 for e in mv), failed_moves=sum(not e.get("ok") for e in mv),
                demand_total_median=float(np.median([e["demand_total"] for e in pl])) if pl else np.nan)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--campaign", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    design = json.loads(DESIGN.read_text())
    dh = canonical_hash(design)
    if dh != (REPO / "configs/dynapm_v2_live_campaign2.json.sha256").read_text().split()[0]:
        raise SystemExit("campaign 2 design hash mismatch")
    B, seed = 10_000, 20251022
    out = Path(a.out)
    if out.exists():
        raise SystemExit(f"{out} exists (never overwritten)")
    camp = Path(a.campaign)
    shipped = A.shipped_requests((REPO / "live/k8s" / design["application"]["manifest"]).read_text())
    A.request_steps = request_steps2          # campaign 2 timeline inside run_metrics (pre-declared above)
    rows = []
    for r in plan(design):
        d = camp / f"r{r['index']:02d}_rep{r['rep']}_{r['segment']}_{r['method']}"
        man = json.loads((d / "manifest.json").read_text())
        if man["campaign_design_hash"] != dh or man["smoke"]:
            raise SystemExit(f"run not from the frozen campaign 2: {d.name}")
        m = A.run_metrics(d, shipped)
        run = json.loads((d / "run.json").read_text())
        m["slo_violation_rate_w3_25"] = late_slo(run)
        p99 = m["p99_latency_s"]
        m["p99_failure_bound"] = p99 >= 1e8
        m.update(placement_metrics(d))
        rows.append(m)
    df = pd.DataFrame(rows)

    primary = A.analyse(df, A.CO_PRIMARY, B, seed)
    adj = A.holm({(x["endpoint"], x["comparison"]): x["p_boot"] for x in primary})
    for x in primary:
        x["p_holm"] = adj[(x["endpoint"], x["comparison"])]
        x["holm_reject_0.05"] = x["p_holm"] < 0.05
        comp = x["comparison"].split(" - ")[1]
        dd = A.paired(df, x["endpoint"], comp)
        x["p_signflip"], x["p_signflip_min"] = sign_flip(dd.groupby("segment")["diff"].mean().to_numpy())
    secondary = A.analyse(df, ("slo_violation_rate_w3_25",) + A.SECONDARY + ("moves_after_second_refresh", "want_cloud_mean"), B, seed)
    for x in secondary:
        comp = x["comparison"].split(" - ")[1]
        dd = A.paired(df, x["endpoint"], comp)
        x["p_signflip"], x["p_signflip_min"] = sign_flip(dd.groupby("segment")["diff"].mean().to_numpy())
    p99 = [dict(method=mth, median_p99_s=float(g.p99_latency_s.median()), share_runs_p99_failure=float(g.p99_failure_bound.mean()),
                request_failure_share=float(g.request_failure_rate.mean())) for mth, g in df.groupby("method")]

    out.mkdir(parents=True)
    df.to_csv(out / "runs.csv", index=False)
    res = dict(campaign_design_hash=dh, n_runs=len(df), bootstrap=dict(B=B, seed=seed),
               sign="difference = dynapm-v2 minus comparator; negative = lower for dynapm-v2",
               co_primary=primary, secondary=secondary, p99=p99, source={"analysis_script_sha256": A.sha(__file__)})
    (out / "analysis.json").write_text(json.dumps(res, indent=1, default=float))
    for x in primary:
        print(f"{x['endpoint']:22s} {x['comparison']:26s} est {x['estimate']:+.4f} [{x['ci_lo']:+.4f}, {x['ci_hi']:+.4f}] "
              f"p_boot {x['p_boot']:.4f} p_holm {x['p_holm']:.4f} p_signflip {x['p_signflip']:.4f}")


if __name__ == "__main__":
    main()
