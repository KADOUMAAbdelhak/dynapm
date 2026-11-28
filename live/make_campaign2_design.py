"""Write configs/dynapm_v2_live_campaign2.json (LIVE_DESIGN_v2 section 12) from the campaign 1 design.

  python live/make_campaign2_design.py --draft                 # h, edge_cpu, histories, hashes left empty
  python live/make_campaign2_design.py --calibration results/live/calibration/v3-campaign2
                                                               # fill them from the finished calibration
Freezing (the .sha256 sidecar) is a separate, explicit step after author approval.
"""
from __future__ import annotations

import argparse, copy, hashlib, json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
C1 = REPO / "configs/dynapm_v2_live_campaign.json"
OUT = REPO / "configs/dynapm_v2_live_campaign2.json"
SEGMENTS = "results/live/segments/v2-campaign2/segments.json"
CODE = ["configs/dynapm_v2_frozen_design.json", "live/calibrate.py", "live/calibrate2.py", "live/campaign.py",
        "live/campaign2.py", "live/edge_capacity.sh", "live/k8s/applicationprofile-crd.yaml", "live/k8s/kind-cloud-edge.yaml",
        "live/k8s/online-boutique-burstable.yaml", "live/k8s/online-boutique.yaml", "live/k8s/prometheus.yaml",
        "live/loadgen.py", "live/maintainer.py", "live/maintainer2.py", "live/netem.sh", "live/telemetry.py",
        "live/analyze_campaign.py", "live/analyze_campaign_supp.py", "live/analyze_campaign2.py",
        "results/live/calibration/v1/calibration.json", "results/live/calibration/v1/cal_usage/usage.json", SEGMENTS]


def sha(p):
    return hashlib.sha256((REPO / p).read_bytes()).hexdigest()


def build(cal_dir: str | None) -> dict:
    d = copy.deepcopy(json.loads(C1.read_text()))
    segs = json.loads((REPO / SEGMENTS).read_text())["segments"]
    cal = json.loads((REPO / cal_dir / "calibration.json").read_text()) if cal_dir else None
    measured = [s for s in segs if s["role"] != "calibration"]
    order = sorted(measured, key=lambda s: ({"tier-low": 0, "tier-medium": 1, "tier-high": 2, "regime-shift": 3}[s["role"].rsplit("-", 1)[0]],
                                            int(s["role"].rsplit("-", 1)[1])))
    hist = (cal or {}).get("histories", {})
    d.update(
        title="DynAPM v2 live Kubernetes campaign 2 (sensitivity-powered; emulated cloud-edge)",
        frozen_on=None, status="draft" if cal is None else "calibrated, not frozen",
        prose_design="LIVE_DESIGN_v2.md (local manuscript repo), section 12; sections 1-11 unchanged where not stated",
        relation_to_campaign1="reported alongside campaign 1 (design 56dd5655...), never in place of it; campaign 1 outputs untouched",
        decision="author 28 Nov 2026: 12 x 2, option A, CPU floor 10 m, edge budget 0.5 x median demand, nested segments, "
                 "added secondary windows 3-25",
    )
    d["segments"] = dict(file=SEGMENTS, rule="section 5 rule extended: 3 per volatility tier + 3 regime shifts, nested in "
                                            "campaign 1 (live/select_segments2.py); calibration segment as campaign 1",
                         measured=[dict(role=s["role"], key=f"{s['source']}|{s['key']}" if not s["key"].startswith(s["source"]) else s["key"],
                                        measured_slots=len(s["measured_u"]), campaign1_role=s.get("campaign1_role"),
                                        warmup_history=hist.get(s["role"], {}).get("path")) for s in order],
                         warmup="as campaign 1 (shipped Guaranteed manifest, cloud tier, no maintainer); campaign 1's four "
                                "histories reused for the nested segments")
    d["replication"] = dict(order=d["replication"]["order"], per_run_minutes=28, repetitions=2, runs=72)
    d["application"]["manifest"] = "online-boutique-burstable.yaml"
    d["sizing"] = dict(mode="burstable-fixed", headroom_h=(cal or {}).get("h"), cpu_min_m=10, cpu_max_m=2000, mem_min_mi=32,
                       mem_max_mi=1024,
                       request="clamp(ceil(h x profile p95)) rounded up to 10 m / 4 Mi (as campaign 1, CPU floor 10 m)",
                       limit="max(shipped limit, ceil(request x shipped limit/request ratio)), rounded up to 10 m / 4 Mi (option A)")
    eb = (cal or {}).get("edge_budget", {})
    d["placement"].update(edge_cpu=eb.get("edge_cpu"), edge_system_cpu_m=eb.get("system_cpu_m"),
                          edge_node_cpus=eb.get("edge_node_cpus"), edge_fill=0.9, need="request",
                          budget_rule="edge_cpu x edge_fill = 0.5 x median over refreshes of the total placement demand (sum of "
                                      "applied CPU requests) in the chosen-h calibration run; edge_cpu rounded up to 0.01",
                          move="patch Deployment nodeSelector and template resources (applied requests/limits); wait for rollout "
                               "(120 s); re-apply sizing; a move whose pod is not Ready in 120 s is reverted to the previous tier",
                          node_capacity="edge node allocatable CPU = Docker CPU limit = edge_cpu + CPU requests of the system pods on it",
                          rule="greedy by fixed priority; service to edge while the sum of its applied CPU requests fits edge_cpu x edge_fill; else cloud")
    d["testbed"]["edge_limits"] = ("docker update --cpus <edge_cpu>; kubelet --system-reserved cpu = capacity - edge_cpu "
                                   "(live/edge_capacity.sh); memory as campaign 1")
    d["calibration"] = dict(r_max_from="results/live/calibration/v1 (40 req/s, kept)",
                            h_rule="smallest h in {1.1, 1.2, 1.3, 1.5} with >= 95% windows meeting the SLO under option A sizing, edge unconstrained",
                            floor_check="share of reserved CPU core-hours at the 10 m floor <= 0.30 in the chosen-h run",
                            edge_check=">= 3 services on the cloud tier at the end, >= 1 move at slot >= 144, no failed move, >= 95% windows (oracle, chosen h, edge_cpu)",
                            results=cal_dir, outcome=None if cal is None else {k: cal.get(k) for k in ("h", "headroom_runs", "floor_check", "edge_budget", "edge_check", "edge_check_deviation")})
    d["endpoints"]["secondary"] = ["SLO-violation rate over windows 3-25 (0-based indices 2-24; added, pre-declared)"] + \
        [x if x != "p95/p99 latency" else "p95 latency; p99 as median over runs, share of runs with a failure p99, request failure share"
         for x in d["endpoints"]["secondary"]] + ["placement: services on the cloud tier per refresh, moves after the second refresh"]
    d["analysis"].update(script="live/analyze_campaign2.py",
                         also_reported="exact segment-level sign-flip test (2^12 patterns, minimum p 2/4096) and mixed-model p beside the bootstrap p",
                         corpus_note="12 segments (3 tasks each of one Google job in tier-high and regime-shift); reported per segment and "
                                     "pooled; not generalised beyond this emulated testbed")
    d["integrity"]["run_manifest"] = "as campaign 1; output tree results/live/campaign2/"
    d["hashes"] = {}
    for p in CODE + ([f"{cal_dir}/calibration.json"] if cal else []) + [h["path"] for h in hist.values()]:
        d["hashes"][p] = sha(p)
    return d


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--draft", action="store_true")
    g.add_argument("--calibration")
    a = ap.parse_args()
    if (REPO / "configs/dynapm_v2_live_campaign2.json.sha256").exists():
        raise SystemExit("campaign 2 design is frozen; not rewritten")
    OUT.write_text(json.dumps(build(None if a.draft else a.calibration), indent=1) + "\n")
    print("wrote", OUT)


if __name__ == "__main__":
    main()
