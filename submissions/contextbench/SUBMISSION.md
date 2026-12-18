# ContextBench Submission — ZeroGrep (`subq-savant-1.4` + `subq-snap-1.3`)

- **System:** ZeroGrep (`locate --precise` + Gate-1-grounded Savant span extraction + Snap 1.3 ordinal span skimmer `min_score=1.2`)
- **Models:** SubQ Snap 1.3 (`subq-snap-1.3`, file triage + ordinal span skimmer) + SubQ Savant 1.4 (`subq-savant-1.4`, `--precise` `k=7` rerank over top 16 files + span extraction)
- **Dataset:** `Contextbench/ContextBench`, `contextbench_verified` (`500` tasks, `58` repositories, `8` languages)
- **Evaluator:** Official unmodified [`EuniAI/ContextBench`](https://github.com/EuniAI/ContextBench) (`python -m contextbench.evaluate` + `python -m contextbench.process_trajectories validate`)
- **Prediction file:** `submissions/contextbench/zerogrep_savant14_snap13.pred.jsonl` (`500` lines, schema validation: **PASSED**)
- **Raw evaluator output:** `results/contextbench_official_eval.jsonl` (`500/500` valid, `0` errors)
- **Aggregated JSON:** `results/public_contextbench_official.json`
- **Track / Honest Scope:** Pure retrieval track (`model_patch: ""`, zero execution, zero Docker, single-step context delivery). For the full issue-resolution agent leaderboard (with Resolve Rate), see **Full Docker Agent Rollout** below (`submissions/contextbench/run_full_agent.py`).

## Official `EuniAI/ContextBench` Scores (`500/500` Tasks)

| Granularity | Macro Coverage | Macro Precision | Macro F1 (95% CI) | Micro Coverage | Micro Precision | Micro F1 | AUC-Coverage | Redundancy |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **File** | 0.6743 | 0.8197 | **0.6819** [0.6574–0.7073] | 0.4439 | 0.7423 | 0.5556 | 0.6743 | 0.000 |
| **Symbol / Def** | 0.6172 | 0.4871 | **0.4525** [0.4302–0.4743] | 0.4131 | 0.3953 | 0.4040 | 0.6172 | 0.000 |
| **Span (IoU)** | 0.5617 | 0.4877 | **0.4099** [0.3858–0.4338] | 0.3845 | 0.3401 | 0.3609 | 0.5617 | 0.000 |
| **Line** | 0.5630 | 0.4740 | **0.4049** [0.3806–0.4278] | 0.3650 | 0.3383 | 0.3511 | 0.5630 | 0.000 |

- **Gate 1 Grounding (disk verification + AST/outline function-boundary snapping):** `8,044` raw Savant spans → `7,775` exact, `16` re-anchored (`shifted`), **`253` quarantined (`stripped`)** (`96.85%` raw grounding rate), **`0` ungrounded spans delivered** (`1` whole-file fallback).
- **Snap 1.3 Ordinal Span Skimmer (`min_score = 1.2`, pre-registered strictly on held-out `dev30`, `0` overlap with `test 500`):** trimmed `4,419 → 3,093` delivered spans (`-30.0%`) and `160,621 → 125,287` delivered lines (`-22.0%`), verified strict subset (`file_diffs=0, extra_lines=0`), lifting Line F1 `0.4007 → 0.4049`, Span F1 `0.4074 → 0.4099`, and Symbol F1 `0.4408 → 0.4525` for `$0.5050` total (`$0.00101/task`, `0` Savant calls, `0` errors).
- **Total End-to-End Cost:** `$25.36 + $0.505 = $25.87` (`$0.0517/task` across Stage 1 `locate` + Stage 2 `--precise` `k=7` + span extraction + Snap 1.3 span skimmer).

### Breakdown by Language (Macro F1)

| Language | Tasks | File F1 | Symbol F1 | Span F1 | Line F1 |
|---|---:|---:|---:|---:|---:|
| python | 266 | 0.7452 | 0.4938 | 0.4696 | 0.4650 |
| typescript | 66 | 0.6219 | 0.3801 | 0.3166 | 0.3191 |
| javascript | 60 | 0.5192 | 0.4264 | 0.4245 | 0.4159 |
| go | 40 | 0.7175 | 0.4849 | 0.3758 | 0.3611 |
| c | 23 | 0.5873 | 0.3476 | 0.2652 | 0.2691 |
| rust | 20 | 0.8163 | 0.4687 | 0.3500 | 0.3405 |
| java | 15 | 0.4280 | 0.2967 | 0.2246 | 0.2137 |
| cpp | 10 | 0.5588 | 0.2987 | 0.2196 | 0.2082 |

### Breakdown by Source Subset (Macro F1)

| Source | Tasks | File F1 | Symbol F1 | Span F1 | Line F1 |
|---|---:|---:|---:|---:|---:|
| Verified | 174 | 0.7949 | 0.4936 | 0.4925 | 0.4841 |
| Multi | 156 | 0.6264 | 0.3633 | 0.2865 | 0.2777 |
| Poly | 116 | 0.6419 | 0.4882 | 0.4353 | 0.4384 |
| Pro | 54 | 0.5641 | 0.5006 | 0.4456 | 0.4451 |

## Reproduce Official Validation & Scoring

```bash
git clone https://github.com/EuniAI/ContextBench.git /tmp/ContextBench
cd /tmp/ContextBench
python -m contextbench.process_trajectories validate /path/to/zerogrep/submissions/contextbench/zerogrep_savant14_snap13.pred.jsonl
python -m contextbench.evaluate \
  --gold data/contextbench_verified.parquet \
  --pred /path/to/zerogrep/submissions/contextbench/zerogrep_savant14_snap13.pred.jsonl \
  --out /tmp/zerogrep_official_eval.jsonl
```

## Full Docker Agent Rollout (for Main Agent Leaderboard + Resolve Rate)

```bash
uv run python submissions/contextbench/run_full_agent.py --preflight
make submit-contextbench-agent
```

---

## Ready-to-File GitHub Issue / PR Body for `EuniAI/ContextBench`

```markdown
### Submission: ZeroGrep (`subq-savant-1.4` + `subq-snap-1.3`) — ContextBench Verified (500 tasks)

- **System:** ZeroGrep (SubQ Snap 1.3 file triage + SubQ Savant 1.4 `--precise` `k=7` rerank over top 16 files + Gate-1-grounded span extraction + Snap 1.3 ordinal span skimmer `min_score=1.2` pre-registered on held-out `dev30`)
- **Repository:** https://github.com/yigitkucuk/zerogrep
- **Track:** Pure retrieval (`model_patch: ""`, single-shot, zero execution / zero Docker). Full Docker `mini-swe-agent + ZeroGrep` harness is included at `submissions/contextbench/run_full_agent.py`.
- **Dataset:** `contextbench_verified` (`500/500` instances, `0` errors)
- **Schema check:** `python -m contextbench.process_trajectories validate submissions/contextbench/zerogrep_savant14_snap13.pred.jsonl` → **PASSED**

#### Official `contextbench.evaluate` Results (500/500)

| Granularity | Macro Cov | Macro Prec | Macro F1 (95% CI) | Micro Cov | Micro Prec | Micro F1 | AUC-Cov | Redundancy |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| File | 0.6743 | 0.8197 | 0.6819 [0.6574–0.7073] | 0.4439 | 0.7423 | 0.5556 | 0.6743 | 0.000 |
| Symbol | 0.6172 | 0.4871 | 0.4525 [0.4302–0.4743] | 0.4131 | 0.3953 | 0.4040 | 0.6172 | 0.000 |
| Span | 0.5617 | 0.4877 | 0.4099 [0.3858–0.4338] | 0.3845 | 0.3401 | 0.3609 | 0.5617 | 0.000 |
| Line | 0.5630 | 0.4740 | 0.4049 [0.3806–0.4278] | 0.3650 | 0.3383 | 0.3511 | 0.5630 | 0.000 |

- **Gate 1 grounding + skimmer:** `7,775` exact + `16` shifted, `253` stripped, `0` ungrounded delivered; Snap 1.3 ordinal skimmer trimmed `4,419 → 3,093` spans (`160,621 → 125,287` lines, `file_diffs=0`).
- **Cost:** `$0.0517/task` (`$25.87` total across all 500 tasks).
- **Artifacts:** `submissions/contextbench/zerogrep_savant14_snap13.pred.jsonl` and `results/contextbench_official_eval.jsonl` in `https://github.com/yigitkucuk/zerogrep`.
```
