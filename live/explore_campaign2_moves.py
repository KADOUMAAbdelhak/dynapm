"""EXPLORATORY (not pre-declared; author request 30 Nov 2026, after the campaign 2 analysis): do placement moves
account for the SLO-violation excess of the adaptive methods over Static AppD in campaign 2?

Rule fixed before any output (commit precedes the run):
  * SLO windows as the frozen analysis: 60 s from the run's t0 (requests.csv offset_s // 60), p95 <= 0.5 s,
    failures infinite; analysed windows 3-25 (0-based 2-24, the pre-declared late-window secondary).
  * A move occupies [wall - ready_s, wall] (maintainer "move" and "move_revert" events, seconds from t0).
    A window is move-affected if it overlaps [move start, move end + TAIL], TAIL = 30 s (sensitivity 0 s, 60 s).
  * A window has a resize if an in-place resize event (wall) falls inside it.
Outputs (descriptive; intervals are segment-level bootstrap, B 10,000, seed 20251022, no tests adjusted):
  1. per method: violation rate in move-affected and in move-free windows, and the share of violating windows
     that are move-affected;
  2. paired DynAPM-v2 minus comparator violation rate restricted to windows that are move-free in BOTH runs of
     the pair (same segment, repetition, window index);
  3. logistic regression violated ~ method + move_affected + resize, cluster-robust by segment;
  4. per service: violation rate of windows affected by a move of that service.

  python live/explore_campaign2_moves.py --campaign results/live/campaign2/main --out results/live/campaign2/analysis/v1-explore-moves
"""
from __future__ import annotations

import argparse, hashlib, json, sys
from pathlib import Path

import numpy as np
import pandas as pd
import statsmodels.formula.api as smf

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
from live.calibrate import slo_windows                                      # noqa: E402

FIRST, LAST, WIN = 2, 24, 60.0
TAILS = (30.0, 0.0, 60.0)
B, SEED = 10_000, 20251022
TARGET, COMPS = "dynapm-v2", ("static-appd", "pw-6h")


def windows_of(d: Path, tail: float) -> pd.DataFrame:
    man = json.loads((d / "manifest.json").read_text())
    run = json.loads((d / "run.json").read_text())
    t0 = run["t0"]
    ev = [json.loads(l) for l in (d / "maintainer.jsonl").read_text().splitlines() if l.strip()]
    moves = [(e["wall"] - e["ready_s"] - t0, e["wall"] - t0, e["service"]) for e in ev if e["event"] in ("move", "move_revert")]
    resizes = [e["wall"] - t0 for e in ev if e["event"] == "resize"]
    rows = []
    for w in slo_windows(d / "requests.csv")["windows"]:
        k = w["window"]
        if not FIRST <= k <= LAST:
            continue
        a, b = k * WIN, (k + 1) * WIN
        hit = sorted({s for (s0, s1, s) in moves if s0 < b and s1 + tail > a})
        rows.append(dict(name=d.name, segment=man["run"]["segment"], rep=man["run"]["rep"], method=man["run"]["method"],
                         window=k, violated=int(not w["ok"]), move_affected=int(bool(hit)), moved_services=",".join(hit),
                         resize=int(any(a <= t < b for t in resizes))))
    return pd.DataFrame(rows)


def seg_boot(per_seg: pd.Series) -> tuple:
    rng = np.random.default_rng(SEED)
    v = per_seg.to_numpy()
    bs = v[rng.integers(0, len(v), size=(B, len(v)))].mean(axis=1)
    return float(v.mean()), float(np.percentile(bs, 2.5)), float(np.percentile(bs, 97.5))


def summarise(df: pd.DataFrame) -> dict:
    out = {}
    out["by_method"] = []
    for m, g in df.groupby("method"):
        aff, free = g[g.move_affected == 1], g[g.move_affected == 0]
        out["by_method"].append(dict(method=m, windows=len(g), affected_windows=len(aff),
                                     violation_rate_affected=float(aff.violated.mean()) if len(aff) else None,
                                     violation_rate_free=float(free.violated.mean()) if len(free) else None,
                                     violation_rate_all=float(g.violated.mean()),
                                     share_violations_in_affected=float(aff.violated.sum() / max(1, g.violated.sum()))))
    key = ["segment", "rep", "window"]
    piv = df.pivot_table(index=key, columns="method", values=["violated", "move_affected"], aggfunc="first")
    out["paired_move_free"] = []
    for c in COMPS:
        ok = (piv[("move_affected", TARGET)] == 0) & (piv[("move_affected", c)] == 0)
        sub = piv[ok]
        diff = (sub[("violated", TARGET)] - sub[("violated", c)]).rename("d").reset_index()
        est, lo, hi = seg_boot(diff.groupby("segment")["d"].mean())
        allw = (piv[("violated", TARGET)] - piv[("violated", c)]).rename("d").reset_index()
        e_all, lo_all, hi_all = seg_boot(allw.groupby("segment")["d"].mean())
        out["paired_move_free"].append(dict(comparison=f"{TARGET} - {c}", n_window_pairs=int(ok.sum()),
                                            n_segments=int(diff.segment.nunique()),
                                            diff_move_free=est, ci=[lo, hi], diff_all_windows=e_all, ci_all=[lo_all, hi_all]))
    d2 = df.copy(); d2["method"] = pd.Categorical(d2.method, categories=["static-appd", "pw-6h", "dynapm-v2"])
    fit = smf.logit("violated ~ C(method) + move_affected + resize", data=d2).fit(
        disp=0, cov_type="cluster", cov_kwds={"groups": pd.factorize(d2.segment)[0]})
    fit0 = smf.logit("violated ~ C(method)", data=d2).fit(
        disp=0, cov_type="cluster", cov_kwds={"groups": pd.factorize(d2.segment)[0]})
    out["logit"] = {name: dict(adjusted=dict(coef=float(fit.params[k]), ci=[float(x) for x in fit.conf_int().loc[k]], p=float(fit.pvalues[k]))
                               if k in fit.params else None,
                               unadjusted=dict(coef=float(fit0.params[k]), ci=[float(x) for x in fit0.conf_int().loc[k]], p=float(fit0.pvalues[k]))
                               if k in fit0.params else None)
                    for name, k in (("dynapm-v2 vs static", "C(method)[T.dynapm-v2]"), ("pw-6h vs static", "C(method)[T.pw-6h]"),
                                    ("move_affected", "move_affected"), ("resize", "resize"))}
    svc = {}
    for _, r in df[df.move_affected == 1].iterrows():
        for s in r.moved_services.split(","):
            svc.setdefault(s, []).append(r.violated)
    out["by_service"] = sorted([dict(service=s, affected_windows=len(v), violation_rate=float(np.mean(v))) for s, v in svc.items()],
                               key=lambda x: -x["violation_rate"])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--campaign", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out = Path(a.out)
    if out.exists():
        raise SystemExit(f"{out} exists (never overwritten)")
    dirs = sorted(p for p in Path(a.campaign).iterdir() if p.is_dir() and (p / "manifest.json").exists())
    if len(dirs) != 72:
        raise SystemExit(f"expected 72 runs, found {len(dirs)}")
    res = dict(label="EXPLORATORY, not pre-declared", rule=__doc__.split("Outputs")[0].strip(),
               script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), tails={})
    out.mkdir(parents=True)
    for tail in TAILS:
        df = pd.concat([windows_of(d, tail) for d in dirs], ignore_index=True)
        df.to_csv(out / f"windows_tail{int(tail)}.csv", index=False)
        res["tails"][str(int(tail))] = summarise(df)
    (out / "explore.json").write_text(json.dumps(res, indent=1, default=float))
    print(json.dumps(res["tails"]["30"], indent=1, default=float))


if __name__ == "__main__":
    main()
