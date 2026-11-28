"""Campaign 2 calibration helpers (live/calibrate2.py)."""
import json

from live.analyze_campaign import integrate
from live.calibrate2 import edge_budget, edge_checks, request_steps2


def test_request_steps2_move_with_template():
    shipped = {"a": (100.0, 64.0)}
    ev = [{"event": "resize", "service": "a", "ok": True, "cpu_m": 10, "mem_mi": 32, "wall": 10.0},
          {"event": "move", "service": "a", "ok": True, "ready_s": 5.0, "wall": 40.0, "template_resources": True,
           "template_cpu_m": 10, "template_mem_mi": 32},
          {"event": "move", "service": "a", "ok": True, "ready_s": 5.0, "wall": 80.0, "template_resources": False}]
    st = request_steps2(ev, shipped, 0.0)["a"]
    # 0-10: 100, 10-75: 10 (template pod also 10), 75-100: shipped 100
    assert integrate(st, 0.0, 100.0, 1) == 100 * 10 + 10 * 65 + 100 * 25


def _write(tmp_path, events):
    (tmp_path / "maintainer.jsonl").write_text("\n".join(json.dumps(e) for e in events))
    return tmp_path


def test_edge_budget(tmp_path):
    d = _write(tmp_path, [{"event": "placement", "demand_total": x} for x in (0.4, 0.5, 0.6)])
    eb = edge_budget(d)
    assert eb["demand_median"] == 0.5 and abs(eb["budget"] - 0.25) < 1e-12 and eb["edge_cpu"] == 0.28   # 0.2778 up


def test_edge_checks(tmp_path):
    d = _write(tmp_path, [{"event": "move", "service": "frontend", "to": "edge", "ok": True, "slot": 72},
                          {"event": "move", "service": "cartservice", "to": "edge", "ok": True, "slot": 144},
                          {"event": "move", "service": "cartservice", "to": "cloud", "ok": True, "slot": 288}])
    ec = edge_checks(d)
    assert ec["n_on_cloud"] == 10 and ec["late_moves"] == 2 and ec["failed_moves"] == 0
