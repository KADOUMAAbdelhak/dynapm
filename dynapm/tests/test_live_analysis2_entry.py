from live.analyze_campaign2_entry import normalise


def test_normalise_restart_lists():
    m = {"summary": {"container_restarts": {"recommendationservice": [2, "Error"], "adservice": 1}}, "run": {}}
    assert normalise(m)["summary"]["container_restarts"] == {"recommendationservice": 2, "adservice": 1}


def test_normalise_leaves_other_json():
    assert normalise({"windows": [1, 2]}) == {"windows": [1, 2]}
    assert normalise([1, 2]) == [1, 2]
