"""Amendment 2: the descriptive oracle (dynapm/v2/oracle.py) bounds every single candidate."""
from dynapm.v2 import policy as P, simulate as S
from dynapm.tests.test_v2_causal import pair  # noqa: F401  (module fixture)


def test_oracle_is_never_worse_than_any_single_candidate(pair):
    """Amendment 2: the descriptive oracle bounds every only:<candidate> method on every field."""
    from dynapm.v2 import oracle as O
    a, _, _ = pair
    pa = P.prepare(a, ewma_half_life_days=1.0)
    fc = {n: pa.fixed[n] for n in ("persist", "weekly", "blend", "ewma")}
    o = O.oracle_scores(pa, fc)
    for f in fc.values():
        s = S.score(pa.arr, P.single_replay(pa, f))
        assert o["cpu_class_accuracy"] >= s["cpu_class_accuracy"] - 1e-12
        assert o["memory_class_accuracy"] >= s["memory_class_accuracy"] - 1e-12
        assert o["cpu_p95_mae"] <= s["cpu_p95_mae"] + 1e-12
        assert o["mem_p95_mae"] <= s["mem_p95_mae"] + 1e-12
    one = O.oracle_scores(pa, {"persist": fc["persist"]})
    ref = S.score(pa.arr, P.single_replay(pa, fc["persist"]))
    assert all(abs(one[k] - ref[k]) < 1e-12 for k in one)      # one candidate: oracle == that candidate
