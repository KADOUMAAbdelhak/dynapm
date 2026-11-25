"""Live maintainer: DynAPM-v2 content computed at `now` from history truncated at `now`
equals the offline gated replay's commit at `now` (causal and aligned with the replay)."""
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from dynapm.v2 import policy as P, simulate as S
from dynapm.v2.arrays import arrays_from_series

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def series():
    from dynapm.scripts.task47_v2_confirmatory import _prepared
    design = json.loads((REPO / "configs/dynapm_v2_frozen_design.json").read_text())
    d = design["data"]["development"]["instances"][0]
    pr = _prepared((d["trace"], str(d["vm_id"])), 1.0)
    a = pr.arr
    end = a.stream_first + 5 * 288
    return design, a.values["cpu"][:end], a.values["mem"][:end], int(a.stream_first)


def test_live_content_equals_offline_gated_commit(series):
    import sys; sys.path.insert(0, str(REPO))
    from live.maintainer import Maintainer
    design, cpu, mem, boot = series
    m = Maintainer.__new__(Maintainer); m.design = design
    full = arrays_from_series(("live", "x"), "2026-01-01", cpu, mem, boot)
    c = design["content_method_dynapm_v2"]; gc = c["gate"]
    pr = P.prepare(full, ewma_half_life_days=c["ewma_half_life_days"])
    cfg = P.GateConfig(K=gc["K_matured_forecasts"], margin=gc["margin"], n_min=gc["n_min"], rule=gc["rule"],
                       per_field=c["per_field"], w_class=gc["w_class"], eps_class=gc["eps_class"], eps_mae=gc["eps_mae"])
    content, _ = P.gate(pr, {n: pr.fixed[n] for n in c["candidates"]}, cfg)
    offline = {int(s): S.to_fields(full, content(s)) for s, _ in pr.commits}
    checked = 0
    for s in list(offline)[::3]:
        cut = arrays_from_series(("live", "x"), "2026-01-01", cpu[:s + 1], mem[:s + 1], boot)
        fields, prov = m.dynapm_v2(cut, s)
        assert prov["source"] == "gated"
        for k in ("cpu_class", "memory_class"):
            assert fields[k] == offline[s][k]
        for k in ("cpu_p95", "mem_p95"):
            assert np.isclose(fields[k], offline[s][k], equal_nan=True)
        checked += 1
    assert checked >= 5
