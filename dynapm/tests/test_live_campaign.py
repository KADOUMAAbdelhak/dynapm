"""Live campaign schedule (live/campaign.py)."""
import json
from collections import Counter
from pathlib import Path

from live.campaign import plan

D = json.loads((Path(__file__).resolve().parents[2] / "configs/dynapm_v2_live_campaign.json").read_text())


def test_schedule_complete_paired_and_balanced():
    s = plan(D)
    assert len(s) == 60 and [r["index"] for r in s] == list(range(60))
    blocks = {}
    for r in s:
        blocks.setdefault((r["rep"], r["segment"]), []).append(r)
    assert len(blocks) == 20
    for (rep, seg), b in blocks.items():
        assert sorted(x["method"] for x in b) == sorted(D["methods"]["order_base"])
        assert len({x["seed"] for x in b}) == 1                                  # paired arrivals
        assert [x["index"] for x in b] == list(range(b[0]["index"], b[0]["index"] + 3))   # contiguous
    pos = Counter((r["method"], r["index"] % 3) for r in s)
    assert all(v in (6, 7) for v in pos.values()) and len(pos) == 9              # Latin-square balance
    seeds = Counter(r["seed"] for r in s)
    assert len(seeds) == 20
