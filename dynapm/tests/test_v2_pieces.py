"""Cutting the confirmatory modern-baseline runs into pieces (task52 --group/--fold, --chunk, merge)
must neither drop nor duplicate work: FM chunks partition the served items, and the train pieces
cover exactly the (group, fold) pairs that serve a scoped instance."""
from types import SimpleNamespace

from dynapm.scripts import task52_v2_baselines as T52


def _items():
    return [SimpleNamespace(key=(g, f"vm{k}"), group=g, fold=k % 5) for g in ("A", "B") for k in range(12)]


def test_fm_chunks_partition_the_served_items():
    items = _items()
    for n in (1, 3, 5, 10):
        got = [it.key for i in range(n) for it in T52.fm_chunk(items, f"{i}/{n}")]
        assert sorted(got) == sorted(it.key for it in items) and len(got) == len(set(got))
    assert [it.key for it in T52.fm_chunk(items, None)] == sorted(it.key for it in items)


def test_train_pieces_cover_exactly_the_served_folds():
    items = _items()
    keys = {it.key for it in items if not (it.group == "B" and it.fold == 2)}
    pieces = T52.train_pieces(items, keys)
    assert ("B", 2) not in pieces and len(pieces) == 9 and len(set(pieces)) == 9
    assert {(it.group, it.fold) for it in items if it.key in keys} == set(pieces)
