"""Load generator: a reused connection closed by the server is retried once, other errors are not."""
import csv
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from live import loadgen


class CloseAfterResponse(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"            # client assumes keep-alive; the server then drops the socket

    def _ok(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers()
        self.wfile.write(b"ok"); self.close_connection = True

    do_GET = do_POST = _ok

    def log_message(self, *a):
        pass


def test_stale_keepalive_is_retried_once(tmp_path):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), CloseAfterResponse)
    th = threading.Thread(target=srv.serve_forever, daemon=True); th.start()
    try:
        out = tmp_path / "r.csv"
        n = loadgen.run([20.0] * 3, 1.0, str(out), host="127.0.0.1", port=srv.server_address[1], workers=1, seed=3)
        rows = list(csv.DictReader(open(out)))
    finally:
        srv.shutdown()
    assert n == len(rows) and n > 5
    assert all(r["status"] == "200" and r["error"] == "" for r in rows)
    assert rows[0]["retried_stale"] == "0" and sum(r["retried_stale"] == "1" for r in rows) == n - 1


def test_refused_connection_is_a_failure_without_retry(tmp_path):
    out = tmp_path / "r.csv"
    loadgen.run([5.0] * 2, 1.0, str(out), host="127.0.0.1", port=9, workers=1, seed=1)
    rows = list(csv.DictReader(open(out)))
    assert rows and all(r["status"] == "0" and r["error"] and r["retried_stale"] == "0" for r in rows)


def test_schedule_offers_the_rate_series():
    import numpy as np
    for r in (0.3, 1.2, 5.0, 40.0):
        rates = [r] * 3000
        n = len(loadgen.schedule(rates, 300 / 288, seed=7))
        exp = r * 3000 * 300 / 288
        assert abs(n - exp) < 4 * np.sqrt(exp), (r, n, exp)
    p = loadgen.schedule([0, 0, 10, 0], 1.0, seed=1)
    assert p and all(2.0 <= t < 3.0 for t, _ in p)
