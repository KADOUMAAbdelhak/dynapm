"""Per-service usage per compressed trace slot from Prometheus (cAdvisor), app containers only.

cAdvisor exposes, per pod, a pod-level cgroup series, the pause container and the app
container; only the app container is used (container "server", or "redis" for redis-cart),
so nothing is counted twice. cAdvisor stamps its own sample times and, for idle containers,
backs off up to ~7.5 s between samples (kubelet housekeeping 1 s), so a fixed `rate()` window
either misses idle containers or over-smooths busy ones. CPU is therefore computed from the
raw counter samples: the cumulative counter (corrected for resets) is linearly interpolated
at each slot boundary, and slot usage = increase / slot length. A series contributes only to
slots whose two boundaries lie within its sampled span; a slot is missing (NaN) only if no
series of the service covers it. Memory (working set, a gauge) is the last sample at or before
the slot end, within 10 s, summed over the service's live app containers.
"""
from __future__ import annotations

import json
from urllib.parse import urlencode
from urllib.request import urlopen

import numpy as np

APP = 'container=~"server|redis"'
CPU_Q = 'container_cpu_usage_seconds_total{namespace="ob",' + APP + '}'
MEM_Q = 'container_memory_working_set_bytes{namespace="ob",' + APP + '}'
CHUNK_S = 600.0
MEM_HOLD_S = 10.0


def service_of(pod: str) -> str:
    return pod.rsplit("-", 2)[0]


def _raw(prom, query, start, end):
    """Raw samples per series in (start, end], fetched as range vectors in chunks."""
    out = {}
    t = start
    while t < end:
        e = min(end, t + CHUNK_S)
        q = urlencode(dict(query=f"{query}[{int(np.ceil(e - t)) + 1}s]", time=f"{e:.3f}"))
        with urlopen(f"{prom}/api/v1/query?{q}", timeout=60) as r:
            res = json.load(r)["data"]["result"]
        for s in res:
            key = (s["metric"].get("pod", ""), s["metric"].get("id", s["metric"].get("container", "")))
            pts = out.setdefault(key, {})
            for ts, v in s["values"]:
                if t - 1 < float(ts) <= e:
                    pts[float(ts)] = float(v)
        t = e
    return {k: (np.array(sorted(v)), np.array([v[x] for x in sorted(v)])) for k, v in out.items() if v}


def cpu_slots(series, bounds):
    """series: {key: (ts, counter)}; bounds: slot boundary times (n+1). Returns {service: cores[n]}."""
    n = len(bounds) - 1
    acc = {}
    for (pod, _), (ts, c) in series.items():
        if len(ts) < 2:
            continue
        c = c.copy()
        drops = np.where(np.diff(c) < 0)[0]
        for i in drops:                                   # counter reset: continue from the last value
            c[i + 1:] += c[i]
        cum = np.interp(bounds, ts, c)
        inside = (bounds >= ts[0]) & (bounds <= ts[-1])
        ok = inside[:-1] & inside[1:]
        u = np.where(ok, np.diff(cum) / np.diff(bounds), np.nan)
        svc = service_of(pod)
        cur = acc.setdefault(svc, np.full(n, np.nan))
        acc[svc] = np.where(np.isnan(cur), u, np.where(np.isnan(u), cur, cur + u))
    return acc


def mem_slots(series, bounds):
    n = len(bounds) - 1
    acc = {}
    ends = bounds[1:]
    for (pod, _), (ts, v) in series.items():
        idx = np.searchsorted(ts, ends, side="right") - 1
        ok = (idx >= 0)
        val = np.where(ok, v[np.clip(idx, 0, None)], np.nan)
        stale = ~ok | (ends - ts[np.clip(idx, 0, None)] > MEM_HOLD_S)
        val = np.where(stale, np.nan, val)
        svc = service_of(pod)
        cur = acc.setdefault(svc, np.full(n, np.nan))
        acc[svc] = np.where(np.isnan(cur), val, np.where(np.isnan(val), cur, cur + val))
    return acc


def slot_usage(prom, t0, slot_s, from_slot, to_slot, services, cpu_scale, mem_scale):
    """{service: {"cpu": [...], "mem": [...]}} for slots [from_slot, to_slot), in live units."""
    bounds = t0 + np.arange(from_slot, to_slot + 1) * slot_s
    pad = 10.0
    cpu = cpu_slots(_raw(prom, CPU_Q, bounds[0] - pad, bounds[-1] + pad), bounds)
    mem = mem_slots(_raw(prom, MEM_Q, bounds[0] - pad, bounds[-1]), bounds)
    n = to_slot - from_slot
    nan = np.full(n, np.nan)
    return {s: {"cpu": (cpu.get(s, nan) * cpu_scale).tolist(), "mem": (mem.get(s, nan) * mem_scale).tolist()}
            for s in services}
