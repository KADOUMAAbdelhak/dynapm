"""Slot usage from irregular cAdvisor samples (live/telemetry.py)."""
import numpy as np

from live.telemetry import cpu_slots, mem_slots


def test_cpu_constant_rate_irregular_samples():
    ts = np.array([0.0, 1.3, 2.9, 7.4, 8.8, 12.0])
    c = 0.25 * ts                                         # 0.25 cores, sampled irregularly
    out = cpu_slots({("frontend-a-b", "x"): (ts, c)}, np.arange(0.0, 13.0, 1.0))
    np.testing.assert_allclose(out["frontend"][:12], 0.25)


def test_cpu_counter_reset_and_two_pods_add():
    ts = np.arange(0.0, 11.0, 1.0)
    c1 = 0.1 * ts; c1[6:] = 0.1 * (ts[6:] - 6)            # reset at t=6 (counter restarts at 0)
    c2 = 0.3 * ts
    out = cpu_slots({("cartservice-a-b", "1"): (ts, c1), ("cartservice-c-d", "2"): (ts, c2)}, np.arange(0.0, 11.0, 1.0))
    v = out["cartservice"]
    assert abs(v[2] - 0.4) < 1e-9 and abs(v[8] - 0.4) < 1e-9
    assert abs(v[5] - 0.3) < 1e-9                          # reset slot: only the drop is lost, never negative


def test_cpu_outside_span_is_missing():
    ts = np.array([3.0, 4.0, 5.0]); c = ts.copy()
    v = cpu_slots({("adservice-a-b", "x"): (ts, c)}, np.arange(0.0, 8.0, 1.0))["adservice"]
    assert np.isnan(v[:3]).all() and np.allclose(v[3:5], 1.0) and np.isnan(v[5:]).all()


def test_mem_last_sample_with_hold_limit():
    ts = np.array([0.5, 2.5, 30.0]); v = np.array([10.0, 20.0, 30.0])
    out = mem_slots({("redis-cart-a-b", "x"): (ts, v)}, np.arange(0.0, 16.0, 1.0))["redis-cart"]
    assert out[0] == 10.0 and out[2] == 20.0 and out[11] == 20.0 and np.isnan(out[13])
