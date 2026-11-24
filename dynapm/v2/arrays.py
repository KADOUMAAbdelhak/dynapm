"""Per-instance slot arrays on the five-minute nominal grid.

Every quantity here is indexed by a nominal slot s. "Trailing" statistics at s
use slots (s-W, s] only, so they are known at time s. "Forward" truth at s uses
(s, s+288] and may only be read once s+288 has elapsed; access goes through
`InstanceArrays.truth_available(origin, now)`.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from dynapm.core.discretization import classify_value
from dynapm.core.temporal import SAMPLE_STEP, nominal_grid, MIN_OBSERVATIONS, FEATURE_HISTORY_SLOTS

CPU_T = "CPU usage [%]"
MEM_T = "Memory usage [%]"
RESOURCES = ("cpu", "mem")
DAY = 288
CLASSES = ("idle", "low", "medium", "high", "burst")
CLASS_INDEX = {c: i for i, c in enumerate(CLASSES)}


def rolling_stats(values: np.ndarray, window: int) -> dict:
    """Trailing mean, p95 (linear), max, std and finite count over (s-window, s]."""
    s = pd.Series(values)
    r = s.rolling(window, min_periods=1)
    return dict(mean=r.mean().to_numpy(), p95=r.quantile(0.95, interpolation="linear").to_numpy(),
                max=r.max().to_numpy(), std=r.std(ddof=0).to_numpy(), count=r.count().to_numpy())


@dataclass
class InstanceArrays:
    key: tuple
    grid: pd.DatetimeIndex
    values: dict                 # resource -> raw values on grid (NaN = missing)
    paired: np.ndarray           # both resources finite at slot
    trail24: dict                # resource -> stats over own finite values (content rule)
    trail6: dict
    truth24: dict                # resource -> stats over paired-finite values (truth rule)
    paired_count24: np.ndarray
    hist96: dict                 # resource -> last 96 slots all finite
    thresholds: dict             # resource -> frozen bootstrap thresholds
    boot_last: int               # slot of last bootstrap observation
    stream_first: int            # slot of first streaming observation (= bootstrap_end)
    stream_obs: np.ndarray       # slots of streaming observations (paired observed)
    reads: np.ndarray            # slots of verified hourly reads
    truth_rows: pd.DataFrame     # canonical ground truth at reads (from the engine prep)
    extra: dict = field(default_factory=dict)

    def slot(self, ts) -> int:
        return int((pd.Timestamp(ts) - self.grid[0]) // SAMPLE_STEP)

    def time(self, s: int) -> pd.Timestamp:
        return self.grid[0] + int(s) * SAMPLE_STEP

    def truth_available(self, origin: int, now: int) -> bool:
        """A forecast made at `origin` may be scored only after (origin, origin+24h] elapsed."""
        return origin + DAY <= now and origin + DAY < len(self.grid) and \
            self.truth24["cpu"]["count"][origin + DAY] >= MIN_OBSERVATIONS

    def truth(self, origin: int, now: int, resource: str):
        if not self.truth_available(origin, now):
            raise ValueError("truth horizon has not elapsed")
        t = self.truth24[resource]
        return t["mean"][origin + DAY], t["p95"][origin + DAY]

    def class_of(self, resource: str, mean: float) -> str:
        return classify_value(float(mean), self.thresholds[resource])


def build_arrays(inputs, key) -> InstanceArrays:
    """From `dynapm.eval.replay.prepare_vm_inputs` output (no predictors needed)."""
    df = inputs.frame
    grid = nominal_grid(df.index)
    vals = {r: df[c].reindex(grid).to_numpy(dtype=float) for r, c in (("cpu", CPU_T), ("mem", MEM_T))}
    fin = {r: np.isfinite(v) for r, v in vals.items()}
    paired = fin["cpu"] & fin["mem"]
    trail24 = {r: rolling_stats(vals[r], DAY) for r in RESOURCES}
    trail6 = {r: rolling_stats(vals[r], 72) for r in RESOURCES}
    truth24 = {r: rolling_stats(np.where(paired, vals[r], np.nan), DAY) for r in RESOURCES}
    pc24 = pd.Series(paired.astype(float)).rolling(DAY, min_periods=1).sum().to_numpy()
    hist96 = {r: pd.Series(fin[r].astype(float)).rolling(FEATURE_HISTORY_SLOTS, min_periods=FEATURE_HISTORY_SLOTS)
              .sum().eq(FEATURE_HISTORY_SLOTS).to_numpy() for r in RESOURCES}
    g0 = grid[0]
    sl = lambda ts: int((pd.Timestamp(ts) - g0) // SAMPLE_STEP)
    reads = np.array([sl(t) for t in inputs.ground_truth.index], dtype=int)
    return InstanceArrays(
        key=key, grid=grid, values=vals, paired=paired, trail24=trail24, trail6=trail6, truth24=truth24,
        paired_count24=pc24, hist96=hist96,
        thresholds={"cpu": inputs.cpu_thresholds, "mem": inputs.mem_thresholds},
        boot_last=sl(inputs.bootstrap.index[-1]), stream_first=sl(inputs.info["bootstrap_end"]),
        stream_obs=np.array([sl(t) for t in inputs.observations.index], dtype=int),
        reads=reads, truth_rows=inputs.ground_truth.copy(),
        extra=dict(bootstrap=inputs.bootstrap, info=inputs.info))


def arrays_from_series(key, start, cpu, mem, boot_slots: int) -> InstanceArrays:
    """Live adapter: per-slot series (five-minute trace slots) -> InstanceArrays.

    The first `boot_slots` slots are the bootstrap (warm-up history); thresholds are frozen
    from them. No reads or truth rows are attached (live scoring happens downstream).
    """
    grid = pd.date_range(pd.Timestamp(start), periods=len(cpu), freq=SAMPLE_STEP)
    vals = {"cpu": np.asarray(cpu, float), "mem": np.asarray(mem, float)}
    fin = {r: np.isfinite(v) for r, v in vals.items()}
    paired = fin["cpu"] & fin["mem"]
    from dynapm.core.discretization import compute_thresholds
    boot = pd.DataFrame({CPU_T: vals["cpu"][:boot_slots], MEM_T: vals["mem"][:boot_slots]}, index=grid[:boot_slots]).dropna()
    th = {"cpu": compute_thresholds(boot, CPU_T), "mem": compute_thresholds(boot, MEM_T)}
    obs = np.nonzero(paired)[0]
    return InstanceArrays(
        key=key, grid=grid, values=vals, paired=paired,
        trail24={r: rolling_stats(vals[r], DAY) for r in RESOURCES},
        trail6={r: rolling_stats(vals[r], 72) for r in RESOURCES},
        truth24={r: rolling_stats(np.where(paired, vals[r], np.nan), DAY) for r in RESOURCES},
        paired_count24=pd.Series(paired.astype(float)).rolling(DAY, min_periods=1).sum().to_numpy(),
        hist96={r: pd.Series(fin[r].astype(float)).rolling(FEATURE_HISTORY_SLOTS, min_periods=FEATURE_HISTORY_SLOTS)
                .sum().eq(FEATURE_HISTORY_SLOTS).to_numpy() for r in RESOURCES},
        thresholds=th, boot_last=int(obs[obs < boot_slots][-1]), stream_first=int(boot_slots),
        stream_obs=obs[obs >= boot_slots], reads=np.array([], dtype=int), truth_rows=pd.DataFrame(),
        extra={})
