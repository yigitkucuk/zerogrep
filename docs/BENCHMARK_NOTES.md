# ZeroGrep Benchmark Notes & Methodology

This document collects the full methodological footnotes, Pillar 4 wide-change details, internal v0.1→v0.2 development target ledger, and post-run engineering audits referenced from [`README.md`](../README.md). Every metric table between `<!-- ZG:* -->` markers is generated directly from `results/*.json` by `scripts/render_readme_tables.py`.

For public benchmark protocols and published reference tables (SWE-bench Lite and ContextBench), see [`docs/PUBLIC_BENCHMARKS.md`](PUBLIC_BENCHMARKS.md). For the exact JSON schemas of `results/*.json`, see [`benchmarks/RESULTS_SCHEMA.md`](../benchmarks/RESULTS_SCHEMA.md).

---

## 1. Pillar 4: Wide Changes in a Never-Seen Repository (MCP Python SDK v2)

- **Repository:** [modelcontextprotocol/python-sdk](https://github.com/modelcontextprotocol/python-sdk) pinned at `v2.1.0` (2026-08-24), ~0.64M tokens with 300 commits of history. SubQ does not publish Savant 1.4's training cutoff, so "never seen" is likely rather than proven; all held-out commits are from Aug 28 to Dec 12, 2026.
- **Ground truth:** Every commit from `v2.1.0` to 2026-12-12 modifying 3–12 existing `src/` files (dependency and CI chores excluded). All 22 qualifying commits are included without sampling (4 pilot/dev + 18 scored held-out test changes). Prompts are commit messages with explicit file paths stripped.
- **Protocol:** All arms run at `low` reasoning effort with the same instruction and files-only schema (`{files: [{file, why}]}`). ZeroGrep v0.1 packs `src/` + 300 commits of pinned history and warms the prefix once (reported separately as setup, matching RAG index builds). ZeroGrep v0.2 (`locate`) scans the working tree fresh on every call with no warm prefix and no git history.
- **Interpretation:** On 18 held-out changes, the 95% bootstrap intervals of the top arms overlap, and Savant's non-determinism caused single-call arms to move several points across re-runs (see §4 below). The clearest separation on Pillar 4 is **latency**: ZeroGrep v0.2 fast (Snap-only `locate`) answers in **3.1 s median** vs **35–44 s** for search agents (12.7× faster than `rg + ranked repo map`'s 38.9 s) and **32.5 s** for whole-repo v0.1. On precision/F1, whole-repo v0.1 leads F1 (`72.4%`, precision `69.9%`), whereas v0.2 prioritizes recall (`81.7%` recall, `58.2%` precision, `66.7%` F1).

<!-- ZG:P4:START -->
| Arm | All files found | File recall (95% CI) | Precision | Zero-keyword recall | Median s / answer | Mean $ / answer | Tool calls |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 64K keyword RAG | 33% | 58.0% [41.1%–74.1%] | 73.6% | 52.9% | 24.3 | $0.0072 | — |
| 64K embedding RAG | 39% | 66.7% [50.5%–81.5%] | 76.9% | 70.8% | 26.4 | $0.0073 | — |
| rg agent | 39% | 68.5% [51.8%–83.3%] | 69.9% | 60.7% | 43.5 | $0.0028 | 7.4 |
| rg + ast-grep agent | 44% | 69.1% [52.4%–84.5%] | 65.2% | 68.2% | 34.9 | $0.0028 | 7.6 |
| rg + LSP agent | 39% | 72.5% [57.5%–85.7%] | 64.9% | 71.1% | 37.3 | $0.0026 | 7.7 |
| rg + ranked repo map agent | 50% | 75.6% [59.9%–88.9%] | 66.9% | 66.6% | 38.9 | $0.0040 | 7.6 |
| ZeroGrep v0.1 (one whole-repo call) | 50% | 78.4% [66.1%–89.5%] | 69.9% | 71.7% | 32.5 | $0.0080 | — |
| **ZeroGrep v0.2 fast** (Snap sweep only) | 50% | 79.6% [68.0%–89.8%] | 61.7% | 78.6% | 3.1 | $0.0097 | — |
| **ZeroGrep v0.2** (Snap sweep + focused Savant read) | 56% | 81.7% [69.8%–91.9%] | 58.2% | 79.5% | 29.8 | $0.0153 | — |

_Headline over the 18 test changes; the 4 pilot (dev) changes are in `summary_dev`. Dataset: 22 held-out changes, 88 source files to find, 62 of them sharing no word with their request._

_ZeroGrep one-time setup (pack + first, uncached call of 643,781 tokens): 27.5 s, $0.0644. Not included in the per-answer columns, like the RAG index builds._

_v0.2 arms: SubQ Snap 1.3 scores every file's outline, re-judges the top 16 and up to 14 files nominated by local lexical signals on their full text, and (second row) one low-effort Savant read of a ~60K-token focus pack is unioned in; both rows come from the same call, with no warm-up and no git history. Cutoffs were set on the dev changes only._

_Re-run after the v0.2 timer fix (a client attribute shared across worker threads under-reported the seconds of every parallel single-call arm): 64K embedding RAG, 64K keyword RAG, ZeroGrep. The agent arms were timed by wall clock around the whole run and are unchanged._

_The same arm does not score the same twice. File recall, first run → the re-run in the table: 64K embedding RAG 61.8% → 66.7%; 64K keyword RAG 59.8% → 58.0%; ZeroGrep 64.7% → 78.4%. Same code, prompts and items; the model is not deterministic. Differences of this size between arms on these changes are within run-to-run noise._

_status: measured · mode: full · generated 2026-12-14T16:40:42Z_
<!-- ZG:P4:END -->

---

## 2. Internal v0.1 → v0.2 Dev Target Ledger

Before running held-out v0.2 benchmarks, we wrote 9 internal engineering targets into `benchmarks/targets.py` after inspecting only the dev splits (4 Pillar 4 pilot changes and 5 Pillar 5 dev rules). Both versions were measured by the same harness on the same held-out items. We keep this ledger here for full transparency, including missed targets.

<!-- ZG:V2:START -->
| Benchmark | Held-out measure | v0.1.0 (or baseline) | v0.2.0 | Change | Target | Met |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Pillar 5 | Audit F1, function level | 0.59 | 0.70 | +18% | at least 2x v0.1 | **no** |
| Pillar 5 | Audit F1 vs the best baseline | 0.53 (rg agent with 4× budget) | 0.70 | +31% | at least 2x the best baseline | **no** |
| Pillar 5 | Audit recall | 63.4% | 94.5% | +49% | at least 90% | yes |
| Pillar 5 | Median seconds per rule | 224.5 | 13.8 | −94% | at most 10 s per rule | **no** |
| Pillar 4 | File recall (v0.2) | 78.4% | 81.7% | +4% | at least +15% | **no** |
| Pillar 4 | Changes with every file found (v0.2) | 50.0% | 55.6% | +11% | at least 50% of changes | yes |
| Pillar 4 | Median seconds per answer (v0.2 fast) | 32.5 | 3.1 | −91% | at least 50% faster | yes |
| Pillar 4 | File recall (v0.2 fast) | 78.4% | 79.6% | +1% | not below v0.1 | yes |
| Pillar 4 | Precision (v0.2 fast) | 69.9% | 61.7% | −12% | not below v0.1 | **no** |

_4 of 9 targets met. Targets were written to `benchmarks/targets.py` after the dev runs and before any held-out v0.2 run; both versions were measured by the same harness on the same held-out items, each item once._
<!-- ZG:V2:END -->

Notes:
- The v0.1 Pillar 4 baseline in the table above uses v0.1's re-run after the thread-shared timer fix (78.4% recall). Against v0.1's initial run (64.7%), the +15% recall target would have been met (+26%), but we report the re-run because it has corrected wall-clock timings.
- On Pillar 5, `zerogrep_sweep` reached 94.5% recall in 5.1 s/rule (meeting both recall ≥90% and latency ≤10 s targets), and beat the strongest baseline (`rg_agent_long`, 32 turns / 256K budget) on macro F1 (0.70 vs 0.53), though below the stretch 2× F1 target because Ruff's prose docs omit undocumented exemptions (stubs, overrides, dunders) that lower precision for every natural-language reader.

---

## 3. Pillar Methodology & Accounting Notes

### Pillar 1 — Diff-Tail Cache Stability
- **Edits & strict edit-awareness grading:** 10 real edits across FastAPI, Starlette, and Pydantic (status codes, OpenAPI refs, auth messages, CORS/GZip limits, multipart caps, email length). Each edit has a question answerable only from the post-edit code. Under the strict automated grader, diff-tail scored `10/10` vs naive repack `7/10`; inspecting the 3 naive failures in `results/pillar1_diff_tail.json` shows `k=4` stated the new value but leaked the old string in a runaway values list, `k=9` returned malformed JSON (`"{"`), and `k=10` was a genuine stale read (`2` of `10` values). Pillar 1 records no separate shared warm-up call.
- **Timing & contention:** Reported latencies (`mean_ttft_s`, `mean_total_s`) measure the API call itself; any client-side queue wait when another benchmark held the 5M concurrent-input lock is logged separately in `wall_s`.
- **Provider cache opacity:** ZeroGrep guarantees a byte-identical prefix (`prefix_sha_identical_all_turns: true`), but SubQ does not expose cache-affinity controls. Every measured turn (including any provider-side miss) is reported verbatim in `results/pillar1_diff_tail.json`.

### Pillar 2 — 20 Held-Out PRs (2.5M-Token Multi-Repo Stack)
- **Corpus:** `fastapi@0.140.13` (source, English docs, `docs_src`, tests, 300 code commits) + `starlette@1.3.1` + `pydantic@v2.13.4` (40 commits each). All 20 PRs are real merged commits after the pin (`0.140.13..0.167.0`) touching 3–12 non-doc files (≥1 library source + ≥1 test). Four out-of-scope control queries (GraphQL subscriptions, Celery retries, built-in ORM migrations, Kubernetes operator) measure abstention.
- **Statistical & tradeoff notes:** ZeroGrep achieves the highest point estimates on file recall (`73.9% [58.4%–88.2%]` vs `63.3% [46.7%–78.8%]` for `repomap_agent`), full-set recall (`75.0%`), and zero-keyword recall (`71.1%`), though 95% CIs overlap on `n=20` PRs. Three search-agent baselines also reach `100.0%` citation precision. ZeroGrep trades higher latency (`112.2 s` vs `34.3 s`) and cost (`$0.0276` vs `$0.0037`) for whole-repo recall, with a `5%` (`1/20`) false-abstention rate on PRs.
- **Baselines (all on `subq-savant-1.4`, same schema):**
  - `rag_64k`: hybrid BM25 + TF-IDF + RRF (64K context).
  - `embed_rag`: dense cosine retrieval via `bge-small-en-v1.5` (64K context).
  - `rg_agent`: iterative `rg`/`find_files`/`read_file` agent (8 search turns, 64K output budget).
  - `structural_agent`: `rg_agent` + `ast_grep` + `symbol_map`.
  - `lsp_agent`: `rg_agent` + `find_definition` / `find_references` (definition index + `jedi`).
  - `repomap_agent`: `rg_agent` seeded with an 8K-token Aider-style PageRank repo map rebuilt over Python `ast`.
  - Baselines are reconstructed on the same model rather than running external products (Aider, Serena, Cursor, Sourcegraph/zoekt bring their own prompts/models).
- **Concurrency note:** `rag_64k` and `embed_rag` ran 4 calls concurrently (so their mean latency includes queuing), whereas `zerogrep` ran sequentially.

### Pillar 3 — Live Coding Agent (pytest-Verified)
- **Tasks:** 10 real upstream FastAPI fixes after the pin (6 historical bug fixes, 2 Starlette/Pydantic seam fixes, 2 negative-space invariant tasks), validated offline (`--validate`) against FastAPI's own `uv.lock` venv to produce exact fail-to-pass (F2P) and full-suite pass-to-pass (P2P) test sets.
- **First-call rule:** In Arms B, C, D, and E, turn 1 is schema-constrained to invoke one of that arm's extra tools (the agent writes its own query); turns 2–30 are completely unconstrained. In an earlier unconstrained trial (`results/pillar3_prompt_trial_quick.json`), the Savant executor ignored newly offered tools even with a neutral prompt hint.
- **Tool categories:** `BOOKKEEPING` (`rg`, `find_files`, `read_file`, `git_log`, `ast_grep`), `EXECUTION` (`edit_file`, `run_pytest`), and `RETRIEVAL` (`rag_search`, `symbol_map`, `zerogrep_*`). Both bookkeeping % and retrieval-inclusive % are reported so retrieval work is never hidden.
- **Warm-session vs cold-rebase cost & latency accounting (Arm C `c2`):** Because 9 of the 10 upstream tasks sit months after the pinned snapshot (delta tail > 60K compaction threshold), Arm C compacts onto the task commit and runs one `zerogrep warm` call before the agent's coding turns begin. `results/pillar3_live_agent.json` reports **both** warm and incl.-cold figures:
  - Actual executor (`subq-savant-1.4`): Arm C `$0.4446` warm / `$2.90` incl. cold setup vs Arm A `$0.1216`.
  - Modeled Sonnet executor: Arm C **`$1.81` warm** / **`$4.27` incl. cold setup** vs Arm A **`$2.13`**.
  - The initial pinned-corpus warm call (`$0.2543`, `83.1 s`) is recorded separately under `setup`.
  - Each Pillar 3 task made exactly 1 ZeroGrep call, so multi-turn warmup amortization is a warm-session property demonstrated in Pillar 1 rather than directly amortized inside one Pillar 3 task.
  - Mean agent wall-clock (`416.7 s`) excludes `83.6 s` mean compaction/warmup setup (`~500 s` total vs Arm A's `244.1 s`).
- **Revision & re-run disclosure (all Arms A–E):** Arms A (`7/10`), B (`6/10`), and D (`5/10`) ran once on all 10 tasks (there is no separate dev split for Pillar 3; `--quick` is a 3-task subset). ZeroGrep arms were iterated after diagnosing bugs in the initial runs; every revision in `.bench_cache/checkpoints/pillar3_subq_subq-savant-1.4_c2da2683e7.jsonl` is disclosed below:

| Arm / revision | Scope | Result | Notes |
| --- | --- | --- | --- |
| `C` (v1) | 10 tasks | `6/10` (`13.7` reads) | Initial run (high-effort brief, small snippets, Gate 2 false abstention on `i01`) |
| `C@c2` (published) | 10 tasks | `6/10` → **`7/10`** (`7.0` reads) | Fixed Gate 2, AST function hydration, low-effort brief; `h05` passed `9/9 F2P, 4,050/4,050 P2P` after `--dist loadgroup` re-grade |
| `C@c3` (aborted) | 2 tasks (`h03, i02`) | `0/2` | Experimental prompt + finish guard; regressed on `h03`, discarded and reverted to `c2` |
| `E` (v1) | 10 tasks | `4/10` (`17.0` reads) | Bare file-path `locate` |
| `E@e2` (published) | 10 tasks | **`7/10`** (`15.3` reads) | Snap-only function-ranked + verbatim disk-hydrated `locate` + `related_tests` |

  Between `C` (v1) and `C@c2`, 5 individual tasks flipped (`h03, h04, h06, s01, i02`), confirming that pass@1 differences on `n=10` lie within stochastic executor noise. The statistically separated Pillar 3 result is **Arm C's 60.9% read-tool call reduction** (`7.0 [4.8–9.2]` vs Arm A `17.9 [12.9–22.7]`, non-overlapping 95% CIs) and **0 unverified citations delivered**.
- **Pytest xdist `--dist loadgroup` race fix:** FastAPI's own `scripts/test.sh` runs pytest with `--dist loadgroup` so tutorial tests sharing `./templates` and `./static` (marked `workdir_lock`) never race across xdist workers. Adding `--dist loadgroup` to `PYTEST_ARGS` in `benchmarks/pillar3_live_agent.py` (outside `harness_fingerprint()`, plus cleaning stray untracked `templates/`/`static/` in `reset_tests()`) resolved a spurious P2P failure on `h05::C` (`test_tutorial001.py::test_main`: live re-grade passed `9/9 F2P, 4,050/4,050 P2P`, 0 broken tests). To verify fairness, all 12 previously failing worktrees across Arms A, B, and D were also re-graded live under `--dist loadgroup` with **0 flips** (A `70%`, B `60%`, D `50%` unchanged); the 18 already-passing A/B/D worktrees were not re-graded.

### Pillar 5 — Exhaustive Function-Level Sweep
- **Rules & answer key:** All 24 qualifying Ruff rules (5 dev, 19 held-out test, 296 flagged functions across 1,073 functions in 130 files) from 23 behaviour/structure linters with ≥90% violations inside functions, 5–60 flagged functions, and ≥3 files. No arm may run Ruff. Lint rules stand in for unwritten architectural/security audit rules that have no linter; whenever a deterministic linter exists, run the linter.
- **Two-model `--confirm` stage (`zerogrep/tools/sweep_confirm.py`):** Built after observing the Snap-only test run's lower precision (same post-hoc motivation caveat as ContextBench `--precise`), then designed and validated strictly on the 5 dev rules before scoring the 19 held-out test rules **once** (confirmed in the checkpoint). Attaches rule-agnostic AST structural metadata (enclosing class/bases, Protocol/ABC/overload/stub/dunder markers, exact parameter counts excluding `self`/`cls`, referenced imports, nested function spans) to Snap-flagged functions (`CONFIRM_V2_FLOOR=0.50`) and confirms them in parallel ~4K-token batches with Savant 1.4 (`batch_units=6`, `deadline=35 s`, plus deterministic nested-span deduplication). Dev rules: Macro F1 `0.6665` → `0.8837`, Pooled F1 `0.8912`. Held-out test rules (19): **Macro F1 `0.7497` (`[0.602, 0.875]`)** vs `rg_agent_long` `0.5324 [0.38, 0.69]` (CIs overlap at `n=19`), **Pooled F1 `0.6752`** vs `rg_agent_long` `0.6546` and Snap-only `0.5629`, `72.6%` precision, `88.55%` recall, **6/19 perfect `1.0000` rules** (`FBT002`, `G004`, `PLC0415`, `PLR0911`, `S101`, `TRY301`), `43.5 s/rule` median (7.5× faster than `rg_agent_long`), $0.0276/rule. Fast Snap-only `zerogrep_sweep` remains available for `5.1 s/rule` (`94.5%` recall) sweeps.
- **Retry note:** In the initial Pillar 5 run, 3 of 19 held-out rules (`C901`, `RET504`, `RET505`) hit dropped connections on `zerogrep` (v0.1) under concurrent execution. Those 3 failed entries alone were cleared from the checkpoint and retried sequentially (`--workers 1`) to bring `results/pillar5_sweep.json` to `status: measured` with 0 errors across all 10 arms; no passing rows or other arms were altered.

---

## 4. Development Audits & Post-Run Engineering Notes

- **v0.1 → v0.2 timer fix & run-to-run variance:** In v0.1, `SavantClient` stored per-call start timestamps on the shared client instance, which under-reported latency for parallel single-call arms (`rag_64k`, `embed_rag` in Pillars 2 & 4; `zerogrep` in Pillar 4). After fixing the per-call timer in v0.2, those arms were re-run. Agent arms (timed externally around the loop) and Pillar 2's sequential `zerogrep` arm were unaffected. Re-runs showed run-to-run variance from model non-determinism on the 18-item Pillar 4 split (`zerogrep` 64.7% → 78.4%, `embed_rag` 61.8% → 66.7%, `rag_64k` 59.8% → 58.0%), confirming that small point differences on 18 items are within sampling/model noise.
- **Post-run code hygiene fixes (router, outlines, scale gate):** After the SWE-bench Lite, ContextBench, and Router test runs completed, code review fixed several edge cases:
  1. Router shape rules: fixed bare metavariables (`$VIRTUAL_ENV`), shell paths (`$HOME/bin`), fenced code blocks, contraction apostrophes (`where's ... doesn't`), trailing sentence periods on identifiers, and falling back to the router when `ast-grep` returns zero matches. The single-shot held-out router run scored **395/396 (99.8%)** (`299/300` on SWE-bench Lite); re-running `benchmarks/router_bench.py --split test` (`1172bb3d1c`) and `benchmarks/public_swebench_loc.py --reroute-only` after fixing the `$VIRTUAL_ENV` bug scored **396/396 (100.0%)** in `0.23 s` median and **300/300** routed on SWE-bench Lite (**85.3%** all 300 / **85.8%** 274 func-edits). Because that fix targeted the lone test miss, both the single-shot (`395/396`) and post-fix (`396/396`) numbers are reported explicitly.
  2. Non-Python regex outliner: generic return types in Java/C#, one-line C functions, multi-dot filenames, and non-Python symbol definitions. A check on the 30-task ContextBench dev set gave file F1 0.437 vs 0.435 before (within run-to-run noise).
  3. Large-repo gate budget fill (>1,500 files): when lexical matches fill fewer than 1,500 slots, remaining source files fill the budget (would have affected 7/500 ContextBench tasks).
- **Cut-off focused reads:** In `locate` deep mode, Savant reads that have not started emitting tokens after 40 s are aborted and re-rolled once; because closed streams report no API usage, aborted attempt tokens are absent from dollar totals and tracked in `read_cut_off`.
- **`locate --precise` (`narrow.py` v2) on SWE-bench Lite & ContextBench:** `locate` defaults to high recall (~5.4–5.6 s, Snap-only). `--precise` runs one Savant 1.4 low-effort comparison over Snap's top 10 full files, preserving Savant's first-mention ordering and falling back to a lighter outlined pack (`120 s` → `150 s`, 6 full files / 48K budget) on stall.
  - **SWE-bench Lite (300 test issues, `savant_first` chosen on dev + bigdev):** **88.67% Acc@1** all 300 (**89.05% Acc@1 / 97.08% Acc@3 / 97.45% Acc@5 / 0.9287 MRR@10** on the 274 existing-function subset), median `25.8 s`, $0.0261/issue, `16/300` fallbacks.
  - **ContextBench (500 test tasks, `edit_context` chosen on 30 dev tasks):** **F1 0.6633 (95% CI 0.6380–0.6890 — strictly above all 8 agent runs in the paper, best 0.634; one later leaderboard entry reports 0.683)** vs `0.433` default, precision `0.8363` vs `0.3625`, recall `0.6372` vs `0.7317`, median `30.0 s` vs `5.6 s`, `21/500` fallbacks (halved from `44` in v1); recall on ≥4-gold-file tasks `0.3265` vs `0.4893`. Full dev/test protocol in [`docs/PUBLIC_BENCHMARKS.md`](PUBLIC_BENCHMARKS.md).
- **Snap 6M TPM ceiling:** At ~500K tokens per `locate` or 1,000-function `sweep`, Snap's 6M input-tokens/min account cap sustains ~12 calls/min before HTTP 429 backoff adds 20–30 s (seen on 5–6% of calls during 300–500-issue public batch runs). Use `--under <dir>` on large repos to scope sweeps.
- **Corpus trimming:** Repositories exceeding `DEFAULT_MAX_CONTEXT_TOKENS` (3.2M; hard ceiling 3.35M) are trimmed deterministically (oldest git history first, then largest tests/prose docs) and recorded in the pack manifest.

---

## 5. Reproduction & Executor Configuration

- **Pinned clones & checkpoints:** Benchmarks clone repos into `.bench_cache/repos/` at pinned tags and checkpoint every paid trial to `.bench_cache/checkpoints/*.jsonl` (`--resume` never double-pays). Every API call is appended to a JSONL ledger.
- **Concurrency rule:** Run at most one Savant-bound and one Snap-bound benchmark at a time so latencies reflect real performance rather than account-wide concurrency queuing.
- **Pillar 3 executor:** Uses `ANTHROPIC_API_KEY` (Claude Sonnet 5.5) if set, else `OPENAI_API_KEY`, else `subq-savant-1.4` via `SUBQ_API_KEY` (override with `EXECUTOR_PROVIDER` / `EXECUTOR_MODEL`). Both actual executor cost and modeled Sonnet-class executor cost are reported.
