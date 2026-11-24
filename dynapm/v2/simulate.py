"""Array-based replay of refresh policies under causal-timeline-v3.

Semantics mirror `dynapm.eval.replay.iter_verified_snapshots` and the policies in
`dynapm.methods.baselines_v2`: refreshes happen only at streaming observations,
the periodic grid is anchored at bootstrap_end and coalesces missed ticks, a
commit at time t precedes a read at t, and reads return the stored profile.
`tests/test_v2_equivalence.py` checks exact agreement with the engine.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from dynapm.core.temporal import PeriodicGrid, MIN_OBSERVATIONS
from dynapm.v2.arrays import InstanceArrays, RESOURCES, DAY

FIELDS = ("cpu_class", "memory_class", "cpu_p95", "mem_p95")


def window_profile(arr: InstanceArrays, end: int, slots: int, *, lo: int = 0) -> dict:
    """Content from finite values in (end-slots, end], not before slot `lo`."""
    out = {}
    for r in RESOURCES:
        v = arr.values[r][max(lo, end - slots + 1):end + 1]
        v = v[np.isfinite(v)]
        mean = float(v.mean()) if len(v) else math.nan
        out[r] = (mean, float(np.quantile(v, 0.95)) if len(v) else math.nan)
    return out


def to_fields(arr: InstanceArrays, content: dict) -> dict:
    """(mean, p95) per resource -> the four profile fields; class 'idle' if no data (engine rule)."""
    f = {}
    for r, name in (("cpu", "cpu_class"), ("mem", "memory_class")):
        mean = content[r][0]
        f[name] = "idle" if not np.isfinite(mean) else arr.class_of(r, mean)
    f["cpu_p95"], f["mem_p95"] = float(content["cpu"][1]), float(content["mem"][1])
    return f


def eligible(arr: InstanceArrays, s: int) -> bool:
    return arr.paired_count24[s] >= MIN_OBSERVATIONS and arr.hist96["cpu"][s] and arr.hist96["mem"][s]


def periodic_commit_slots(arr: InstanceArrays, period_hours: float):
    grid = PeriodicGrid(arr.time(arr.stream_first), period_hours)
    out = []
    for s in arr.stream_obs:
        nominal = grid.pop_due(arr.time(s), eligible(arr, s))
        if nominal is not None:
            out.append((int(s), nominal))
    return out, grid.nominal_ticks_due


def full_rewrite_commit_slots(arr: InstanceArrays):
    return [(int(s), None) for s in arr.stream_obs if arr.paired_count24[s] >= MIN_OBSERVATIONS], 0


def _changed(old, new) -> bool:
    if isinstance(old, float) and isinstance(new, float) and math.isnan(old) and math.isnan(new):
        return False
    return old != new


@dataclass
class Replay:
    fields_at_reads: list
    commits: list
    changes: dict
    nominal_ticks_due: int


def replay(arr: InstanceArrays, init_fields: dict, commit_slots, content_fn, nominal_ticks_due=0) -> Replay:
    """Commit `content_fn(s)` at each commit slot; read at every verified read slot."""
    profile = dict(init_fields)
    changes = {f: 0 for f in FIELDS}
    commits, timeline = [], []
    for s, nominal in commit_slots:
        new = content_fn(s)
        for f in FIELDS:
            changes[f] += _changed(profile[f], new[f])
        profile = dict(new)
        commits.append((s, nominal))
        timeline.append((s, profile))
    reads, i, current = [], 0, dict(init_fields)
    for r in arr.reads:
        while i < len(timeline) and timeline[i][0] <= r:
            current = timeline[i][1]; i += 1
        reads.append(current)
    return Replay(reads, commits, changes, nominal_ticks_due)


def score(arr: InstanceArrays, rep: Replay) -> dict:
    g = arr.truth_rows
    p = pd.DataFrame(rep.fields_at_reads, index=g.index)
    ok_c = (p["cpu_class"].to_numpy() == g["cpu_class"].to_numpy())
    ok_m = (p["memory_class"].to_numpy() == g["memory_class"].to_numpy())
    ae_c = np.abs(p["cpu_p95"].to_numpy(float) - g["p95_cpu_next_24h"].to_numpy(float))
    ae_m = np.abs(p["mem_p95"].to_numpy(float) - g["p95_mem_next_24h"].to_numpy(float))
    out = dict(cpu_class_accuracy=float(ok_c.mean()), memory_class_accuracy=float(ok_m.mean()),
               cpu_p95_mae=float(ae_c.mean()), mem_p95_mae=float(ae_m.mean()),
               n_eval_points_verified=int(len(g)), n_refresh_events=len(rep.commits),
               n_field_value_changes=int(sum(rep.changes.values())),
               nominal_periodic_ticks_due=rep.nominal_ticks_due)
    out.update({f"n_{f}_value_changes": v for f, v in rep.changes.items()})
    return out


# ---------------------------------------------------------------- observation-window baselines
def baseline(arr: InstanceArrays, method: str) -> Replay:
    fixed = lambda content: to_fields(arr, content)
    if method == "static":
        boot_end = arr.stream_first - 1
        init = window_profile(arr, arr.boot_last, arr.boot_last + 1)   # whole bootstrap
        return replay(arr, fixed(init), [], None)
    if method == "static_24h":
        return replay(arr, fixed(window_profile(arr, arr.boot_last, DAY)), [], None)
    content = lambda s: fixed(window_profile(arr, s, DAY))   # exact window values, as the engine
    if method.startswith("pw_"):
        hours = float(method[3:-1])
        init = window_profile(arr, arr.boot_last, int(hours * 12))
        slots, due = periodic_commit_slots(arr, hours)
        return replay(arr, fixed(init), slots, content, due)
    if method == "full_rewrite":
        slots, due = full_rewrite_commit_slots(arr)
        return replay(arr, fixed(window_profile(arr, arr.boot_last, DAY)), slots, content, due)
    raise ValueError(method)
