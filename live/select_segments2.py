"""Campaign 2 segments (LIVE_DESIGN_v2 section 12): the pre-declared section 5 rule extended to k instances per
volatility tier and r regime shifts, nested in campaign 1's selection.

Same pool, eligibility, volatility, tertiles, windows, regime-shift statistic and tie-breaks as
live/select_segments.py (functions imported unchanged). Order of the rule:
  1. campaign 1 picks, exactly as before: per tier the instance closest to the tier's median volatility;
     the largest regime shift among the rest; the calibration instance (closest to the pooled median
     among the rest). These are checked against results/live/segments/v1.
  2. extension: per tier, the next k-1 instances closest to the tier median (excluding every instance
     already chosen, including the calibration instance, which is never measured); then the next r-1
     largest regime shifts among instances not chosen.
Roles: tier-<t>-1 is campaign 1's tier-<t>; regime-shift-1 is campaign 1's regime-shift.
"""
from __future__ import annotations

import argparse, hashlib, json, subprocess, sys, time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from live.select_segments import MEAS, WARM, _google, _materna, regime, window      # noqa: E402


def choose(el, pool, k, r):
    """el: eligible pool (with tier), pool: everything. Returns the chosen list (role, start, p, extra)."""
    vols = np.array([p["vol"] for p in el])
    by_tier = {}
    for tier in ("low", "medium", "high"):
        g = [p for p in el if p["tier"] == tier]
        med = float(np.median([p["vol"] for p in g]))
        by_tier[tier] = (med, sorted(g, key=lambda p: (abs(p["vol"] - med), p["source"], p["key"])))
    chosen = [dict(role=f"tier-{t}-1", tier_median_vol=by_tier[t][0], start=by_tier[t][1][0]["tier_start"], p=by_tier[t][1][0])
              for t in ("low", "medium", "high")]
    taken = {c["p"]["key"] for c in chosen}

    def regimes(excl):
        out = []
        for p in pool:
            if p["key"] in excl:
                continue
            x = regime(p["cpu"])
            if x is not None:
                out.append((x[0], p["source"], p["key"], x, p))
        return sorted(out, key=lambda x: (-x[0], x[1], x[2]))

    reg1 = regimes(taken)
    delta, _, _, (_, dday, rstart), rp = reg1[0]
    chosen.append(dict(role="regime-shift-1", shift_abs_daily_mean=float(delta), shift_day=int(dday), start=rstart, p=rp))
    taken.add(rp["key"])
    allmed = float(np.median(vols))
    cp = min((p for p in el if p["key"] not in taken), key=lambda p: (abs(p["vol"] - allmed), p["source"], p["key"]))
    cal = dict(role="calibration", pooled_median_vol=allmed, start=cp["tier_start"], p=cp)
    taken.add(cp["key"])
    for t in ("low", "medium", "high"):
        med, ranked = by_tier[t]
        extra = [p for p in ranked if p["key"] not in taken][:k - 1]
        for i, p in enumerate(extra, 2):
            chosen.append(dict(role=f"tier-{t}-{i}", tier_median_vol=med, start=p["tier_start"], p=p))
            taken.add(p["key"])
    for i, (delta, _, _, (_, dday, rstart), rp) in enumerate(regimes(taken)[:r - 1], 2):
        chosen.append(dict(role=f"regime-shift-{i}", shift_abs_daily_mean=float(delta), shift_day=int(dday), start=rstart, p=rp))
        taken.add(rp["key"])
    return chosen + [cal]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--k", type=int, default=3)
    ap.add_argument("--r", type=int, default=3)
    ap.add_argument("--campaign1", default="results/live/segments/v1/segments.json")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()
    from dynapm.scripts.task47_v2_confirmatory import verify_freeze, _keys
    st = verify_freeze(require_clean=True)
    out = REPO / "results/live/segments" / args.tag
    out.mkdir(parents=True, exist_ok=False)
    t0 = time.time()
    from dynapm.v2 import google_inputs as G
    bound = G.stage(REPO, "e")
    slim = {"design": bound["design"]}
    with ProcessPoolExecutor(args.workers) as ex:
        pool = list(ex.map(_materna, _keys(st["design"], "dev")))
        pool += list(ex.map(_google, ((c, e, slim) for e, c in G.entity_frames(bound)), chunksize=8))
    for p in pool:
        p["tier_start"] = p["stream_first"] - WARM
        p["eligible"] = window(p["cpu"], p["tier_start"]) is not None
    el = sorted([p for p in pool if p["eligible"]], key=lambda p: (p["source"], p["key"]))
    q1, q2 = np.quantile([p["vol"] for p in el], [1 / 3, 2 / 3])
    for p in el:
        p["tier"] = "low" if p["vol"] <= q1 else "medium" if p["vol"] <= q2 else "high"
    chosen = choose(el, pool, args.k, args.r)

    c1 = {s["role"]: s for s in json.loads((REPO / args.campaign1).read_text())["segments"]}
    link = {"tier-low-1": "tier-low", "tier-medium-1": "tier-medium", "tier-high-1": "tier-high",
            "regime-shift-1": "regime-shift", "calibration": "calibration"}
    segs = []
    for c in chosen:
        p = c.pop("p"); u = window(p["cpu"], c["start"])
        s = dict(c, source=p["source"], key=p["key"], vol=p["vol"], tier=p.get("tier"),
                 warmup_u=np.round(u[:WARM], 4).tolist(), measured_u=np.round(u[WARM:], 4).tolist(),
                 window_finite_frac=float(np.isfinite(p["cpu"][c["start"]:c["start"] + WARM + MEAS]).mean()))
        if c["role"] in link:
            o = c1[link[c["role"]]]
            if (o["key"], o["start"], o["measured_u"], o["warmup_u"]) != (s["key"], s["start"], s["measured_u"], s["warmup_u"]):
                raise SystemExit(f"nesting check failed for {c['role']}: campaign 1 has {o['key']}")
            s["campaign1_role"] = link[c["role"]]
        segs.append(s)
    if len({s["key"] for s in segs}) != len(segs):
        raise SystemExit("duplicate instance")
    (out / "segments.json").write_text(json.dumps(dict(q1=float(q1), q2=float(q2), n_pool=len(pool), n_eligible=len(el),
                                                       k=args.k, r=args.r, segments=segs)))
    pd.DataFrame([{k: v for k, v in p.items() if k != "cpu"} for p in pool]).to_csv(out / "pool.csv", index=False)
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (out / "manifest.json").write_text(json.dumps(dict(
        frozen_design_hash=st["hash"], source_commit=head, source_dirty=st["dirty"], wall_s=time.time() - t0,
        segments_sha256=hashlib.sha256((out / "segments.json").read_bytes()).hexdigest(),
        rule=f"LIVE_DESIGN_v2 section 5 rule extended (section 12): k={args.k} per tier, r={args.r} regime shifts, nested"), indent=1))
    for s in segs:
        print(s["role"], s["source"], s["key"], "vol", round(s["vol"], 3), "mean u", round(np.mean(s["measured_u"]), 2),
              s.get("campaign1_role", ""))


if __name__ == "__main__":
    main()
