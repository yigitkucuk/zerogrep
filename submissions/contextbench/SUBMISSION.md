# ContextBench Submission — ZeroGrep (`subq-savant-1.4` + `subq-snap-1.3`)

- **System:** ZeroGrep (`locate --precise` + Gate-1-grounded Savant span extraction)
- **Models:** SubQ Snap 1.3 (`subq-snap-1.3`, file triage) + SubQ Savant 1.4 (`subq-savant-1.4`, `--precise` rerank + span extraction)
- **Dataset:** `Contextbench/ContextBench`, `contextbench_verified` (`500` tasks, `58` repositories, `8` languages)
- **Evaluator:** Official unmodified [`EuniAI/ContextBench`](https://github.com/EuniAI/ContextBench) (`python -m contextbench.evaluate` + `python -m contextbench.process_trajectories validate`)
- **Prediction file:** `submissions/contextbench/zerogrep_savant14_snap13.pred.jsonl` (`500` lines, schema validation: **PASSED**)
- **Raw evaluator output:** `results/contextbench_official_eval.jsonl` (`500/500` valid, `0` errors)
- **Aggregated JSON:** `results/public_contextbench_official.json`
- **Track / Honest Scope:** Pure retrieval track (`model_patch: ""`, zero execution, zero Docker, single-step context delivery). For the full issue-resolution agent leaderboard (with Resolve Rate), see **Full Docker Agent Rollout** below (`submissions/contextbench/run_full_agent.py`).

## Official `EuniAI/ContextBench` Scores (`500/500` Tasks)

| Granularity | Macro Coverage | Macro Precision | Macro F1 (95% CI) | Micro Coverage | Micro Precision | Micro F1 | AUC-Coverage | Redundancy |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **File** | 0.6371 | 0.8360 | **0.6631** [0.6379–0.6887] | 0.4021 | 0.7532 | 0.5243 | 0.6371 | 0.000 |
| **Symbol / Def** | 0.4632 | 0.7062 | **0.4702** [0.4446–0.4972] | 0.2772 | 0.5734 | 0.3738 | 0.4632 | 0.000 |
| **Span (IoU)** | 0.4706 | 0.5560 | **0.4061** [0.3815–0.4315] | 0.3104 | 0.4519 | 0.3680 | 0.4706 | 0.000 |
| **Line** | 0.4548 | 0.5510 | **0.3941** [0.3697–0.4184] | 0.2872 | 0.4431 | 0.3485 | 0.4548 | 0.000 |

- **Gate 1 Grounding (disk verification + AST/outline function-boundary snapping):** `1,984` raw Savant spans → `1,923` exact, `6` re-anchored (`shifted`), **`55` quarantined (`stripped`)** (`97.2%` raw grounding rate) → **`1,954` delivered spans (`3.91`/task), `0` ungrounded spans delivered**. `13/500` tasks hit the whole-file fallback (capped to 400 lines) on timeout or empty grounded set.
- **Latency & Cost:** Span extraction alone took median `17.8 s` and `$0.0023`/task (`$1.14` total across 500 tasks). End-to-end 3-stage pipeline (Snap `locate` + Savant `--precise` + Savant span extract): median `56.0 s`, `$0.0294`/task (`$14.69` total).
- **Exact Evaluator Parity:** Official `contextbench.evaluate` Macro File F1 (`0.6631`, R `0.6371`, P `0.8360`) matches ZeroGrep's local scorer (`0.6633`, R `0.6372`, P `0.8363`) within `0.0002`.

### Breakdown by Language (Macro F1)

| Language | Tasks | File F1 | Symbol F1 | Span F1 | Line F1 |
|---|---:|---:|---:|---:|---:|
| python | 266 | 0.714 | 0.514 | 0.471 | 0.457 |
| typescript | 66 | 0.602 | 0.376 | 0.292 | 0.287 |
| javascript | 60 | 0.532 | 0.427 | 0.413 | 0.399 |
| go | 40 | 0.729 | 0.524 | 0.376 | 0.357 |
| c | 23 | 0.611 | 0.371 | 0.306 | 0.299 |
| rust | 20 | 0.689 | 0.459 | 0.359 | 0.352 |
| java | 15 | 0.479 | 0.370 | 0.210 | 0.199 |
| cpp | 10 | 0.569 | 0.368 | 0.124 | 0.133 |

### Breakdown by Source Subset (Macro F1)

| Source | Tasks | File F1 | Symbol F1 | Span F1 | Line F1 |
|---|---:|---:|---:|---:|---:|
| Verified | 174 | 0.765 | 0.532 | 0.492 | 0.476 |
| Multi | 156 | 0.623 | 0.398 | 0.285 | 0.273 |
| Poly | 116 | 0.636 | 0.497 | 0.435 | 0.428 |
| Pro | 54 | 0.510 | 0.422 | 0.417 | 0.405 |

## Reproduce Official Validation & Scoring

```bash
# 1. Regenerate Gate-1-grounded spans (checkpointed, resumable) + run official evaluator
uv run python -m benchmarks.public_contextbench_spans --split test --workers 8 --eval-official

# 2. Or verify the committed JSONL directly with unmodified EuniAI/ContextBench (Python 3.11 + tree-sitter 0.20.4)
git clone https://github.com/EuniAI/ContextBench.git /tmp/ContextBench
cd /tmp/ContextBench
python -m contextbench.process_trajectories validate /path/to/zerogrep/submissions/contextbench/zerogrep_savant14_snap13.pred.jsonl
python -m contextbench.evaluate \
  --gold data/contextbench_verified.parquet \
  --pred /path/to/zerogrep/submissions/contextbench/zerogrep_savant14_snap13.pred.jsonl \
  --out /tmp/zerogrep_official_eval.jsonl
```

## Full Docker Agent Rollout (for Main Agent Leaderboard + Resolve Rate)

To produce full `.traj.json` trajectories with non-empty `model_patch` and Resolve Rate on a Docker host:

```bash
# Verify configuration offline
uv run python submissions/contextbench/run_full_agent.py --preflight

# Execute full rollout on a Docker host (uses ContextBench's bundled mini-swe-agent + ZeroGrep MCP)
make submit-contextbench-agent
```

---

## Ready-to-File GitHub Issue / PR Body for `EuniAI/ContextBench`

```markdown
### Submission: ZeroGrep (`subq-savant-1.4` + `subq-snap-1.3`) — ContextBench Verified (500 tasks)

- **System:** ZeroGrep (Two-Model Repo Memory: SubQ Snap 1.3 outline+full-text file triage + SubQ Savant 1.4 `--precise` rerank + Gate-1-grounded span extraction)
- **Repository:** https://github.com/yigitkucuk/zerogrep
- **Track:** Pure retrieval (`model_patch: ""`, single-shot, zero execution / zero Docker). Full Docker `mini-swe-agent + ZeroGrep` harness is included at `submissions/contextbench/run_full_agent.py`.
- **Dataset:** `contextbench_verified` (`500/500` instances, `0` errors)
- **Schema check:** `python -m contextbench.process_trajectories validate submissions/contextbench/zerogrep_savant14_snap13.pred.jsonl` → **PASSED**

#### Official `contextbench.evaluate` Results (500/500)

| Granularity | Macro Cov | Macro Prec | Macro F1 (95% CI) | Micro Cov | Micro Prec | Micro F1 | AUC-Cov | Redundancy |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| File | 0.6371 | 0.8360 | 0.6631 [0.6379–0.6887] | 0.4021 | 0.7532 | 0.5243 | 0.6371 | 0.000 |
| Symbol | 0.4632 | 0.7062 | 0.4702 [0.4446–0.4972] | 0.2772 | 0.5734 | 0.3738 | 0.4632 | 0.000 |
| Span | 0.4706 | 0.5560 | 0.4061 [0.3815–0.4315] | 0.3104 | 0.4519 | 0.3680 | 0.4706 | 0.000 |
| Line | 0.4548 | 0.5510 | 0.3941 [0.3697–0.4184] | 0.2872 | 0.4431 | 0.3485 | 0.4548 | 0.000 |

- **Gate 1 grounding:** 1,923 exact + 6 shifted, 55 quarantined, 0 ungrounded spans delivered (`13/500` whole-file fallbacks).
- **Cost & latency:** `$0.0294`/task (`$14.69` total for all 500 tasks across Snap + Savant rerank + Savant span extraction), median `56.0 s` end-to-end.
- **Artifacts:** `submissions/contextbench/zerogrep_savant14_snap13.pred.jsonl` and `results/contextbench_official_eval.jsonl` in `https://github.com/yigitkucuk/zerogrep`.
```
