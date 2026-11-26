"""Burstable sizing: limits keep the shipped limit/request ratio (live/maintainer.py)."""
from live.maintainer import burstable_limits, cpu_m, mem_mi, shipped_ratios


def _dep(name, container, req, lim):
    return {"metadata": {"name": name}, "spec": {"template": {"spec": {"containers": [
        {"name": "istio-proxy", "resources": {"requests": {"cpu": "1", "memory": "1Gi"}, "limits": {"cpu": "1", "memory": "1Gi"}}},
        {"name": container, "resources": {"requests": req, "limits": lim}}]}}}}


def test_quantities():
    assert cpu_m("200m") == 200 and cpu_m("1") == 1000 and cpu_m("0.5") == 500
    assert mem_mi("64Mi") == 64 and mem_mi("1Gi") == 1024 and mem_mi("2048Ki") == 2 and mem_mi(str(2**21)) == 2


def test_ratios_from_shipped_templates():
    deps = {"items": [_dep("adservice", "server", {"cpu": "200m", "memory": "180Mi"}, {"cpu": "300m", "memory": "300Mi"}),
                      _dep("redis-cart", "redis", {"cpu": "70m", "memory": "200Mi"}, {"cpu": "125m", "memory": "256Mi"})]}
    r = shipped_ratios(deps)
    assert abs(r["adservice"]["cpu"] - 1.5) < 1e-12 and abs(r["adservice"]["mem"] - 300 / 180) < 1e-12
    assert abs(r["redis-cart"]["cpu"] - 125 / 70) < 1e-12 and abs(r["redis-cart"]["mem"] - 1.28) < 1e-12


def test_limits_scale_and_round_up():
    assert burstable_limits(50, 32, {"cpu": 2.0, "mem": 2.0}) == (100, 64)          # exact products are not bumped
    assert burstable_limits(50, 44, {"cpu": 1.5, "mem": 300 / 180}) == (80, 76)      # 75 -> 80 m, 73.3 -> 76 Mi
    lc, lm = burstable_limits(70, 200, {"cpu": 125 / 70, "mem": 1.28})
    assert lc == 130 and lm == 256
