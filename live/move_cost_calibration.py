"""Move cost per service, calibrated from campaign-2 data (Phase 3b input; no new runs).

For each successful move of service s (live/explore_campaign2_move_causes.py phases), over the requests whose task
depends on s and that start in [move start, Ready + 45 s):
  excess request-seconds = sum over failed requests of FAIL_S (the client timeout, 5 s)
                         + sum over successful requests of max(0, latency - pre-move median latency of the same task)
  dependent rate          = dependent requests per second in the 30 s before the move
  K_s                     = excess request-seconds / dependent rate   (seconds x seconds; load cancels out)
A move of s is worth making when the expected latency gain per dependent request times the horizon exceeds K_s
(see DESIGN_v2_campaign3 section 3b). Reported per service: median and mean K over all moves and over isolated
moves (no other move starting within 5 s), with counts.

  python live/move_cost_calibration.py --out results/live/campaign2/analysis/v1-move-cost
"""
from __future__ import annotations

import argparse, json, sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live.explore_campaign2_move_causes import DEPENDS, runs  # noqa: E402

FAIL_S, PRE_S, POST_S = 5.0, 30.0, 45.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--runs", help="run directory (default: campaign 2 main)")
    ap.add_argument("--pattern", default="r*_rep*")
    a = ap.parse_args()
    out = Path(a.out); out.mkdir(parents=True, exist_ok=False)
    rows = []
    for name, run, ev, req in runs(a.runs, a.pattern):
        mv = [e for e in ev if e["event"] == "move" and e["ok"]]
        starts = [e["wall"] - e["ready_s"] - run["t0"] for e in mv]
        for e, t0 in zip(mv, starts):
            rel = req.start_s - t0
            dep = req[req.task.map(lambda t: e["service"] in DEPENDS[t])]
            r = rel[dep.index]
            pre = dep[(r >= -PRE_S) & (r < 0)]
            win = dep[(r >= 0) & (r < e["ready_s"] + POST_S)]
            if len(pre) == 0:
                continue
            base = pre[pre.kind == "ok"].groupby("task").lat.median()
            ok = win[win.kind == "ok"]
            extra = (ok.lat - ok.task.map(base).fillna(ok.lat)).clip(lower=0).sum()
            excess = FAIL_S * int((win.kind != "ok").sum()) + float(extra)
            rate = len(pre) / PRE_S
            rows.append(dict(run=name, method=name.split("_")[-1], service=e["service"], direction=f"{e['frm']}->{e['to']}",
                             ready_s=e["ready_s"], isolated=sum(abs(s - t0) < 5 for s in starts) == 1,
                             dep_rate=rate, failed=int((win.kind != "ok").sum()), extra_latency_s=float(extra),
                             excess_req_s=excess, K=excess / rate))
    d = pd.DataFrame(rows); d.to_csv(out / "moves.csv", index=False)
    s = d.groupby("service").K.agg(n="size", median="median", mean="mean")
    si = d[d.isolated].groupby("service").K.agg(n_isolated="size", median_isolated="median", mean_isolated="mean")
    t = s.join(si).join(d.groupby("service").ready_s.median().rename("ready_s_median"))
    t.to_csv(out / "K_by_service.csv")
    (out / "summary.json").write_text(json.dumps(dict(fail_s=FAIL_S, pre_s=PRE_S, post_s=POST_S, n_moves=len(d),
                                                      n_isolated=int(d.isolated.sum())), indent=1))
    print(t.round(2).to_string())


if __name__ == "__main__":
    main()
