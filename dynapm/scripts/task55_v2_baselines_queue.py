"""Time-boxed, resumable queue for the confirmatory modern-baseline runs (addendum b43d74ab..., F3).

The confirmatory work is cut into pieces that each finish in well under an hour:
  train  one model x corpus x trace/cell x fold, weekly policy, configuration from the frozen record
  fm     Chronos-2 on every N-th confirmatory instance (task52 fm --chunk i/N)
  merge  once all pieces of a (model, corpus) exist: union, checked complete and disjoint (task52 merge)
  eval   single-candidate scoring of the merged predictions (task52 eval)
Two lanes run side by side: 'cpu' (DLinear, iTransformer, all evals) and 'gpu' (PatchTST, Chronos-2).
A piece starts only if its estimate fits before --until (otherwise the next pieces are tried); finished pieces (manifest present) are skipped,
so the queue resumes after any interruption, and a piece cut short is moved aside as .incomplete-<time>.
Results do not depend on how the work is cut (seeds depend only on the fold; FM forecasts only on the item).

Sleep: closing the lid suspends a piece; its forecasts are unaffected but its wall time includes the sleep.
Every piece's interval is checked against `pmset -g log` and the ledger flags pieces that spanned a sleep.
All runs are offline (HF_HUB_OFFLINE=1): the pinned Chronos-2 weights are read from the local cache.

  python dynapm/scripts/task55_v2_baselines_queue.py status
  python dynapm/scripts/task55_v2_baselines_queue.py run --lane cpu --until 13:40
  python dynapm/scripts/task55_v2_baselines_queue.py run --lane gpu --until 13:40 --policy never

--policy never (addendum descriptive 'never vs weekly'): the trained models only, one fit per fold; tags carry
'-never' and the pieces have their own ledger (ledger-never.csv).
"""
from __future__ import annotations

import argparse, csv, datetime as dt, json, os, re, subprocess, sys, time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
PY = str(REPO / ".venv/bin/python")
T52 = str(REPO / "dynapm/scripts/task52_v2_baselines.py")
OUT = REPO / "results/v2_baselines"
QDIR = OUT / "queue"
LEDGER = QDIR / "ledger.csv"
CORPORA = ("materna", "google-e", "google-g")
LANES = {"cpu": ("dlinear", "itransformer"), "gpu": ("patchtst", "chronos2")}
FM_CHUNKS = {"materna": 10, "google-e": 5, "google-g": 5}
# prior estimates in minutes (weekly-policy development benchmark, +30% for the larger cohort);
# replaced by the largest observed time of the same kind once one has run
PRIOR = {("train", "dlinear"): 5, ("train", "itransformer"): 12, ("train", "patchtst"): 60,
         ("fm", "chronos2"): 20, ("merge", None): 2, ("eval", None): 25}
SAFETY = 1.25


def env():
    e = dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", PYTHONUNBUFFERED="1")
    return e


POLICY = "weekly"


def pieces():
    """Every unit of confirmatory work in run order, with its lane."""
    sfx = "" if POLICY == "weekly" else f"-{POLICY}"
    from dynapm.scripts import task52_v2_baselines as T52m
    T52m.verify("dev")
    out = []
    for lane, models in LANES.items():
        for model in models:
            for c in CORPORA:
                items = T52m._items(c, "v1")
                keys = T52m.served_keys(c, "confirmatory", items)
                parts = []
                if model == "chronos2" and POLICY != "weekly":
                    continue
                if model == "chronos2":
                    n = FM_CHUNKS[c]
                    for i in range(n):
                        tag = f"conf-chronos2-c{i}of{n}"
                        parts.append(tag)
                        out.append(dict(lane=lane, kind="fm", model=model, corpus=c, tag=tag, stage="fm",
                                        cmd=["fm", "--corpus", c, "--scope", "confirmatory", "--tag", tag,
                                             "--chunk", f"{i}/{n}", "--device", "mps"]))
                    stage = "fm"
                else:
                    dev = "mps" if lane == "gpu" else "cpu"
                    for g, f in T52m.train_pieces(items, keys):
                        tag = f"conf-{model}{sfx}-{g}-f{f}"
                        parts.append(tag)
                        out.append(dict(lane=lane, kind="train", model=model, corpus=c, tag=tag, stage="train",
                                        cmd=["train", "--corpus", c, "--scope", "confirmatory", "--model", model,
                                             "--policy", POLICY, "--tag", tag, "--group", g, "--fold", str(f),
                                             "--device", dev]))
                    stage = "train"
                merged = f"conf-{model}{sfx}"
                out.append(dict(lane=lane, kind="merge", model=model, corpus=c, tag=merged, stage=stage,
                                cmd=["merge", "--corpus", c, "--scope", "confirmatory", "--stage-of", stage,
                                     "--tag", merged, "--parts", *parts]))
                pred = OUT / c / stage / merged / "predictions.pkl"
                out.append(dict(lane="cpu", kind="eval", model=model, corpus=c, tag=merged, stage="eval",
                                cmd=["eval", "--corpus", c, "--scope", "confirmatory", "--tag", merged,
                                                 "--workers", "4", "--preds", f"{model}={pred}"]))
    return out


def done(p):
    return (OUT / p["corpus"] / p["stage"] / p["tag"] / "manifest.json").exists()


def ready(p, allp):
    """merge needs its pieces, eval needs its merge."""
    if p["kind"] == "merge":
        return all(done(q) for q in allp if q["model"] == p["model"] and q["corpus"] == p["corpus"]
                   and q["kind"] in ("train", "fm"))
    if p["kind"] == "eval":
        return all(done(q) for q in allp if q["model"] == p["model"] and q["corpus"] == p["corpus"] and q["kind"] == "merge")
    return True


def ledger():
    if not LEDGER.exists():
        return []
    with open(LEDGER) as f:
        return list(csv.DictReader(f))


def estimate(p, led):
    key = (p["kind"], p["model"] if p["kind"] in ("train", "fm") else None)
    obs = [float(r["minutes"]) for r in led if r["kind"] == p["kind"] and r["status"] == "done" and r["slept"] == "0"
           and (key[1] is None or r["model"] == key[1])]
    return max(obs) if obs else PRIOR[key]


def slept_between(t0, t1):
    """Sleep entries in the power-management log between two epoch times."""
    try:
        log = subprocess.run(["pmset", "-g", "log"], capture_output=True, text=True, timeout=120).stdout
    except Exception:
        return -1
    n = 0
    for line in log.splitlines():
        m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) [+-]\d{4} Sleep\s", line)   # 'Entering (Dark)Sleep state'
        if m:
            ts = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
            if t0 <= ts <= t1:
                n += 1
    return n


def record(row):
    QDIR.mkdir(parents=True, exist_ok=True)
    new = not LEDGER.exists()
    with open(LEDGER, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


def run(args):
    until = dt.datetime.combine(dt.date.today(), dt.time.fromisoformat(args.until))
    if until < dt.datetime.now():
        until += dt.timedelta(days=1)
    allp = pieces()
    mine = [p for p in allp if p["lane"] == args.lane]
    for p in mine:
        if done(p):
            continue
        if not ready(p, allp):
            print("waiting (not ready):", p["corpus"], p["tag"], flush=True)
            continue
        est = estimate(p, ledger())
        left = (until - dt.datetime.now()).total_seconds() / 60
        if est * SAFETY > left:
            print(f"skip for now: {p['corpus']} {p['tag']} needs ~{est:.0f} min, {left:.0f} min left", flush=True)
            continue
        d = OUT / p["corpus"] / p["stage"] / p["tag"]
        if d.exists():
            d.rename(d.with_name(d.name + ".incomplete-" + time.strftime("%Y%m%d%H%M%S")))
        print(time.strftime("%H:%M"), "start", p["corpus"], p["tag"], f"(est {est:.0f} min)", flush=True)
        t0 = time.time()
        r = subprocess.run([PY, T52, *p["cmd"]], env=env())
        t1 = time.time()
        row = dict(lane=p["lane"], kind=p["kind"], model=p["model"], corpus=p["corpus"], tag=p["tag"],
                   start=dt.datetime.fromtimestamp(t0).isoformat(timespec="seconds"),
                   end=dt.datetime.fromtimestamp(t1).isoformat(timespec="seconds"),
                   minutes=round((t1 - t0) / 60, 2), slept=slept_between(t0, t1),
                   status="done" if r.returncode == 0 and done(p) else f"failed({r.returncode})")
        record(row)
        print(time.strftime("%H:%M"), row["status"], p["corpus"], p["tag"], row["minutes"], "min, slept", row["slept"], flush=True)
        if row["status"] != "done":
            raise SystemExit("piece failed; queue stopped")
    print("lane", args.lane, "complete", flush=True)


def status(args):
    allp, led = pieces(), ledger()
    for lane in LANES:
        todo = [p for p in allp if p["lane"] == lane and not done(p)]
        n = sum(1 for p in allp if p["lane"] == lane)
        print(f"{lane}: {n - len(todo)}/{n} done, ~{sum(estimate(p, led) for p in todo) / 60:.1f} h left")
        for model in {p["model"] for p in todo}:
            t = [p for p in todo if p["model"] == model]
            print(f"   {model}: {len(t)} left (~{sum(estimate(p, led) for p in t) / 60:.1f} h)")
    flagged = [r for r in led if r["slept"] not in ("0",)]
    if flagged:
        print("pieces whose wall time spans a sleep (or unknown):", [r["corpus"] + "/" + r["tag"] for r in flagged])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=("run", "status"))
    ap.add_argument("--lane", choices=tuple(LANES))
    ap.add_argument("--until", help="HH:MM local time; no piece starts unless it should finish before this")
    ap.add_argument("--policy", choices=("weekly", "never"), default="weekly")
    a = ap.parse_args()
    global POLICY, LEDGER
    POLICY = a.policy
    if POLICY != "weekly":
        LEDGER = QDIR / f"ledger-{POLICY}.csv"
    {"run": run, "status": status}[a.action](a)


if __name__ == "__main__":
    main()
