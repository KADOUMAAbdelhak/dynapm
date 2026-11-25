"""Google 2019 cells e/g -> DynAPM v2 instance arrays, through the validated stage path.

Entities, canonical rows, thresholds, reads and truth come from the existing frozen
Google stage loader (`load_stage_inputs`, `prepare_google_inputs`), which enforces the
completed-slot availability clock: an observation is labelled by its closing slot q and is
visible from q (its source interval ends at or before q). Arrays therefore index values by
q, exactly as the stage path does; the stream starts at the first streaming q (the anchor).
Resource values stay in request-normalised ratio units.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pandas as pd

from dynapm.v2.arrays import build_arrays


def stage(repo: Path, cell: str) -> dict:
    from dynapm.experiments.google_replication import load_stage_inputs
    from dynapm.experiments.google_staged_design import frozen_design
    import json
    design = frozen_design(repo)
    bp = Path(repo) / design["stages"]["A" if cell == "e" else "B"]["binding_path"]
    cohort = Path(repo) / json.loads(bp.read_text())["cohort_path"]
    return load_stage_inputs(repo, cell, cohort)


def entity_frames(bound):
    from dynapm.experiments.google_replication import _entity_frames
    return _entity_frames(bound)


def entity_key(cell, entity) -> tuple:
    return (f"google-{cell}", f"{int(entity['collection_id'])}:{int(entity['instance_index'])}")


def arrays(canonical, cell, entity, bound):
    """InstanceArrays for one Google entity (stream starts at the availability anchor)."""
    from dynapm.experiments.google_replication import prepare_google_inputs, google_config
    key = entity_key(cell, entity)
    inp, _ = prepare_google_inputs(canonical, cell, key[1], google_config(cell, bound["design"]), bound["design"])
    anchor = pd.Timestamp(inp.info["stream_anchor_us"], unit="us")
    if anchor != inp.stream.index[0]:
        raise ValueError("anchor_is_not_first_streaming_slot")
    inp = replace(inp, info=dict(inp.info, bootstrap_end=anchor))
    return build_arrays(inp, key)
