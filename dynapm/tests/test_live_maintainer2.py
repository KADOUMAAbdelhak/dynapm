"""Campaign 2 maintainer (live/maintainer2.py): option A limits, placement need, move patch."""
from types import SimpleNamespace

from live.maintainer import ServiceState
from live.maintainer2 import Maintainer2, fixed_limits, parser, shipped_limits, sized


def _dep(name, container, req, lim):
    return {"metadata": {"name": name}, "spec": {"template": {"spec": {"containers": [
        {"name": container, "resources": {"requests": req, "limits": lim}}]}}}}


def test_shipped_limits():
    d = {"items": [_dep("frontend", "server", {"cpu": "100m", "memory": "64Mi"}, {"cpu": "200m", "memory": "128Mi"}),
                   _dep("redis-cart", "redis", {"cpu": "70m", "memory": "200Mi"}, {"cpu": "125m", "memory": "256Mi"})]}
    assert shipped_limits(d) == {"frontend": (200.0, 128.0), "redis-cart": (125.0, 256.0)}


def test_fixed_limits_never_below_shipped():
    r = {"cpu": 2.0, "mem": 2.0}
    assert fixed_limits(10, 32, r, (200.0, 128.0)) == (200, 128)          # small request: shipped limit
    assert fixed_limits(150, 100, r, (200.0, 128.0)) == (300, 200)        # above: ratio-scaled
    assert fixed_limits(10, 32, {"cpu": 125 / 70, "mem": 1.28}, (125.0, 256.0)) == (130, 256)   # 125 -> 10 m grid


def _args(**kw):
    a = parser().parse_args(["--context", "c", "--prom", "p", "--history", "h", "--method", "pw-6h", "--t0", "0",
                             "--slots", "1", "--log", "/dev/null", "--headroom", "1.1", "--cpu-min", "10"])
    for k, v in kw.items():
        setattr(a, k, v)
    return a


def test_sized_matches_campaign1_rule():
    a = _args()
    assert sized(a, {"cpu_p95": 2.0, "mem_p95": 100.0 * 40 * 2**20 / 2**30}) == (30, 44)   # 1.1*20 m -> 30; 1.1*40 Mi -> 44
    assert sized(a, {"cpu_p95": 0.1, "mem_p95": 0.0}) == (10, 32)                          # floors


def _m(a):
    m = Maintainer2.__new__(Maintainer2)
    m.a, m.svc, m.ratios, m.lims, m.applied_limits = a, {}, {"frontend": {"cpu": 2.0, "mem": 2.0}}, {"frontend": (200.0, 128.0)}, {}
    m.edge_capacity = a.edge_cpu * a.edge_fill
    return m


def test_need_modes():
    st = ServiceState("frontend", [], [], 0, profile={"cpu_p95": 2.0}, applied=(30, 44))
    assert abs(_m(_args(placement_need="p95")).need(st) - 0.022) < 1e-12
    assert _m(_args(placement_need="request")).need(st) == 0.03


def test_move_patch():
    st = ServiceState("frontend", [], [], 0, applied=(30, 44))
    kind, p = _m(_args(move_template_resources=True)).move_patch(st, "edge")
    assert kind == "strategic"
    c = p["spec"]["template"]["spec"]["containers"][0]
    assert c["name"] == "server" and c["resources"]["requests"] == {"cpu": "30m", "memory": "44Mi"}
    assert c["resources"]["limits"] == {"cpu": "200m", "memory": "128Mi"}
    assert p["spec"]["template"]["spec"]["nodeSelector"] == {"dynapm/tier": "edge"}
    kind, p = _m(_args(move_template_resources=False)).move_patch(st, "cloud")
    assert kind == "merge" and "containers" not in p["spec"]["template"]["spec"]
