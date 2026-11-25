"""Pre-declared selection of the live workload segments (LIVE_DESIGN_v2 section 5).

Sources: the 18 Materna development VMs (frozen design) and the Google cell e instances.
Confirmatory Materna instances and cell g are never read. Selection uses only bootstrap CPU
volatility and (for the regime-shift segment) daily mean CPU; no method output is used.
Output: results/live/segments/<tag>/ (segments.json with the CPU utilisation series u in %,
pool.csv, manifest.json).
"""
from __future__ import annotations

import argparse, hashlib, json, subprocess, sys, time, warnings
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
DAY, WARM, MEAS = 288, 7 * 288, 5 * 288


def _summ(a, src, scale):
    cpu = a.values["cpu"] * scale
    boot = a.extra["bootstrap"]["CPU usage [%]"].to_numpy(float) * scale
    return dict(source=src, key="|".join(a.key), vol=float(np.nanstd(boot)), stream_first=int(a.stream_first), cpu=cpu)


def _materna(key):
    from dynapm.eval.replay import prepare_vm_inputs
    from dynapm.v2.arrays import build_arrays
    return _summ(build_arrays(prepare_vm_inputs(key[0], key[1], repo_root=REPO, with_predictors=False,
                                                with_residuals=False), key), "materna-dev", 1.0)


def _google(job):
    canonical, entity, slim = job
    from dynapm.v2 import google_inputs as G
    return _summ(G.arrays(canonical, "e", entity, slim), "google-e", 100.0)


def window(cpu, start):
    w = cpu[start:start + WARM + MEAS] if start >= 0 else np.array([])
    if len(w) != WARM + MEAS or np.isfinite(w).mean() < 0.95:
        return None
    u = pd.Series(w).interpolate(limit_direction="both").clip(0, 100).to_numpy()
    return u


def regime(cpu):
    """Largest |change| in daily mean CPU between consecutive days whose window fits."""
    nd = len(cpu) // DAY
    m = np.full(nd, np.nan)
    for d in range(nd):
        x = cpu[d * DAY:(d + 1) * DAY]
        if np.isfinite(x).mean() >= 0.9:
            m[d] = np.nanmean(x)
    best = None
    for d in range(1, nd):
        if np.isnan(m[d]) or np.isnan(m[d - 1]):
            continue
        start = (d - 8) * DAY
        if window(cpu, start) is None:
            continue
        delta = abs(m[d] - m[d - 1])
        if best is None or delta > best[0]:
            best = (delta, d, start)
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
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
    vols = np.array([p["vol"] for p in el])
    q1, q2 = np.quantile(vols, [1 / 3, 2 / 3])
    for p in el:
        p["tier"] = "low" if p["vol"] <= q1 else "medium" if p["vol"] <= q2 else "high"
    chosen = []
    for tier in ("low", "medium", "high"):
        g = [p for p in el if p["tier"] == tier]
        med = float(np.median([p["vol"] for p in g]))
        p = min(g, key=lambda p: (abs(p["vol"] - med), p["source"], p["key"]))
        chosen.append(dict(role=f"tier-{tier}", tier_median_vol=med, start=p["tier_start"], p=p))
    taken = {c["p"]["key"] for c in chosen}
    reg = []
    for p in pool:
        if p["key"] in taken:
            continue
        r = regime(p["cpu"])
        if r is not None:
            reg.append((r[0], p["source"], p["key"], r, p))
    reg.sort(key=lambda x: (-x[0], x[1], x[2]))
    delta, _, _, (d0, dday, rstart), rp = reg[0]
    chosen.append(dict(role="regime-shift", shift_abs_daily_mean=float(delta), shift_day=int(dday), start=rstart, p=rp))
    taken.add(rp["key"])
    allmed = float(np.median(vols))
    cp = min((p for p in el if p["key"] not in taken), key=lambda p: (abs(p["vol"] - allmed), p["source"], p["key"]))
    chosen.append(dict(role="calibration", pooled_median_vol=allmed, start=cp["tier_start"], p=cp))
    segs = []
    for c in chosen:
        p = c.pop("p"); u = window(p["cpu"], c["start"])
        segs.append(dict(c, source=p["source"], key=p["key"], vol=p["vol"], tier=p.get("tier"),
                         warmup_u=np.round(u[:WARM], 4).tolist(), measured_u=np.round(u[WARM:], 4).tolist(),
                         window_finite_frac=float(np.isfinite(p["cpu"][c["start"]:c["start"] + WARM + MEAS]).mean())))
    (out / "segments.json").write_text(json.dumps(dict(q1=float(q1), q2=float(q2), n_pool=len(pool), n_eligible=len(el),
                                                       segments=segs)))
    pd.DataFrame([{k: v for k, v in p.items() if k != "cpu"} for p in pool]).to_csv(out / "pool.csv", index=False)
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (out / "manifest.json").write_text(json.dumps(dict(
        frozen_design_hash=st["hash"], source_commit=head, source_dirty=st["dirty"], wall_s=time.time() - t0,
        segments_sha256=hashlib.sha256((out / "segments.json").read_bytes()).hexdigest(),
        rule="LIVE_DESIGN_v2 section 5 (operational details fixed 25 Nov 2026)"), indent=1))
    for s in segs:
        print(s["role"], s["source"], s["key"], "vol", round(s["vol"], 3), "mean u", round(np.mean(s["measured_u"]), 2))


if __name__ == "__main__":
    main()
