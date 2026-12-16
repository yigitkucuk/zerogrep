# Benchmark result files (contract between `benchmarks/`, `dashboard/` and `scripts/`)

Every number shown in `docs/index.html`, `README.md` and `docs/LAUNCH_POST.md` is read from
these files. Nothing is hand-typed. A file that does not exist yet means "not yet measured";
renderers must show that state explicitly and never substitute estimates.

All files share a top-level envelope:

```jsonc
{
  "pillar": 1,                       // 1 | 2 | 3
  "status": "measured",              // "measured" | "partial" | "offline_only"
  "mode": "quick",                   // "quick" | "full"
  "generated_at": "2026-12-11T18:00:00Z",
  "zerogrep_version": "0.2.0",
  "corpus": {
    "repos": [{"name": "fastapi", "url": "...", "ref": "0.115.6", "commit": "<sha>"}],
    "base_sha256": "<sha>",
    "base_tokens_est": 2400000,      // local o200k x calibrated multiplier
    "token_multiplier": 1.08
  },
  "config": {...}                    // model ids, effort, max_tokens, N, etc.
}
```

## `results/pillar1_diff_tail.json`

```jsonc
{
  "pillar": 1,
  "edits": [{"k": 1, "files": ["fastapi/..."], "position": "early|middle|late", "description": "..."}],
  "offline_prefix_analysis": {       // pure local computation (no API): how much of each request is
    "naive_repack": [                // byte-identical to the previous request's prefix
      {"k": 1, "prompt_tokens_est": 2400000, "stable_prefix_tokens_est": 300000, "max_cacheable_pct": 12.5}
    ],
    "diff_tail": [{"k": 1, "prompt_tokens_est": 2401000, "stable_prefix_tokens_est": 2400500, "max_cacheable_pct": 99.98}]
  },
  "turns": [                         // only present when status == "measured" | "partial"
    {"k": 1, "method": "naive_repack", "question": "...", "expected": "...", "answer": "...",
     "correct": true, "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0,
     "reasoning_tokens": 0, "cache_hit_pct": 0.0, "ttft_s": 0.0, "total_s": 0.0, "cost_usd": 0.0,
     "prefix_sha256": "..."}
  ],
  "summary": {
    "naive_repack": {"n": 10, "mean_cache_hit_pct": 0, "mean_ttft_s": 0, "mean_total_s": 0,
                     "total_cost_usd": 0, "correct": 0, "edit_awareness_accuracy": 0.0},
    "diff_tail":    {"...same keys...": 0},
    "cost_reduction_x": 0.0,
    "prefix_sha_identical_all_turns": true
  }
}
```

## `results/pillar2_pr_localization.json`

```jsonc
{
  "pillar": 2,
  "items": [{"id": "pr01", "kind": "pr|control", "commit": "<sha>", "subject": "...", "prompt": "...",
             "gt_files": ["..."], "gt_source_files": ["..."], "zero_keyword_files": ["..."]}],
  "results": [{"item_id": "pr01", "arm": "rag_64k|embed_rag|rg_agent|structural_agent|lsp_agent|repomap_agent|zerogrep",
               "predicted_files": ["..."], "hits": ["..."], "file_recall": 0.5,
               "full_set_recall": false, "zero_keyword_recall": null,
               "citations_total": 4, "citations_verified": 4,
               "abstained_raw": false, "abstained_gated": false, "sufficient_evidence": 0.9,
               "prompt_tokens": 0, "cached_tokens": 0, "cache_hit_pct": 0.0,
               "latency_s": 0.0, "cost_usd": 0.0, "error": null}],
  "summary": {
    "<arm>": {"n_pr": 20, "n_control": 4,
              "file_recall": {"mean": 0.0, "ci95": [0.0, 0.0]},
              "full_set_recall": {"mean": 0.0, "ci95": [0.0, 0.0]},
              "zero_keyword_file_recall": {"mean": 0.0, "ci95": [0.0, 0.0], "n": 0},
              "citation_precision": {"mean": 0.0, "ci95": [0.0, 0.0]},
              "abstention_accuracy_raw": 0.0, "abstention_accuracy_gated": 0.0,
              "mean_cached_pct": 0.0, "mean_latency_s": 0.0, "mean_cost_usd": 0.0}
  }
}
```

## `results/pillar3_live_agent.json` (+ `results/traces/<task_id>__<arm>.json`)

```jsonc
{
  "pillar": 3,
  "executor": {"provider": "anthropic|openai|subq", "model": "...", "modeled_model": "claude-sonnet-5-5"},
  "tasks": [{"id": "h01", "kind": "historical|seam|invariant", "title": "...", "prompt": "...",
             "commit": "<upstream fix sha>", "base_commit": "<its parent>",
             "f2p": ["tests/..::test_x"], "n_f2p": 1,
             "p2p_scope": "tests/ (whole suite)", "n_p2p": 3327, "p2p_in_touched_files": ["..."],
             "validation": {"valid": true, "before_seconds": 0.0, "after_seconds": 0.0, "...": "..."}}],
  "offline_diff_tail": {"h01": {"delta_tokens": 0, "changed_files": 0, "base_tokens": 0}},  // offline_only
  "runs": [{"task_id": "h01", "arm": "A|B|C|D", "passed": true, "f2p_pass": true, "p2p_pass": true,
            "f2p_passed": 1, "f2p_total": 1, "p2p_passed": 3327, "p2p_total": 3327, "broken_tests": [],
            "turns": 0, "tool_calls": 0, "bookkeeping_calls": 0, "retrieval_calls": 0,
            "execution_calls": 0, "bookkeeping_pct": 0.0, "wall_clock_s": 0.0,
            "executor_input_tokens": 0, "executor_cached_input_tokens": 0, "executor_output_tokens": 0,
            "executor_cost_usd": 0.0, "modeled_sonnet_cost_usd": 0.0,
            "savant_prompt_tokens": 0, "savant_cached_tokens": 0, "savant_cached_pct": 0.0,
            "savant_cost_usd": 0.0, "total_cost_usd": 0.0, "unverified_citations_delivered": 0,
            "route_decisions": [{"route": "local_rg|savant_ram", "confidence": 0.0}],
            "trace": "results/traces/h01__A.json", "error": null}],
  "summary": {
    "A": {"n": 10, "pass_at_1": 0.0, "pass_at_1_ci95": [0.0, 0.0], "passed": 0,
          "mean_read_tool_calls": 0.0, "mean_read_tool_calls_ci95": [0.0, 0.0], "bookkeeping_step_pct": 0.0,
          "retrieval_inclusive_step_pct": 0.0, "mean_total_turns": 0.0, "mean_wall_clock_s": 0.0,
          "executor_tokens_used": 0, "savant_cached_pct": null, "total_cost_usd": 0.0,
          "modeled_sonnet_cost_usd": 0.0, "unverified_citations_delivered": 0},
    "B": {}, "C": {}, "D": {},
    "read_call_reduction_pct_C_vs_A": 0.0, "read_call_reduction_pct_B_vs_A": 0.0,
    "read_call_reduction_pct_D_vs_A": 0.0
  }
}
```

Tool categories: `BOOKKEEPING` = rg, find_files, read_file, git_log · `EXECUTION` = edit_file,
run_pytest · `RETRIEVAL` = rag_search, zerogrep_* (reported separately so the bookkeeping
reduction is never inflated by hiding retrieval calls).

Trace file:

```jsonc
{"task_id": "h01", "arm": "C", "title": "...",
 "events": [{"t": 0.0, "turn": 1, "type": "tool_call|tool_result|assistant|pytest|final",
             "tool": "rg", "category": "BOOKKEEPING|EXECUTION|RETRIEVAL|-",
             "summary": "rg 'get_openapi'", "cost_usd_cum": 0.0, "cache_hit_pct": null}],
 "final": {"passed": true, "f2p_pass": true, "p2p_pass": true, "wall_clock_s": 0.0, "total_cost_usd": 0.0}}
```

Pillar 3 grading: after the agent finishes, `tests/` is reset to the base commit (agent test edits
and added test files are discarded), the upstream test files of the fix commit are installed, and
the WHOLE suite runs in a venv built from fastapi's own `uv.lock` at the task base. `passed` = every
F2P test passes AND no other test fails (tests listed in the task's `env_failures`, which fail both
before and after the upstream fix, are excluded) AND at least `n_p2p` non-F2P tests pass.
Task definitions with full validation evidence live in `benchmarks/tasks/pillar3_tasks.json`.

**Arm E (v0.2).** `config.v2_arms` describes it. An arm E run has the same fields as the others, with
`snap_cost_usd` (the cost of its `zerogrep_locate` calls, included in `total_cost_usd`), `savant_*` fields at
zero, and `zerogrep_calls: [{primitive: "locate", cost_usd, latency_s, files_in_tree, files_swept,
snap_input_tokens, snap_calls, files, error}]`. `summary.E` and `summary.read_call_reduction_pct_E_vs_A` are
present only when arm E was run. Arm E is not part of the harness fingerprint, so adding it left the A–D
checkpoint valid.

## `results/pillar4_fresh_repo.json` (`_quick.json` for `--quick`)

```jsonc
{
  "pillar": 4,
  "corpus": {"repos": [{"name": "mcp-python-sdk", "ref": "v2.1.0", "commit": "<sha>"}],
             "holdout_range": "v2.1.0..<sha12>", "zerogrep_scope": "...", "rag_scope": "src/", "agent_scope": "..."},
  "items": [{"id": "w01", "commit": "<sha>", "date": "2026-08-28", "subject": "...", "prompt": "...",
             "gt_files": ["src/..."], "zero_keyword_files": ["src/..."]}],
  "setup": {"<arm>": {"what": "...", "setup_s": 0.0, "cost_usd": 0.0}},   // zerogrep: pack + one uncached call
  "results": [{"item_id": "w01", "arm": "<arm>", "predicted_src_files": ["..."], "hits": ["..."],
               "file_recall": 0.5, "precision": 0.5, "f1": 0.5, "all_found": false, "zero_keyword_recall": null,
               "latency_s": 0.0, "cost_usd": 0.0, "prompt_tokens": 0, "cached_tokens": 0,
               "agent_tool_calls": 0, "agent_tool_calls_by_name": {}}],
  "summary": {"<arm>": {"n": 22, "all_found_rate": {"mean": 0.0, "ci95": [0.0, 0.0]},
                        "file_recall": {...}, "precision": {...}, "f1": {...}, "zero_keyword_recall": {...},
                        "median_latency_s": 0.0, "mean_latency_s": 0.0, "mean_cost_usd": 0.0,
                        "total_cost_usd": 0.0, "mean_tool_calls": null, "setup": {...}}}
}
```

Pillar 4 scoring counts predicted files under `src/` only (every arm is asked for library source
files). `precision` = hits / predicted `src/` files; `all_found` = every answer-key file predicted.
Latency excludes one-time setup, which is reported per arm under `setup`.

Arms added in v0.2: `zerogrep_v2` (Snap skeleton sweep + full-text lenses + one focused Savant read,
unioned) and `zerogrep_v2_fast` (the Snap stages of the same call on their own; its `latency_s` is
scan + skeleton sweep + lens time). Both come from one `locate` call per item, keyed in the
checkpoint by the hash of `zerogrep/tools/locate.py` (`config.locate_fingerprint`).
`config.rerun_after_timer_fix` lists the arms whose records were measured again after the v0.2
client timer fix; `config.v2_targets` holds the targets from `benchmarks/targets.py`.

## `results/pillar5_sweep.json`

```jsonc
{
  "pillar": 5,
  "corpus": {"repos": [{"name": "mcp-python-sdk", "ref": "v2.1.0", "commit": "<sha>"}], "scope": "src/**/*.py at the pin",
             "files": 130, "functions": 1073, "source_tokens_est": 0, "ruff": "ruff 0.17.7"},
  "config": {"selection": "...", "linters": ["..."], "dev_rules": ["ARG001", "..."], "sweep_threshold": 0.5,
             "sweep_fingerprint": "<hash of zerogrep/tools/sweep.py>", "harness_fingerprint": "<hash>",
             "agent_max_search_turns": 8, "long_agent_max_search_turns": 32, "v2_targets": [{...}]},
  "items": [{"id": "BLE001", "name": "blind-except", "linter": "flake8-blind-except", "split": "dev|test",
             "prompt": "<Ruff's documentation of the rule + option defaults>", "n_violations": 14,
             "share_in_functions": 1.0,   // share of the rule's violations that sit inside a function
             "gt_sites": ["src/pkg/mod.py::Class.method@120"], "gt_files": ["src/pkg/mod.py"]}],
  "setup": {"<arm>": {"what": "...", "setup_s": 0.0}},
  "results": [{"item_id": "BLE001", "arm": "<arm>", "sites": [{"file": "...", "function": "...", "line": 0}],
               "n_reported": 0, "tp": 0, "fp": 0, "fn": 0, "unresolved": 0, "precision": 0.0, "recall": 0.0, "f1": 0.0,
               "file_recall": 0.0, "file_precision": 0.0, "latency_s": 0.0, "cost_usd": 0.0,
               // agents: "agent_tool_calls", "agent_turns", "agent_error"
               // zerogrep_sweep: "functions_judged", "functions_answered", "snap_calls", "snap_questions",
               //                 "snap_tokens", "sweep_errors", "scores": [{"site", "snap", "confirmed"}]
               "fatal": false}],
  "summary": {"<arm>": {"n": 19, "errors": 0, "f1": {"mean": 0.0, "ci95": [0.0, 0.0]}, "precision": {...},
                        "recall": {...}, "rules_recall_90": {...}, "micro": {"tp": 0, "fp": 0, "fn": 0, "f1": 0.0},
                        "file_recall": {...}, "file_precision": {...}, "median_latency_s": 0.0,
                        "mean_latency_s": 0.0, "mean_cost_usd": 0.0, "mean_tool_calls": null,
                        "mean_functions_judged": null, "setup": {...}}},
  "summary_scope": "test split",          // `summary` = the held-out rules only
  "summary_dev": {...}, "summary_all": {...}
}
```

Pillar 5 scoring is at function level. A site key is `file::qualname@def_line`. A reported site counts
for the function in that file with that name (the one containing or nearest to the reported line when
several share it), else for the innermost function containing the reported line; a site that resolves
to nothing is a false positive. Scores are macro-averaged over rules; `micro` pools the counts.
`rules_recall_90` is the share of rules on which an arm found at least 90% of the flagged functions.
A run that raised (`fatal`) is counted under `errors` and left out of the means.

## `results/public_swebench_lite.json`

Written by `benchmarks/public_swebench_loc.py --split test` (dev and ablation runs go to `.bench_cache/scratch/`).
Protocol and published reference numbers: `docs/PUBLIC_BENCHMARKS.md`.

```jsonc
{
  "pillar": "public_swebench_lite", "status": "measured|partial", "mode": "test",
  "config": {"dataset": "princeton-nlp/SWE-bench_Lite", "split": "test", "instances": 300, "limit": null,
             "arms": ["bm25", "zerogrep_locate", "zerogrep_routed"], "variant": "hybrid|nohybrid",
             "harness_fingerprint": "<hash of locate.py, sweep.py, lexical.py, skeleton.py + task text>",
             "router_fingerprint": "<hash of adjudicator.py>", "task_template": "...", "ks": [1, 3, 5, 10],
             "candidate_rule": "...", "instances_in_flight": 2, "shuffle_seed": 0},
  "runs": [{"instance_id": "django__django-11099", "repo": "django/django", "arm": "<arm>", "gold": ["path.py"],
            "ranked": ["<up to 10 paths, best first>"], "rank": 1, "acc@1": true, "acc@3": true, "acc@5": true,
            "acc@10": true, "rr": 1.0, "files_total": 820, "gold_is_candidate": true, "latency_s": 0.0,
            "cost_usd": 0.0, "error": null,
            // zerogrep_locate: "selected", "snap_calls", "snap_input_tokens", "timings", "nominated_by",
            //                  "candidate_scores"
            // zerogrep_routed: "route", "route_confidence", "route_reason", "route_used_model"
            }],
  "summary": {"<arm>": {"n": 300, "errors": 0, "acc@1": 0.0, "acc@3": 0.0, "acc@5": 0.0, "acc@10": 0.0,
                        "mrr@10": 0.0, "median_latency_s": 0.0, "mean_cost_usd": 0.0, "total_cost_usd": 0.0,
                        "mean_candidate_files": 0.0, "mean_snap_input_tokens": 0,
                        "by_repo": {"django/django": {"n": 114, "acc@1": 0.0, "acc@5": 0.0}},
                        "patch_edits_existing_function": {"n": 274, "acc@1": 0.0, "...": "same fields"},
                        // zerogrep_routed only: "routed_to_locate", "routes": {"locate": 300}
                        }}
}
```

`acc@k` is true when every gold file is within the first k ranked files (Lite has one gold file per issue).
A run with `error` is a miss in the summary and is not checkpointed. In `zerogrep_routed`, a query the router
does not send to `locate` is a miss whatever `locate` would have returned.

## `results/public_contextbench.json`

Written by `benchmarks/public_contextbench.py --split test`.

```jsonc
{
  "pillar": "public_contextbench", "status": "measured|partial", "mode": "test",
  "config": {"dataset": "Contextbench/ContextBench", "config": "contextbench_verified", "tasks": 500, "limit": null,
             "arms": ["bm25", "zerogrep_locate"], "harness_fingerprint": "<hash>", "level": "file",
             "bm25_return_k": 5, "sweep_max_files": 1500, "candidate_rule": "...", "tasks_in_flight": 2},
  "runs": [{"instance_id": "...", "repo": "cli/cli", "language": "go", "source": "Multi|Verified|Poly|Pro",
            "arm": "<arm>", "gold": ["<gold files>"], "returned": ["<the answer>"], "ranked": ["<top 10>"],
            "recall": 0.0, "precision": 0.0, "f1": 0.0, "recall@5": 0.0, "recall@10": 0.0, "hit@1": false,
            "gold_n": 3, "returned_n": 4, "gold_indexable": 1.0, "files_total": 0, "latency_s": 0.0,
            "cost_usd": 0.0, "error": null,
            // zerogrep_locate: "files_swept", "gold_swept", "snap_calls", "snap_input_tokens", "timings"
            }],
  "summary": {"<arm>": {"n": 500, "errors": 0, "recall": 0.0, "precision": 0.0, "f1": 0.0, "recall@5": 0.0,
                        "recall@10": 0.0, "hit@1": 0.0, "mean_returned_files": 0.0, "mean_gold_files": 0.0,
                        "gold_files_indexable": 0.0, "median_latency_s": 0.0, "mean_cost_usd": 0.0,
                        "median_files_in_repo": 0, "gated_tasks": 0, "mean_snap_input_tokens": 0,
                        "by_language": {"go": {"n": 40, "recall": 0.0, "precision": 0.0, "f1": 0.0, "...": 0}},
                        "by_source": {"Multi": {"...": 0}}}}
}
```

Recall, precision and F1 are computed per task over files and then averaged (macro). `returned` is what the arm
hands back: for `zerogrep_locate` the files `locate` selects, for `bm25` its first five. `gold_indexable` is the
share of a task's gold files that exist at the base commit and pass ZeroGrep's own file rules.

## `results/router_bench.json`

Written by `benchmarks/router_bench.py --split test`.

```jsonc
{
  "pillar": "router", "status": "measured", "mode": "test",
  "config": {"split": "test", "router_fingerprint": "<hash of adjudicator.py>",
             "routes": ["local_rg", "ast_grep", "locate", "sweep", "savant_ram"], "templates": {...}},
  "rows": [{"id": "pillar4:<item>", "label": "locate", "source": "pillar4|pillar2|pillar3|pillar5|swebench_lite|templated",
            "synthetic": false, "query": "<first 300 chars>", "route": "locate", "correct": true,
            "confidence": 0.97, "probabilities": {"local_rg": 0.0, "locate": 0.97, "sweep": 0.0, "savant_ram": 0.03},
            "used_snap": true, "latency_s": 0.25, "reason": "Snap choice"}],
  "summary": {"n": 0, "accuracy": 0.0, "accuracy_real_queries": 0.0, "n_real_queries": 0,
              "by_label": {"locate": {"n": 0, "accuracy": 0.0}}, "by_source": {...},
              "confusion": {"<label>": {"<route>": 0}}, "model_calls": 0, "no_model_call": 0,
              "median_latency_s": 0.0, "usd_per_model_decision": 0.0}
}
```

`synthetic` rows are templated queries about sampled function names; `accuracy_real_queries` leaves them out.
SWE-bench Lite rows are the routing decisions stored by the public benchmark's own run, merged in when the
router code has not changed since (same `router_fingerprint`).

## Additions to the pillar files in v0.2

- `results/pillar4_fresh_repo.json` → `first_run: {summary, note}`: the first runs of the arms listed in
  `config.rerun_after_timer_fix`, kept from the checkpoint. Their seconds are wrong (the timer bug); recall,
  precision and cost are as measured. The README prints both recalls, because they differ.
- `results/pillar2_pr_localization.json` → the same `first_run: {summary, note}` for its two RAG arms, and
  `config.workers: {zerogrep, other_arms}`, the number of calls each kind of arm kept in flight.
- `results/pillar3_live_agent.json` → `summary.E` and `summary.read_call_reduction_pct_E_vs_A` (the v0.2 arm).

## `results/router_baselines.json`

Other routers on the 396 queries of `router_bench.json` (`python -m benchmarks.router_baselines`).
`summary.<arm>` for `always_locate`, `keyword_rules`, `snap_choice`, `savant_llm`: `n`, `correct`, `accuracy`,
`accuracy_real_queries`, `by_label`, `model_calls`, `median_latency_s` (model arms only),
`usd_per_1000_decisions`, `errors` (a failed call counts as a wrong decision). `rows[]`: one per arm and query
with `route`, `correct`, `latency_s`, `cost_usd`. ZeroGrep's own router is not in this file.

## `results/public_contextbench_precise.json`

`locate --precise` on ContextBench (`python -m benchmarks.public_contextbench_precise --split test --policy P`).
The Snap ranking is read from `public_contextbench.json`; only the Savant read is new.
`config`: `policy` (chosen on dev), `policies`, `source_run`, `source_fingerprint`, `fingerprint` (hash of
`zerogrep/tools/narrow.py`), `candidates_read`, `reads_in_flight`, `reads_failed_or_cut_off`.
`summary.zerogrep_precise`: the same fields as `public_contextbench.json`'s arms, plus `fell_back` (tasks that
returned the stored default answer) and `recall_gold_ge4`. `default`: the stored default answer's scores on the
same tasks. `runs[]`: per task `returned`, `recall`, `precision`, `f1`, `locate_latency_s`, `narrow_latency_s`,
`latency_s` and `cost_usd` (both calls), `narrow: {edit, context, shown, listed, usage, cut_off}`, `fell_back`,
`narrow_error`.
- `results/pillar5_sweep.json` → every arm's `summary.<arm>.micro.f1` is rendered as "Pooled F1".
- `results/router_bench.json` → `summary.timed_decisions`: the decisions timed by the router benchmark itself
  (rows merged from the SWE-bench Lite run carry `latency_s: null` and are left out of the median).
