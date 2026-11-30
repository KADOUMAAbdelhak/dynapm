"""Entry point for the campaign 2 analysis (live/analyze_campaign2.py, frozen and unchanged).

The only change: campaign 2 manifests record a container restart as {service: [count, reason]}, while the
campaign 1 run_metrics (live/analyze_campaign.py, frozen and unchanged) adds up plain counts
({service: count}); campaign 1 had no restarts, so this was never exercised. The manifests are read with
the list values replaced by their count before run_metrics sees them. This affects only the descriptive
container_restarts column; no endpoint, estimate or test changes. Added 30 Nov 2026 after the analysis
crashed on the first manifest with a restart and before any output existed.

  python live/analyze_campaign2_entry.py --campaign results/live/campaign2/main --out results/live/campaign2/analysis/v1
"""
from __future__ import annotations

import json, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import live.analyze_campaign as A                                           # noqa: E402
import live.analyze_campaign2 as A2                                         # noqa: E402


def normalise(obj):
    """{service: [count, reason]} -> {service: count} in a manifest's summary.container_restarts."""
    if isinstance(obj, dict) and isinstance(obj.get("summary"), dict):
        cr = obj["summary"].get("container_restarts")
        if isinstance(cr, dict):
            obj["summary"]["container_restarts"] = {s: (v[0] if isinstance(v, list) else v) for s, v in cr.items()}
    return obj


class _Json:
    """json for live/analyze_campaign.py with manifests normalised on load."""
    def __getattr__(self, name):
        return getattr(json, name)

    @staticmethod
    def loads(s, *a, **k):
        return normalise(json.loads(s, *a, **k))


def main():
    A.json = _Json()
    A2.main()
    out = Path(sys.argv[sys.argv.index("--out") + 1])
    res = json.loads((out / "analysis.json").read_text())
    res["source"]["entry_script_sha256"] = A.sha(__file__)
    res["source"]["entry_note"] = ("run via live/analyze_campaign2_entry.py: restart lists [count, reason] read as counts "
                                   "(descriptive container_restarts column only)")
    (out / "analysis.json").write_text(json.dumps(res, indent=1, default=float))


if __name__ == "__main__":
    main()
