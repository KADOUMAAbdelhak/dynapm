"""Candidate predictors of the next-24 h (mean, p95) per resource, and causal features.

Fixed candidates need no fitting. Learned candidates (Ridge, LightGBM; local per
instance or global across instances) are fitted only on origins whose truth
horizon had fully elapsed at training time. Features at slot s use slots <= s.
"""
from __future__ import annotations

import math

import numpy as np

from dynapm.core.temporal import MIN_OBSERVATIONS
from dynapm.v2.arrays import InstanceArrays, RESOURCES, DAY

FIXED = ("persist", "weekly", "blend", "ewma")
LEARNED = ("ridge_local", "lgbm_local", "lgbm_global")
WEEK_BACK = 6 * DAY          # window (t-7d, t-6d] ends at t-6d
EWMA_DAYS = 7


def exact_window(arr: InstanceArrays, end: int, resource: str, slots: int = DAY):
    """(mean, p95) of finite values in (end-slots, end]; NaN if <200 (24 h) or end<0."""
    if end < 0:
        return math.nan, math.nan
    v = arr.values[resource][max(0, end - slots + 1):end + 1]
    v = v[np.isfinite(v)]
    if slots == DAY and len(v) < MIN_OBSERVATIONS:
        return math.nan, math.nan
    if not len(v):
        return math.nan, math.nan
    return float(v.mean()), float(np.quantile(v, 0.95))


def _daily(arr, s, resource, k):
    """Rolling (mean, p95, max, std) of the k-th previous day window ending at s-288(k-1)."""
    i = s - DAY * (k - 1)
    t = arr.trail24[resource]
    if i < 0 or t["count"][i] < MIN_OBSERVATIONS:
        return (math.nan,) * 4
    return t["mean"][i], t["p95"][i], t["max"][i], t["std"][i]


def fixed_forecast(arr: InstanceArrays, s: int, name: str, resource: str, *, ewma_half_life_days=2.0):
    if name == "persist":
        return exact_window(arr, s, resource)
    if name == "weekly":
        return exact_window(arr, s - WEEK_BACK, resource)
    if name == "blend":
        p, w = exact_window(arr, s, resource), exact_window(arr, s - WEEK_BACK, resource)
        if not np.isfinite(w[0]):
            return p
        return (p[0] + w[0]) / 2, (p[1] + w[1]) / 2
    if name == "ewma":
        num = np.zeros(2); den = 0.0
        for k in range(1, EWMA_DAYS + 1):
            m, q, _, _ = _daily(arr, s, resource, k)
            if np.isfinite(m):
                w = 0.5 ** ((k - 1) / ewma_half_life_days)
                num += w * np.array([m, q]); den += w
        return (num[0] / den, num[1] / den) if den else (math.nan, math.nan)
    raise ValueError(name)


FEATURE_NAMES = None


def feature_names():
    names = []
    for r in RESOURCES:
        for k in range(1, EWMA_DAYS + 1):
            names += [f"{r}_d{k}_{s}" for s in ("mean", "p95", "max", "std")]
        names += [f"{r}_h6_mean", f"{r}_h6_p95", f"{r}_slope7"]
    names += ["hour_sin", "hour_cos", "dow_sin", "dow_cos"]
    return names


def features(arr: InstanceArrays, slots) -> np.ndarray:
    """Causal feature matrix at the given slots (rows), NaN where unavailable."""
    slots = np.asarray(slots, dtype=int)
    cols = []
    for r in RESOURCES:
        t = arr.trail24[r]
        means = []
        for k in range(1, EWMA_DAYS + 1):
            i = slots - DAY * (k - 1)
            ok = (i >= 0)
            ii = np.where(ok, i, 0)
            valid = ok & (t["count"][ii] >= MIN_OBSERVATIONS)
            for stat in ("mean", "p95", "max", "std"):
                cols.append(np.where(valid, t[stat][ii], np.nan))
            means.append(cols[-4])
        h = arr.trail6[r]
        v6 = h["count"][slots] >= 50
        cols += [np.where(v6, h["mean"][slots], np.nan), np.where(v6, h["p95"][slots], np.nan)]
        M = np.vstack(means).T            # rows x 7 (k=1 most recent)
        x = -np.arange(EWMA_DAYS, dtype=float)
        slope = np.full(len(slots), np.nan)
        for j in range(len(slots)):
            ok = np.isfinite(M[j])
            if ok.sum() >= 3:
                slope[j] = np.polyfit(x[ok], M[j, ok], 1)[0]
        cols.append(slope)
    import pandas as pd
    ts = pd.DatetimeIndex(arr.grid[0] + pd.to_timedelta(slots * 5, unit="min"))
    hour = np.asarray(ts.hour) + np.asarray(ts.minute) / 60.0
    dow = np.asarray(ts.dayofweek).astype(float)
    cols += [np.sin(2 * np.pi * hour / 24), np.cos(2 * np.pi * hour / 24),
             np.sin(2 * np.pi * dow / 7), np.cos(2 * np.pi * dow / 7)]
    return np.vstack(cols).T


def targets(arr: InstanceArrays, origins) -> dict:
    """Forward truth (mean, p95) per resource for training rows. Callers must restrict
    rows to origins with origin+288 <= training time (enforced in `training_rows`)."""
    origins = np.asarray(origins, dtype=int)
    out = {}
    j = origins + DAY
    ok = j < len(arr.grid)
    jj = np.where(ok, j, 0)
    for r in RESOURCES:
        t = arr.truth24[r]
        valid = ok & (t["count"][jj] >= MIN_OBSERVATIONS)
        out[r] = (np.where(valid, t["mean"][jj], np.nan), np.where(valid, t["p95"][jj], np.nan))
    return out


def persist_values(arr: InstanceArrays, slots) -> dict:
    """Rolling persistence (k=1 window) used as the residual base for learned models."""
    slots = np.asarray(slots, dtype=int)
    out = {}
    for r in RESOURCES:
        t = arr.trail24[r]
        valid = t["count"][slots] >= MIN_OBSERVATIONS
        out[r] = (np.where(valid, t["mean"][slots], np.nan), np.where(valid, t["p95"][slots], np.nan))
    return out


def training_rows(origins, train_time: int):
    """Only origins whose whole truth horizon has elapsed by train_time."""
    origins = np.asarray(origins, dtype=int)
    return origins[origins + DAY <= train_time]


# ------------------------------------------------------------------------ learners
class Learner:
    """Two regressors per resource (mean, p95); optional residual target vs persistence."""

    def __init__(self, kind: str, residual: bool, params: dict | None = None, threads: int = 1):
        self.kind, self.residual, self.params, self.threads = kind, residual, dict(params or {}), threads
        self.models = {}

    def _make(self):
        if self.kind == "ridge":
            from sklearn.linear_model import Ridge
            from sklearn.pipeline import make_pipeline
            from sklearn.preprocessing import StandardScaler
            return make_pipeline(StandardScaler(), Ridge(alpha=self.params.get("alpha", 1.0)))
        import lightgbm as lgb
        p = dict(n_estimators=self.params.get("n_estimators", 150), learning_rate=self.params.get("learning_rate", 0.05),
                 num_leaves=self.params.get("num_leaves", 15), min_child_samples=self.params.get("min_child_samples", 20),
                 subsample=0.8, subsample_freq=1, colsample_bytree=0.8, reg_lambda=1.0,
                 n_jobs=self.threads, random_state=20251122, verbose=-1,
                 objective=self.params.get("objective", "regression"))
        return lgb.LGBMRegressor(**p)

    @staticmethod
    def _ridge_x(X):
        """Ridge needs finite inputs: NaN -> column of indicators + per-row fallback 0 after scaling."""
        nan = ~np.isfinite(X)
        return np.hstack([np.where(nan, 0.0, X), nan.astype(float)])

    def fit(self, X: np.ndarray, Y: dict, base: dict) -> "Learner":
        for r in RESOURCES:
            for i, target in enumerate(("mean", "p95")):
                y = Y[r][i] - (base[r][i] if self.residual else 0.0)
                ok = np.isfinite(y)
                if self.residual:
                    ok &= np.isfinite(base[r][i])
                if ok.sum() < 24:
                    self.models[(r, target)] = None
                    continue
                m = self._make()
                xx = self._ridge_x(X[ok]) if self.kind == "ridge" else X[ok]
                m.fit(xx, y[ok])
                self.models[(r, target)] = m
        return self

    def predict(self, X: np.ndarray, base: dict) -> dict:
        out = {}
        for r in RESOURCES:
            pair = []
            for i, target in enumerate(("mean", "p95")):
                m = self.models.get((r, target))
                if m is None:
                    pair.append(np.full(len(X), np.nan)); continue
                xx = self._ridge_x(X) if self.kind == "ridge" else X
                p = m.predict(xx) + (base[r][i] if self.residual else 0.0)
                pair.append(p)
            mean, p95 = pair
            out[r] = (mean, np.maximum(p95, mean))   # a p95 below the mean is not coherent
        return out

    def size_bytes(self) -> int:
        import pickle
        return len(pickle.dumps(self.models))
