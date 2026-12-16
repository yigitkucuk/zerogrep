"""v0.2 targets, written down after the dev runs and before any held-out v0.2 run.

They were chosen from the dev items only (Pillar 4: the 4 pilot changes plus 12 two-file commits that are
not benchmark items; Pillar 5: the 5 dev rules). Each benchmark copies them into its result file
(`config.v2_targets`), and `scripts/render_readme_tables.py` checks them against the held-out summary, so
a missed target shows up as "no" in the README instead of being quietly dropped.

`kind`: "ratio_min" - new / old at least `value`; "abs_min" / "abs_max" - the new value itself;
"rel_gain_min" - (new - old) / old at least `value`; "rel_cut_min" - (old - new) / old at least `value`.
"""

from __future__ import annotations

P5_TARGETS = [
    {"id": "p5_f1_vs_v1", "metric": "f1", "new": "zerogrep_sweep", "old": "zerogrep", "kind": "ratio_min", "value": 2.0,
     "text": "at least 2x v0.1"},
    {"id": "p5_f1_vs_best", "metric": "f1", "new": "zerogrep_sweep", "old": "best_baseline", "kind": "ratio_min",
     "value": 2.0, "text": "at least 2x the best baseline"},
    {"id": "p5_recall", "metric": "recall", "new": "zerogrep_sweep", "old": "zerogrep", "kind": "abs_min", "value": 0.90,
     "text": "at least 90%"},
    {"id": "p5_latency", "metric": "median_latency_s", "new": "zerogrep_sweep", "old": "zerogrep", "kind": "abs_max",
     "value": 10.0, "text": "at most 10 s per rule"},
]

P4_TARGETS = [
    {"id": "p4_recall", "metric": "file_recall", "new": "zerogrep_v2", "old": "zerogrep", "kind": "rel_gain_min",
     "value": 0.15, "text": "at least +15%"},
    {"id": "p4_all_found", "metric": "all_found_rate", "new": "zerogrep_v2", "old": "zerogrep", "kind": "abs_min",
     "value": 0.50, "text": "at least 50% of changes"},
    {"id": "p4_fast_latency", "metric": "median_latency_s", "new": "zerogrep_v2_fast", "old": "zerogrep",
     "kind": "rel_cut_min", "value": 0.50, "text": "at least 50% faster"},
    {"id": "p4_fast_recall", "metric": "file_recall", "new": "zerogrep_v2_fast", "old": "zerogrep", "kind": "ratio_min",
     "value": 1.0, "text": "not below v0.1"},
    {"id": "p4_fast_precision", "metric": "precision", "new": "zerogrep_v2_fast", "old": "zerogrep", "kind": "ratio_min",
     "value": 1.0, "text": "not below v0.1"},
]
