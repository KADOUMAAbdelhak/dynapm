"""Campaign 3 cost-aware placement rule (live/maintainer3.decide) and call-graph gain."""
from live.maintainer3 import PINNED, crossings, decide, gain_per_dependent_request

ORDER = ["frontend", "currencyservice", "productcatalogservice", "cartservice", "redis-cart", "recommendationservice",
         "adservice", "shippingservice", "checkoutservice", "paymentservice", "emailservice"]
CLOUD = {s: "cloud" for s in ORDER}
K0 = {s: 0.0 for s in ORDER}
KBIG = {s: 1e9 for s in ORDER}


def test_crossings_and_gain():
    assert crossings("setCurrency", CLOUD) == 1                     # user (edge) -> frontend (cloud)
    assert crossings("setCurrency", dict(CLOUD, frontend="edge")) == 0
    assert gain_per_dependent_request("frontend", CLOUD, 0.045) < 0        # alone at the edge it adds crossings
    edge = {s: "edge" for s in ORDER}
    assert gain_per_dependent_request("frontend", edge, 0.045) > 0         # with its backends it saves them
    assert gain_per_dependent_request("emailservice", CLOUD, 0.045) < 0    # its caller (checkout) stays in the cloud


def test_pinned_never_moves():
    t, d = decide(ORDER, CLOUD, {s: 0.01 for s in ORDER}, 10.0, K0, 300, 0.045)
    assert all(t[s] == v for s, v in PINNED.items())
    assert "redis-cart" not in d["detail"]


def test_mandatory_evicts_in_reverse_priority_regardless_of_cost():
    tiers = dict(CLOUD, frontend="edge", currencyservice="edge", adservice="edge")
    needs = {s: 0.05 for s in ORDER}
    t, d = decide(ORDER, tiers, needs, 0.1, KBIG, 300, 0.045)
    assert t["adservice"] == "cloud" and t["frontend"] == "edge" and t["currencyservice"] == "edge"
    assert d["detail"]["adservice"]["kind"] == "mandatory"


def test_optional_move_needs_gain_above_cost():
    needs = {s: 0.01 for s in ORDER}
    t_cheap, _ = decide(ORDER, CLOUD, needs, 1.0, K0, 300, 0.045)
    t_dear, d = decide(ORDER, CLOUD, needs, 1.0, KBIG, 300, 0.045)
    assert t_cheap["frontend"] == "edge"
    assert all(v == "cloud" for v in t_dear.values())
    assert d["detail"]["frontend"]["move"] is False


def test_optional_respects_capacity_and_priority():
    needs = {s: 0.04 for s in ORDER}
    for cap in (0.1, 0.2, 0.3, 1.0):
        t, d = decide(ORDER, CLOUD, needs, cap, K0, 300, 0.045)
        on_edge = [s for s in ORDER if t[s] == "edge"]
        assert sum(needs[s] for s in on_edge) <= cap + 1e-9
        greedy = [s for s in ORDER if s not in PINNED][:int(round(cap / 0.04 + 1e-9))]
        assert set(on_edge) <= set(greedy)                                  # only from the capacity-fit set


def test_small_edge_set_that_adds_crossings_is_not_moved():
    t, d = decide(ORDER, CLOUD, {s: 0.04 for s in ORDER}, 0.1, K0, 300, 0.045)
    assert all(v == "cloud" for v in t.values()) and set(d["dropped"]) == {"frontend", "currencyservice"}


def test_edge_services_are_not_moved_to_cloud_for_gain():
    tiers = dict(CLOUD, emailservice="edge")
    t, _ = decide(ORDER, tiers, {s: 0.01 for s in ORDER}, 1.0, KBIG, 300, 0.045)
    assert t["emailservice"] == "edge"
