"""Open-loop, trace-driven load for Online Boutique (stdlib only).

Requests are scheduled in advance from a rate series (one rate per compressed trace slot);
a late worker never shifts the schedule, so queueing appears as latency, not as fewer
offered requests. The task mix follows the upstream Online Boutique load generator
(index 1, setCurrency 2, browseProduct 10, addToCart 2, viewCart 3, checkout 1).
Each worker keeps its own session cookie and keep-alive connection; a request whose reused
connection was closed before any response is retried once on a fresh connection (as browsers
do), counted from its scheduled time and flagged. Output: one CSV row per offered request.

  python loadgen.py --rates rates.json --slot-seconds 1.0417 --out requests.csv
"""
from __future__ import annotations

import argparse, csv, http.client, json, queue, random, threading, time
from urllib.parse import urlencode

PRODUCTS = ["0PUK6V6EV0", "1YMWWN1N4O", "2ZYFJ3GM2N", "66VCHSJNUP", "6E92ZMYYFZ",
            "9SIQT8TOJO", "L9ECAV7KIM", "LS4PSXUNUM", "OLJCESPC7Z"]
CURRENCIES = ["EUR", "USD", "JPY", "CAD", "GBP", "TRY"]
TASKS = [("index", 1), ("setCurrency", 2), ("browseProduct", 10), ("addToCart", 2), ("viewCart", 3), ("checkout", 1)]
CHECKOUT = {"email": "someone@example.com", "street_address": "1600 Amphitheatre Parkway", "zip_code": "94043",
            "city": "Mountain View", "state": "CA", "country": "United States",
            "credit_card_number": "4432801561520454", "credit_card_expiration_month": "1",
            "credit_card_expiration_year": "2039", "credit_card_cvv": "672"}   # upstream demo test values


STALE = (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError, http.client.BadStatusLine)


def request_for(task, rng):
    if task == "index":
        return "GET", "/", None
    if task == "setCurrency":
        return "POST", "/setCurrency", {"currency_code": rng.choice(CURRENCIES)}
    if task == "browseProduct":
        return "GET", "/product/" + rng.choice(PRODUCTS), None
    if task == "addToCart":
        return "POST", "/cart", {"product_id": rng.choice(PRODUCTS), "quantity": rng.choice([1, 2, 3, 4, 5, 10])}
    if task == "viewCart":
        return "GET", "/cart", None
    return "POST", "/cart/checkout", CHECKOUT


def schedule(rates, slot_seconds, seed):
    """Poisson arrivals with piecewise-constant rate per slot; returns (offset_s, task)."""
    rng = random.Random(seed)
    names = [t for t, _ in TASKS]; weights = [w for _, w in TASKS]
    out = []
    for i, r in enumerate(rates):
        end = (i + 1) * slot_seconds
        t = i * slot_seconds                      # memoryless: each slot restarts at its own start
        while r > 0:
            t += rng.expovariate(r)
            if t >= end:
                break
            out.append((t, rng.choices(names, weights)[0]))
    return out


def worker(host, port, timeout, q, rows, lock, seed, t0):
    rng = random.Random(seed)
    cookie = None
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    used = False
    while True:
        item = q.get()
        if item is None:
            return
        idx, offset, task = item
        method, path, form = request_for(task, rng)
        body = urlencode(form) if form else None
        headers = {"Content-Type": "application/x-www-form-urlencoded"} if form else {}
        if cookie:
            headers["Cookie"] = cookie
        start = time.monotonic()
        status, err, retried = 0, "", 0
        for attempt in (0, 1):
            reused = used
            try:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                resp.read()
                status, err, used = resp.status, "", True
                sc = resp.getheader("Set-Cookie")
                if sc and "shop_session-id" in sc:
                    cookie = sc.split(";")[0]
                    headers["Cookie"] = cookie
                break
            except Exception as e:            # timeouts and connection errors are outcomes, not dropped
                err = type(e).__name__
                conn.close()
                conn = http.client.HTTPConnection(host, port, timeout=timeout); used = False
                # like browsers / standard HTTP clients: one transparent retry on a fresh connection
                # when a reused keep-alive connection was closed before any response
                if attempt == 0 and reused and isinstance(e, STALE):
                    retried = 1
                    continue
                break
        end = time.monotonic()
        with lock:
            rows.append((idx, task, round(offset, 4), round(start - t0, 4), round(end - t0, 4),
                         round(end - (t0 + offset), 4), status, err, retried))


def run(rates, slot_seconds, out, *, host="localhost", port=30080, workers=96, timeout=5.0, seed=1, t0_wall=None):
    """t0_wall: wall-clock time of slot 0 (shared with the maintainer); default 1 s from now."""
    plan = schedule(rates, slot_seconds, seed)
    q, rows, lock = queue.Queue(), [], threading.Lock()
    t0 = time.monotonic() + (1.0 if t0_wall is None else t0_wall - time.time())
    threads = [threading.Thread(target=worker, args=(host, port, timeout, q, rows, lock, seed * 1000 + i, t0), daemon=True)
               for i in range(workers)]
    for th in threads:
        th.start()
    for i, (offset, task) in enumerate(plan):
        delay = t0 + offset - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        q.put((i, offset, task))
    for _ in threads:
        q.put(None)
    for th in threads:
        th.join()
    rows.sort()
    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["idx", "task", "offset_s", "start_s", "end_s", "latency_from_schedule_s", "status", "error", "retried_stale"])
        w.writerows(rows)
    return len(plan)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--rates", required=True, help="JSON list of request rates (req/s) per compressed slot")
    ap.add_argument("--slot-seconds", type=float, default=300 / 288)
    ap.add_argument("--out", required=True)
    ap.add_argument("--workers", type=int, default=96)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    n = run(json.load(open(a.rates)), a.slot_seconds, a.out, workers=a.workers, seed=a.seed)
    print("offered", n)
