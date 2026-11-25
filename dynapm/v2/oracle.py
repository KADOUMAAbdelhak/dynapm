"""Descriptive ex-post oracle over candidate replays (Amendment 2; replaces policy.oracle_scores).

At each verified read and for each field, the oracle takes the best value that any
candidate *alone* (`policy.single_replay`) shows at that read: class correct if any
candidate's class is correct, p95 error = the smallest candidate error. It therefore uses
exactly the profiles the `only:<candidate>` methods serve, including the initial
profile before the first commit and the persistence fallback where a candidate is
unavailable, and it is never worse than any single candidate on any instance.
Unattainable upper bound; never feeds any decision.
"""
from __future__ import annotations

import numpy as np

from dynapm.v2 import policy as P


def oracle_scores(pr, forecasts: dict) -> dict:
    g = pr.arr.truth_rows
    reps = [P.single_replay(pr, f).fields_at_reads for f in forecasts.values()]
    if not reps:
        raise ValueError("no candidates")
    out = {}
    for fld, tcol, key in (("cpu_class", "cpu_class", "cpu_class_accuracy"),
                           ("memory_class", "memory_class", "memory_class_accuracy")):
        truth = g[tcol].to_numpy()
        ok = np.array([[r[i][fld] == truth[i] for i in range(len(truth))] for r in reps])
        out[key] = float(ok.any(axis=0).mean())
    for fld, tcol, key in (("cpu_p95", "p95_cpu_next_24h", "cpu_p95_mae"),
                           ("mem_p95", "p95_mem_next_24h", "mem_p95_mae")):
        truth = g[tcol].to_numpy(float)
        ae = np.array([[abs(float(r[i][fld]) - truth[i]) for i in range(len(truth))] for r in reps])
        out[key] = float(ae.min(axis=0).mean())
    return out
