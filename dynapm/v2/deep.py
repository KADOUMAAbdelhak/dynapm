"""Modern forecasting baselines for DynAPM v2 profiles (addendum b43d74ab..., family F3).

Trained models (DLinear, PatchTST, iTransformer) are global and cross-fitted exactly as the
global LightGBM (dynapm.v2.global_model): fold k is served by a model trained only on other
folds of the same trace/cell, on hourly origins whose 24-hour truth had elapsed by the
training time tau, and tau precedes every decision served. They map the last 168 hours
(hourly mean and max per resource + availability) to direct aggregate heads: the residual
(from persistence) of the horizon mean and p95 per resource, in units of the instance's
bootstrap standard deviation. The zero-shot foundation model (Chronos-2) forecasts the next
288 five-minute slots from the last 2016 and is reduced to (mean, p95) per resource.
Forecasts are made only at the 6-hour commit slots (NaN elsewhere); single-candidate replay
falls back to persistence where a forecast is unavailable.
"""
from __future__ import annotations

import math, time
from dataclasses import dataclass

import numpy as np

from dynapm.v2.arrays import RESOURCES

HOUR_SLOTS, L_HOURS, WIN = 12, 168, 12 * 168
FM_CONTEXT, FM_HORIZON = 2016, 288
DAY_MIN = 24 * 60
OUT_ORDER = [("cpu", 0), ("cpu", 1), ("mem", 0), ("mem", 1)]       # (resource, 0 mean / 1 p95)


@dataclass
class DeepItem:
    key: tuple
    group: str
    fold: int
    values: dict          # resource -> float32 5-min series over the instance grid
    D: np.ndarray         # decision slots (grid index), aligned with the compact rows
    t: np.ndarray         # decision-slot times, minutes since epoch (= compact.t)
    is_origin: np.ndarray
    is_commit: np.ndarray
    base: dict            # resource -> (mean, p95) persistence at D
    truth: dict           # resource -> (mean, p95) at D (NaN except at origins)
    scale: dict           # resource -> (mu, sd) from the bootstrap only


def item_from(arr, compact, D, commit_slots) -> DeepItem:
    """Join the raw series to the frozen compact rows (same decision slots, checked)."""
    if len(D) != len(compact.t):
        raise ValueError(f"decision slots differ from the compact: {compact.key}")
    t = ((arr.grid[0].value // 10**9) // 60 + D * 5).astype(np.int64)
    if not np.array_equal(t, compact.t):
        raise ValueError(f"decision times differ from the compact: {compact.key}")
    vals = {r: np.asarray(arr.values[r], dtype=np.float32) for r in RESOURCES}
    return DeepItem(compact.key, compact.group, compact.fold, vals, np.asarray(D, int), t, compact.is_origin,
                    np.isin(D, np.asarray(commit_slots, int)), compact.base, compact.truth, compact.scale)


# ------------------------------------------------------------------ inputs
def windows(item: DeepItem, rows: np.ndarray) -> np.ndarray:
    """(n, 5, 168) float32: per resource hourly mean and max over the 168 h ending at D[rows],
    standardised by the bootstrap scale, previous-hour fill, availability variate."""
    n = len(rows)
    out = np.zeros((n, 5, L_HOURS), dtype=np.float32)
    avail = np.zeros((n, L_HOURS), dtype=bool)
    for j, r in enumerate(RESOURCES):
        v = np.concatenate([np.full(WIN, np.nan, np.float32), item.values[r]])
        idx = item.D[rows] + WIN                                       # slot s -> padded index
        g = v[(idx[:, None] - WIN + 1) + np.arange(WIN)[None, :]].reshape(n, L_HOURS, HOUR_SLOTS)
        fin = np.isfinite(g)
        cnt = fin.sum(-1)
        with np.errstate(invalid="ignore", divide="ignore"):
            mean = np.where(cnt > 0, np.nansum(np.where(fin, g, 0), -1) / np.maximum(cnt, 1), np.nan)
            mx = np.where(cnt > 0, np.nanmax(np.where(fin, g, -np.inf), -1), np.nan)
        mu, sd = item.scale[r]
        sd = sd if sd and sd > 0 else 1.0
        for k, a in ((0, mean), (1, mx)):
            z = (a - mu) / sd
            z = _ffill(z)
            out[:, 2 * j + k] = np.nan_to_num(z, nan=0.0)
        avail |= cnt > 0
    out[:, 4] = avail
    return out


def _ffill(a: np.ndarray) -> np.ndarray:
    m = np.isfinite(a)
    idx = np.where(m, np.arange(a.shape[1])[None, :], 0)
    np.maximum.accumulate(idx, axis=1, out=idx)
    f = a[np.arange(a.shape[0])[:, None], idx]
    f[~np.isfinite(a) & ~m.cumsum(1).astype(bool)] = np.nan
    return f


def targets(item: DeepItem, rows: np.ndarray) -> np.ndarray:
    """(n, 4) residual targets in bootstrap-sd units (NaN where truth or base is missing)."""
    y = np.full((len(rows), 4), np.nan, dtype=np.float32)
    for c, (r, i) in enumerate(OUT_ORDER):
        sd = item.scale[r][1] or 1.0
        y[:, c] = (item.truth[r][i][rows] - item.base[r][i][rows]) / sd
    return y


def unscale(item: DeepItem, rows: np.ndarray, out: np.ndarray) -> dict:
    res = {}
    for c, (r, i) in enumerate(OUT_ORDER):
        sd = item.scale[r][1] or 1.0
        res[(r, i)] = item.base[r][i][rows] + sd * out[:, c]
    return res


def training_set(items, fold: int, tau: int, cap: int, seed: int):
    """Origins of other-fold instances with truth horizon elapsed by tau (minutes)."""
    parts = []
    for it in items:
        if it.fold == fold:
            continue
        rows = np.flatnonzero(it.is_origin & (it.t + DAY_MIN <= tau))
        if len(rows):
            parts.append((it, rows))
    allrows = [(k, r) for k, (it, rows) in enumerate(parts) for r in rows]
    rng = np.random.default_rng(seed)
    if len(allrows) > cap:
        pick = rng.choice(len(allrows), size=cap, replace=False)
        allrows = [allrows[i] for i in sorted(pick)]
    by = {}
    for k, r in allrows:
        by.setdefault(k, []).append(r)
    X, Y, G = [], [], []
    for k, rows in by.items():
        it, rows = parts[k][0], np.asarray(rows)
        y = targets(it, rows)
        ok = np.isfinite(y).any(1)
        if ok.any():
            X.append(windows(it, rows[ok])); Y.append(y[ok]); G.append(np.full(ok.sum(), k))
    if not X:
        return None
    return np.concatenate(X), np.concatenate(Y), np.concatenate(G)


# ------------------------------------------------------------------ models
def build_model(model_id: str, cfg: dict):
    import torch
    from torch import nn

    V, L, O = 5, L_HOURS, 4

    class DLinear(nn.Module):
        def __init__(self, kernel=25):
            super().__init__()
            self.k = kernel
            self.trend = nn.Linear(V * L, O); self.rem = nn.Linear(V * L, O)

        def forward(self, x):
            pad = (self.k - 1) // 2
            xp = torch.cat([x[:, :, :1].repeat(1, 1, pad), x, x[:, :, -1:].repeat(1, 1, self.k - 1 - pad)], dim=2)
            tr = xp.unfold(2, self.k, 1).mean(-1)
            return self.trend(tr.flatten(1)) + self.rem((x - tr).flatten(1))

    class PatchTST(nn.Module):
        def __init__(self, d, layers, patch):
            super().__init__()
            self.p, self.s = patch, patch // 2
            n = (L - patch) // self.s + 1
            self.embed = nn.Linear(patch, d); self.pos = nn.Parameter(torch.zeros(1, n, d))
            enc = nn.TransformerEncoderLayer(d, 4, 2 * d, dropout=0.1, batch_first=True, norm_first=True)
            self.enc = nn.TransformerEncoder(enc, layers)
            self.head = nn.Linear(V * n * d, O)

        def forward(self, x):
            b = x.shape[0]
            p = x.unfold(2, self.p, self.s)                       # b, V, n, p
            z = self.embed(p.reshape(b * V, p.shape[2], self.p)) + self.pos
            z = self.enc(z).reshape(b, -1)
            return self.head(z)

    class ITransformer(nn.Module):
        def __init__(self, d, layers):
            super().__init__()
            self.embed = nn.Linear(L, d)
            enc = nn.TransformerEncoderLayer(d, 4, 2 * d, dropout=0.1, batch_first=True, norm_first=True)
            self.enc = nn.TransformerEncoder(enc, layers)
            self.head = nn.Linear(V * d, O)

        def forward(self, x):
            return self.head(self.enc(self.embed(x)).flatten(1))

    if model_id == "dlinear":
        return DLinear()
    if model_id == "patchtst":
        return PatchTST(cfg["width"], cfg["layers"], cfg["patch_len_h"])
    if model_id == "itransformer":
        return ITransformer(cfg["width"], cfg["layers"])
    raise ValueError(model_id)


def fit(model_id, cfg, X, Y, G, *, seed, device, max_epochs=20, patience=3, batch=512):
    """L1 on the finite targets; early stopping on a 10% validation split by instance."""
    import torch
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    inst = np.unique(G)
    val_inst = set(rng.choice(inst, size=max(1, len(inst) // 10), replace=False).tolist()) if len(inst) > 1 else set()
    vmask = np.isin(G, list(val_inst))
    tr, va = np.flatnonzero(~vmask), np.flatnonzero(vmask)
    model = build_model(model_id, cfg).to(device)
    opt = torch.optim.Adam(model.parameters(), lr=cfg["lr"])
    Xt = torch.from_numpy(X); Yt = torch.from_numpy(Y)
    best, best_state, bad, ep_run = math.inf, None, 0, 0
    c0, w0 = time.process_time(), time.time()

    def loss_of(xb, yb):
        m = torch.isfinite(yb)
        out = model(xb)
        return (out - torch.nan_to_num(yb)).abs().mul(m).sum() / m.sum().clamp(min=1)

    for ep in range(max_epochs):
        ep_run = ep + 1
        model.train()
        perm = rng.permutation(tr)
        for i in range(0, len(perm), batch):
            b = perm[i:i + batch]
            opt.zero_grad()
            l = loss_of(Xt[b].to(device), Yt[b].to(device)); l.backward(); opt.step()
        if len(va) == 0:
            continue
        model.eval(); tot, n = 0.0, 0
        with torch.no_grad():
            for i in range(0, len(va), 4096):
                b = va[i:i + 4096]
                tot += float(loss_of(Xt[b].to(device), Yt[b].to(device))) * len(b); n += len(b)
        v = tot / max(n, 1)
        if v < best - 1e-6:
            best, bad = v, 0
            best_state = {k: t.detach().clone() for k, t in model.state_dict().items()}
        else:
            bad += 1
            if bad >= patience:
                break
    if best_state is not None:
        model.load_state_dict(best_state)
    model.eval()
    size = sum(p.numel() for p in model.parameters()) * 4
    return model, dict(epochs=ep_run, val_l1=best, fit_wall_s=time.time() - w0, fit_cpu_s=time.process_time() - c0,
                       n_rows=len(X), size_bytes=size)


def predict(model, X, device, batch=4096) -> np.ndarray:
    import torch
    out = []
    with torch.no_grad():
        for i in range(0, len(X), batch):
            out.append(model(torch.from_numpy(X[i:i + batch]).to(device)).float().cpu().numpy())
    return np.concatenate(out) if out else np.zeros((0, 4), np.float32)


def schedule(policy: str, tau0: int, end: int) -> list:
    if policy == "never":
        return [tau0]
    if policy == "weekly":
        return list(range(tau0, end, 7 * DAY_MIN))
    raise ValueError(policy)


def run_fold(items, fold, model_id, cfg, policy, *, tau0, end, cap, seed, device):
    """{key: {resource: (mean@D, p95@D)}} for fold-k items (commit slots only) and a log."""
    served = [it for it in items if it.fold == fold]
    preds = {it.key: {r: (np.full(len(it.t), np.nan), np.full(len(it.t), np.nan)) for r in RESOURCES} for it in served}
    taus = schedule(policy, tau0, end)
    log = dict(fits=[], predict_wall_s=0.0, n_served=len(served))
    for v, tau in enumerate(taus):
        data = training_set(items, fold, tau, cap, seed + v)
        if data is None:
            continue
        model, info = fit(model_id, cfg, *data, seed=seed + v, device=device)
        log["fits"].append(dict(tau=tau, **info))
        hi = taus[v + 1] if v + 1 < len(taus) else math.inf
        w0 = time.time()
        for it in served:
            rows = np.flatnonzero(it.is_commit & (it.t >= tau) & (it.t < hi))
            if not len(rows):
                continue
            out = unscale(it, rows, predict(model, windows(it, rows), device))
            for (r, i), vals in out.items():
                preds[it.key][r][i][rows] = vals
        log["predict_wall_s"] += time.time() - w0
    return preds, log


# ------------------------------------------------------------------ foundation model
def fm_contexts(item: DeepItem, rows: np.ndarray, r: str) -> np.ndarray:
    v = np.concatenate([np.full(FM_CONTEXT, np.nan, np.float32), item.values[r]])
    idx = item.D[rows] + FM_CONTEXT
    return v[(idx[:, None] - FM_CONTEXT + 1) + np.arange(FM_CONTEXT)[None, :]]


def fm_reduce(q: np.ndarray, levels) -> dict:
    """q: (n, 288, len(levels)) -> mean of the median path and p95 of each level's path."""
    med = q[:, :, list(levels).index(0.5)]
    return dict(mean=med.mean(1), p95={lv: np.percentile(q[:, :, k], 95, axis=1) for k, lv in enumerate(levels)})
