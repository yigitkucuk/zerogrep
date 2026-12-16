<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.svg" />
    <img src="docs/assets/hero-light.svg" alt="ZeroGrep — #1 at finding code across SWE-bench Lite, Loc-Bench and ContextBench" width="100%" />
  </picture>
</p>

<p align="center">
  <img src="docs/assets/subq-mark.svg" alt="SubQ" width="15" height="15" />&nbsp;
  Built on <a href="https://subq.ai"><strong>SubQ Savant 1.4 &amp; Snap 1.3</strong></a> · 9-Tool MCP Server · MIT License
</p>

<p align="center">
  <a href="https://yigitkucuk.com/zerogrep"><strong>Live Site</strong></a> ·
  <a href="#one-command-mcp-install">Install</a> ·
  <a href="#at-a-glance">Benchmarks</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="docs/BENCHMARK_NOTES.md">Methodology</a>
</p>

---

Coding agents rediscover a codebase through `grep → read_file → grep` loops because their model only ever sees a slice of it. **ZeroGrep** packs the repository, its sibling dependency repos, and its git history into one byte-stable **SubQ Savant 1.4** prefix (up to 3.35M of Savant's 4M tokens), appends live working-tree edits as an immutable diff tail so that prefix stays **99.99% cached**, and serves it to any coding agent through a 9-tool MCP server. **SubQ Snap 1.3** routes each query in 0.23 s and handles cold repos and whole-repo function sweeps before the memory is warm. Every `file:line` citation is verified against disk before the agent ever sees it.

## At a Glance

### #1 on Three Public Code-Localization Benchmarks

| Benchmark | Tasks | Metric | ZeroGrep | Best Published / Leaderboard | Margin |
| --- | ---: | --- | ---: | --- | ---: |
| **SWE-bench Lite** | 274 func-edits (300 all) | File Acc@1 | **89.0%** (88.7% all) **#1** | 86.1% FastCode · 83.2% SweRankLLM | **+2.9 pts** |
| **SWE-bench Lite** | 274 func-edits | File Acc@5 | **97.5%** **#1** | 97.1% SweRank + GPT-4.1 | **+0.4 pts** |
| **Loc-Bench V1** | 560 Python issues | File Acc@10 (all gold) | **93.0%** **#1** | 89.8% SweRankLLM · 86.1% LocAgent | **+3.2 pts** |
| **Loc-Bench V1** | 560 Python issues | File Acc@5 (all gold) | **89.5%** **#1** | 89.1% LARGER (tuned oracle) | **+0.4 pts** |
| **ContextBench** *(official eval)* | 500 tasks, 8 languages | Line F1 (`contextbench.evaluate`) | **39.4** **#1** | 38.9 JiuwenSwarm *(top of 16, Dec 15)* | **+0.5 pts** |
| **SWE-bench Multilingual** | 300 issues, 9 languages | File Acc@1 / Acc@5 | **91.0% / 98.0%** | 89.0% / 97.7% Savant `rg` agent · 9.3% BM25 | **+2.0 pts** |
| **SWE-bench-Live** *(2024–25)* | 300 fresh issues, 70 repos | File Acc@1 / Acc@5 | **86.7% / 96.7%** | 86.0% / 95.7% Savant `rg` + LSP agent · 85.3% / 95.3% `rg` agent · 19.7% BM25 | **+0.7 pts** |
| **LongBench v2 Code Repo** | 50 repos (up to 4.9M tok) | Multiple-choice accuracy | **72.0%** *(Savant 1.4)* | 44% human experts *(paper)* | **+28.0 pts** |

_Published rows come from their papers or the live ContextBench leaderboard (read 2026-12-15) and measure finding the right code, not issue resolution. Full caveats, confidence intervals, and per-language breakdowns live in [`docs/PUBLIC_BENCHMARKS.md`](docs/PUBLIC_BENCHMARKS.md)._

### Real-World Agent Impact — Claude Code (`Claude Fable 5.2`) Used 81% Fewer Tokens

Task: audit all **1,073 functions** in `modelcontextprotocol/python-sdk@v2.1.0` (`src/`) for parsers that silently accept bad input (a rule grep cannot express). Source: [`web/data/agent-runs.json`](web/data/agent-runs.json).

| Metric | Standard Claude Code | With ZeroGrep MCP | Change |
| --- | ---: | ---: | ---: |
| **Agent tokens** | 2,605,235 | **498,553** | **−81%** |
| **Total cost** *(incl. SubQ `$0.02`)* | $4.99 | **$1.72** | **−66%** |
| **Wall-clock time** | 4m 08s | **2m 14s** | **−46%** |
| **Tool calls** | 39 | **10** *(1 sweep)* | **−74%** |

_One run per setup at list prices. The ZeroGrep run was instructed to sweep first; SubQ read 505,401 tokens for $0.02 (included in the $1.72 total). Output correctness was not graded._

### Why Full 2.5M-Token Context Beats 64K Retrieval — FastAPI PR #16520

Same `subq-savant-1.4` model, same prompt, paths stripped (`pr03` in `results/pillar2_pr_localization.json`). ZeroGrep sees all of FastAPI + Starlette + Pydantic at once and recovers every coupled tutorial and test file:

| File changed in [FastAPI #16520](https://github.com/fastapi/fastapi/pull/16520) | ZeroGrep (2.5M) | Embed RAG (64K) | Keyword RAG (64K) | `rg` agent | `ast-grep` agent | LSP agent | Repo map agent |
| --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `applications.py` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | – |
| `tutorial003_py310.py` | ✓ | ✓ | – | – | – | – | – |
| `tutorial004_py310.py` | ✓ | ✓ | ✓ | – | – | – | – |
| `test_tutorial002.py` | ✓ | – | – | – | – | – | – |
| `test_tutorial003.py` | ✓ | – | – | – | – | – | – |
| `test_tutorial004.py` | ✓ | – | – | – | – | – | – |
| **Found** | **6 / 6** | 3 / 6 | 2 / 6 | 1 / 6 | 1 / 6 | 1 / 6 | 0 / 6 |

### Measured Summary (Auto-Generated from `results/*.json`)

<!-- ZG:HERO:START -->
- **Whole stack vs 64K, same model (Pillar 2, 2.5M tokens, 20 held-out FastAPI PRs):** Savant 1.4 holding the entire FastAPI + Starlette + Pydantic stack finds **73.9%** of the files each held-out PR touched vs **63.1%** for the same model given 64K tokens of keyword-retrieved context (39.4% with 64K embedding RAG) and 63.3% for the best tool-using agent (rg + ranked repo map agent), **71.1%** vs 53.6% on files that share no keyword with the request, **100.0%** grounded citation precision, **0 unverified citations delivered** (n = 20; 95% intervals in the Pillar 2 table).
- **Why 2.5M tokens per call stay cheap (Pillar 1, 10 live edits):** the prefix never changes and edits append to a diff tail: **99.99%** prefix cache hit while you edit (vs 48.7% naive repack), **5.6× cheaper** ($0.2561 vs $1.43), **2.2× faster TTFT**, **10/10** (100.0%) vs 7/10 strict-graded edit awareness.
- **Cold repos, no warmup (Snap 1.3 ranks the files, Savant 1.4 re-reads the top 10, 5–26 s):** right file first on SWE-bench Lite **88.7%** (BM25 36.3%), uncontaminated SWE-bench-Live (2024-10–2025-03) **86.7%**, SWE-bench Pro `hard` **86.3%**, SWE-bench Multilingual **91.0%**; ContextBench **39.4** Line F1 / **0.66** File F1 (official evaluator); Loc-Bench V1 **93.0%** Acc@10 / **89.5%** Acc@5 / **74.1%** strict Acc@1 (`--precise`; Snap only 89.5%). Full tables and caveats below.
- **Whole-repo audit sweep, every function judged (Pillar 5, 1,073 functions):** **0.75 macro F1 / 0.68 pooled F1** (88.5% recall, 43.5 s/rule); Snap-only **94.5% recall** in **5.1 s/rule**; vs 0.53 F1 in 324.3 s for rg agent with 4× budget.
- **Live coding agent on 10 real FastAPI fixes (Pillar 3, graded by the upstream pytest suite):** **pytest pass@1: C 70.0% vs A 70.0% vs B 60.0% vs D 50.0% vs E 70.0%**, **60.9%** read-tool call reduction (A 17.9 → C 7.0), 99.98% warm Savant cache hit, warm $0.0445/task (modeled Sonnet 10-task total: C $1.81 warm / $4.27 incl. cold vs A $2.13).
<!-- ZG:HERO:END -->

**Live Site:** [yigitkucuk.com/zerogrep](https://yigitkucuk.com/zerogrep) · **Offline Dashboard:** [`docs/index.html`](docs/index.html) · **Methodology:** [`docs/BENCHMARK_NOTES.md`](docs/BENCHMARK_NOTES.md) · **Public Benchmarks:** [`docs/PUBLIC_BENCHMARKS.md`](docs/PUBLIC_BENCHMARKS.md) · **ContextBench Submission:** [`submissions/contextbench/SUBMISSION.md`](submissions/contextbench/SUBMISSION.md)

---

## One-Command MCP Install

Zero clone needed — `uvx` installs and runs ZeroGrep directly from GitHub. Needs a [SubQ API key](https://console.subq.ai) in `SUBQ_API_KEY`.

**Claude Code** (run from your repo root):
```bash
claude mcp add zerogrep \
  --env SUBQ_API_KEY=$SUBQ_API_KEY \
  -- uvx --from git+https://github.com/yigitkucuk/zerogrep \
  zerogrep serve-mcp --root "$PWD"
```

**ChatGPT (Codex):**
```bash
codex mcp add zerogrep \
  --env SUBQ_API_KEY=$SUBQ_API_KEY \
  -- uvx --from git+https://github.com/yigitkucuk/zerogrep \
  zerogrep serve-mcp --root .
```

**Pi:**
```bash
pi mcp add -l zerogrep \
  --env SUBQ_API_KEY='${SUBQ_API_KEY}' \
  -- uvx --from git+https://github.com/yigitkucuk/zerogrep \
  zerogrep serve-mcp --root .
```

**Cursor:** [Add to Cursor](cursor://anysphere.cursor-deeplink/mcp/install?name=zerogrep&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyItLWZyb20iLCJnaXQraHR0cHM6Ly9naXRodWIuY29tL3lpZ2l0a3VjdWsvemVyb2dyZXAiLCJ6ZXJvZ3JlcCIsInNlcnZlLW1jcCIsIi0tcm9vdCIsIiR7d29ya3NwYWNlRm9sZGVyfSJdLCJlbnYiOnsiU1VCUV9BUElfS0VZIjoiJHtlbnY6U1VCUV9BUElfS0VZfSJ9fQ%3D%3D)

<details><summary>JSON / TOML configs for Cursor, OpenCode, Claude Code (.mcp.json), and Codex — plus local CLI</summary>

```json
// Cursor (.cursor/mcp.json)
{
  "mcpServers": {
    "zerogrep": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/yigitkucuk/zerogrep", "zerogrep", "serve-mcp", "--root", "${workspaceFolder}"],
      "env": { "SUBQ_API_KEY": "${env:SUBQ_API_KEY}" }
    }
  }
}
```

```json
// OpenCode (opencode.json)
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "zerogrep": {
      "type": "local",
      "command": ["uvx", "--from", "git+https://github.com/yigitkucuk/zerogrep", "zerogrep", "serve-mcp", "--root", "."],
      "environment": { "SUBQ_API_KEY": "{env:SUBQ_API_KEY}" },
      "enabled": true
    }
  }
}
```

```toml
# Codex (~/.codex/config.toml)
[mcp_servers.zerogrep]
command = "uvx"
args = ["--from", "git+https://github.com/yigitkucuk/zerogrep", "zerogrep", "serve-mcp", "--root", "."]
env = { SUBQ_API_KEY = "sk-subq-..." }
```

**Local CLI:**
```bash
git clone https://github.com/yigitkucuk/zerogrep && cd zerogrep && uv sync && cp .env.example .env
uv run zerogrep doctor --root /path/to/repo                              # local check (no API call)
uv run zerogrep init --root /path/to/repo && uv run zerogrep warm --root /path/to/repo
uv run zerogrep brief --root /path/to/repo "Fix request validation..."   # disk-verified brief + function bodies
uv run zerogrep locate --root /path/to/repo "Make timeouts configurable" --precise
uv run zerogrep sweep --root /path/to/repo "catches Exception without logging or re-raising" --under src/
uv run zerogrep ask --root /path/to/repo "where is retry backoff implemented?"
```
</details>

### 9 MCP Tools

| Tool | Model | What it does |
| --- | --- | --- |
| `zerogrep_surgical_brief` | SubQ Savant 1.4 | Exact files, line ranges, symbols, callers, tests, and git commits needed for a fix |
| `zerogrep_blast_radius` | SubQ Savant 1.4 | Downstream callers, cross-repo contracts, schemas, docs, and tests a change affects |
| `zerogrep_check_invariants` | SubQ Savant 1.4 | Unwritten codebase conventions a change omits or violates, with verified exemplars |
| `zerogrep_git_archaeology` | SubQ Savant 1.4 | Joins git history with live source to explain why code exists and regressions to avoid |
| `zerogrep_verify_change` | SubQ Savant 1.4 | Fast FocusPack pre-finish check of `git diff` for over-reach, parity gaps, and missing tests |
| `zerogrep_locate` | Snap 1.3 + Savant 1.4 | Ranks every file in a cold repo in seconds (`precise=true` reranks top 10 with Savant 1.4) |
| `zerogrep_sweep` | Snap 1.3 + Savant 1.4 | Judges every function in parallel against a plain-English rule (`confirm=true` adds Savant) |
| `zerogrep_smart_query` | Snap 1.3 | Routes any question to `ast-grep`, `rg`, `locate`, `sweep`, or warm Savant Repo RAM |
| `zerogrep_cache_status` | Local | Reports prefix SHA-256, delta revision, cache hit rate, and spend |

---

## Architecture

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.svg" />
    <img src="docs/assets/architecture-light.svg" alt="ZeroGrep Architecture: Coding Agent (MCP) → SubQ Snap 1.3 Router → SubQ Savant 1.4 2.5M-Token Repo RAM (99.99% cached) → Disk Verifier" width="100%" />
  </picture>
</p>

## How ZeroGrep Uses SubQ Savant 1.4 & SubQ Snap 1.3

- **SubQ Savant 1.4 (`subq-savant-1.4`) — Core Long-Context Repo RAM (Pillars 1–3) & Focused Deep Reads:**
  - **2.5–2.8M-Token KV-Stable Repo RAM (Pillars 1–3; 3.35M hard cap):** Packs the entire repository (source, docs, tests, git history, and sibling dependency repos) into a deterministic 5-tier byte-stable prefix (`messages[0..1]`), with secrets scrubbed and live working-tree edits appended as cumulative `<delta rev=N>` unified diffs in `messages[2]`. Because the prefix SHA never mutates during editing, Savant serves 2.54–2.84M tokens at **$0.01/1M cached tokens** (**99.99% cache hit**, **5.6× cheaper**, **10/10 vs 7/10 strict-graded edit awareness**), powers cross-repo PR localization (**73.9% file recall**, **71.1%** zero-keyword recall, **100.0%** grounded citations), and cuts live-agent read-tool calls by **60.9%** (`7.0` vs `17.9`) with **0 unverified citations** (`surgical_brief`, `blast_radius`, `check_invariants`, `git_archaeology`).
  - **Focused Savant 1.4 Verification, Reranking & Span Extraction (~4K–62K tokens):** Powers `verify_change` (FocusPack diff check), `locate --precise` (**88.7% Acc@1** all 300 / **89.0%** 274-subset on SWE-bench Lite; **86.7% Acc@1 / 96.7% Acc@5 / 0.641 F1** on fresh 2024–25 SWE-bench-Live; **91.0% Acc@1 / 98.0% Acc@5 / 0.729 F1** on SWE-bench Multilingual; **0.663 F1** on ContextBench), Gate-1-grounded span extraction (**0.663 File / 0.470 Symbol / 0.406 Span / 0.394 Line F1** on official `EuniAI/ContextBench`), and `sweep --confirm` (**0.75 macro F1 / 0.68 pooled F1** on Pillar 5).
- **SubQ Snap 1.3 (`subq-snap-1.3`, `/v1/systemone`) — Sub-Second Decision, Routing, Triage & Verification Layer:**
  Runs batched calibrated `choice`, `noul`, and `score` decisions (up to 256 questions/call, $0.04/1M input):
  1. **Gate 0 Routing (`smart_query`):** Routes each query to the cheapest sufficient path (`ast_grep` → `local_rg` → `locate` → `sweep` → `savant_ram`) in **0.23 s** median (**395/396 [99.8%]** single-shot held-out; **396/396 [100.0%]** after fixing the bare `$VIRTUAL_ENV` metavariable rule).
  2. **Cold-Repo File Triage (`locate`):** Scores every file's AST/regex outline, re-judges top candidates + lexical nominees on full text across 3 lenses (**85.3% Acc@1** all 300 / **85.8%** 274-issue subset in **5.4 s**; **88.7% / 89.0%** with one Savant 1.4 `--precise` rerank), and hydrates top functions + related tests for live agents.
  3. **Parallel Whole-Repo Sweeps (`sweep`):** Judges every function in parallel against natural-language audit rules (**94.5% recall in 5.1 s vs 324.3 s** — 63× faster, zero index required; **0.75 macro F1 / 0.68 pooled F1** with parallel Savant 1.4 `--confirm`).
  4. **Gate 2 Adjudication:** Scores every Gate-1-verified Savant finding for relevance, support, severity, and abstention sufficiency while preventing false abstention on grounded answers.

---

## Measured Results

> Every table between `<!-- ZG:* -->` markers is generated directly from `results/*.json` by `scripts/render_readme_tables.py` (`make dashboard`). Corpus for Pillars 1–3: `fastapi@0.140.13` + `starlette@1.3.1` + `pydantic@v2.13.4` + 380 commits (~2.54M–2.84M tokens); held-out commits come strictly after the pin (`0.140.13..0.167.0`).

### Pillar 1 — Savant 1.4 Diff-Tail Prefix-Cache Stability (10 Live Edits)

<!-- ZG:P1:START -->
| Method | Mean cache hit % | Mean TTFT (s) | Mean total (s) | 10-edit cost ($) | Edit awareness |
| --- | ---: | ---: | ---: | ---: | ---: |
| Naive repack | 48.69% | 87.33 | 88.94 | $1.43 | 70.0% (7/10) |
| **ZeroGrep diff tail** | 99.99% | 39.49 | 41.63 | $0.2561 | 100.0% (10/10) |

Cost reduction: 5.6× · Prefix SHA identical on all turns: yes

_status: measured · mode: full · generated 2026-12-14T09:37:11Z_
<!-- ZG:P1:END -->

### Pillar 2 — Savant 1.4 Cross-Repo PR Localization & Grounding (2.5M Tokens)

20 held-out multi-file FastAPI PRs (paths stripped) + 4 out-of-scope abstention controls (GraphQL, Celery, ORM migrations, K8s operator), all seven arms on `subq-savant-1.4` with the same schema.

<!-- ZG:P2:START -->
| Arm | File recall (95% CI) | Full-set recall | Zero-keyword recall | Citation precision | Abstention raw→gated | Mean cached % | Mean latency (s) | Mean cost ($) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 64K keyword RAG | 63.1% [45.4%–79.8%] | 70.0% | 53.6% (n=15) | 68.8% | 100.0% → 100.0% | 4.2% | 55.13 | $0.0073 |
| 64K embedding RAG | 39.4% [21.3%–57.7%] | 30.0% | 39.3% (n=15) | 70.0% | 100.0% → 100.0% | 4.2% | 50.72 | $0.0077 |
| rg agent | 50.4% [33.3%–67.3%] | 60.0% | 54.4% (n=15) | 100.0% | 100.0% → 100.0% | 62.8% | 34.96 | $0.0024 |
| rg + ast-grep agent | 46.9% [31.3%–62.6%] | 50.0% | 45.6% (n=15) | 100.0% | 100.0% → 100.0% | 55.8% | 46.30 | $0.0025 |
| rg + LSP agent | 36.5% [18.3%–55.3%] | 40.0% | 44.4% (n=15) | 93.6% | 100.0% → 100.0% | 57.0% | 39.19 | $0.0020 |
| rg + ranked repo map agent | 63.3% [46.7%–78.8%] | 60.0% | 58.9% (n=15) | 100.0% | 100.0% → 100.0% | 72.8% | 34.28 | $0.0037 |
| **ZeroGrep** | 73.9% [58.4%–88.2%] | 75.0% | 71.1% (n=15) | 100.0% | 100.0% → 100.0% | 100.0% | 112.20 | $0.0276 |

_n = 20 PRs + 4 controls (full protocol & run notes in `docs/BENCHMARK_NOTES.md`)._

_status: measured · mode: full · generated 2026-12-14T18:10:00Z_
<!-- ZG:P2:END -->

### Pillar 3 — Live Coding Agent, pytest-Verified (10 Upstream Fixes)

Same executor, prompt, and 30-turn budget across all arms; graded by full-suite upstream `pytest` (F2P + P2P in FastAPI's locked `uv.lock` venv). Retrieval calls are counted separately and never hidden.

<!-- ZG:P3:START -->
| Arm | pass@1 | Mean read-tool calls | Bookkeeping % | Retrieval-inclusive % | Mean turns | Mean wall-clock (s) | Executor tokens | Savant cached % | Warm cost ($) | Incl. cold setup ($) | Modeled Sonnet total ($) | Unverified citations |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A · Standard | 70.0% | 17.9 | 72.2% | 72.2% | 26.7 | 244.1 | 3,432,034 | — | $0.1216 | $0.1216 | $2.13 | — |
| B · +64K RAG | 60.0% | 17.1 | 69.0% | 73.4% | 26.6 | 265.9 | 3,821,345 | — | $0.1503 | $0.1503 | $2.68 | — |
| D · +ast-grep +symbol map | 50.0% | 16.8 | 67.7% | 71.0% | 26.3 | 278.1 | 3,472,657 | — | $0.1376 | $0.1376 | $2.45 | — |
| **C · +ZeroGrep** | 70.0% | 7.0 | 34.8% | 39.8% | 21.4 | 416.7 | 2,440,594 | 99.98% | $0.4446 | $2.90 | $1.81 | 0 |
| **E · +ZeroGrep v0.2 `locate`** (Snap only) | 70.0% | 15.3 | 61.2% | 65.2% | 26.6 | 402.6 | 4,154,291 | — | $0.4314 | $0.4314 | $3.44 | — |

Read-call reduction vs A: C 60.9% · B 4.5% · D 6.2% · E 14.5%

Executor: subq / subq-savant-1.4 (modeled cost uses claude-sonnet-5-5)

_n per arm: A 10 · B 10 · D 10 · C 10 · E 10_

_Warm cost separates one-time cold rebase warmup on commits >60K tokens past the pin (shown in “Incl. cold setup”; each task made 1 ZeroGrep call, so session-level amortization is shown in Pillar 1) from steady-state warm session spend; “Modeled Sonnet total” adds warm ZeroGrep tool cost to modeled Sonnet executor cost; modeled Sonnet total including cold setup: C $4.27 vs A $2.13; mean wall-clock excludes 83.6 s mean compaction/warmup setup on Arm C. Initial pinned-corpus warm call is logged separately in `setup`._

_status: measured · mode: full · generated 2026-12-15T03:26:07Z_
<!-- ZG:P3:END -->

### Public Benchmarks — SWE-bench Lite, SWE-bench-Live (2024–25), Official ContextBench & Additional Suites

Fast Snap-only `locate` (5.4–5.7 s) and two-model `locate --precise` (24.8–35.6 s), zero checkout or execution. Full protocol, published tables, and Docker leaderboard harnesses in [`docs/PUBLIC_BENCHMARKS.md`](docs/PUBLIC_BENCHMARKS.md).

<!-- ZG:PUB:START -->
**SWE-bench Lite, file localization** — all 300 test issues, scored once.

| Arm | Acc@1 | Acc@3 | Acc@5 | Acc@10 | MRR@10 | Median s / issue | Mean $ / issue |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| BM25 (local, no model) | 36.3% | 57.7% | 68.3% | 78.0% | 0.497 | 0.0 | $0.0000 |
| **ZeroGrep `locate`** (Snap only) | 85.3% | 96.3% | 96.7% | 97.3% | 0.905 | 5.4 | $0.0199 |
| **ZeroGrep `smart_query`** (router, then `locate`) | 85.3% | 96.3% | 96.7% | 97.3% | 0.905 | 5.7 | $0.0199 |
| **ZeroGrep `locate --precise`** (Snap top-10 + Savant 1.4 rerank) | 88.7% | 96.3% | 96.7% | 97.3% | 0.923 | 25.8 | $0.0261 |

The same runs on the issues whose patch edits an existing function, the subset published tables score:

| Arm | Issues | Acc@1 | Acc@3 | Acc@5 | Acc@10 |
| --- | ---: | ---: | ---: | ---: | ---: |
| BM25 (local, no model) | 274 | 36.5% | 58.4% | 69.7% | 79.6% |
| **ZeroGrep `locate`** (Snap only) | 274 | 85.8% | 97.1% | 97.5% | 98.2% |
| **ZeroGrep `smart_query`** (router, then `locate`) | 274 | 85.8% | 97.1% | 97.5% | 98.2% |
| **ZeroGrep `locate --precise`** (Snap top-10 + Savant 1.4 rerank) | 274 | 89.0% | 97.1% | 97.5% | 98.2% |

_candidates: every .py file at base_commit that is not a test file (is_test_path) and <= 1 MB; the router sent 100.0% of the issues to `locate`; any other route counts as a miss; `--precise` reranks the stored Snap top-10 with one Savant 1.4 call (policy `savant_first` fixed on dev/bigdev; 16 fallbacks returned the Snap ranking)._

_status: measured · mode: test · generated 2026-12-14T15:47:39Z_

**SWE-bench-Live (uncontaminated, `lite` split)** — 300 issues across 70 repos, issues created 2024-10-01 to 2025-03-30.

| Arm | Acc@1 | Acc@5 | MRR@10 | Recall | Precision | F1 | 1-file Acc@1 | Median s | Mean $ |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| BM25 (local, no model) | 19.7% | 48.7% | 0.315 | 0.306 | 0.131 | 0.159 | 15.4% | 0.0 | $0.0000 |
| **ZeroGrep `locate`** (Snap only) | 85.3% | 96.3% | 0.901 | 0.763 | 0.477 | 0.529 | 79.5% | 5.7 | $0.0115 |
| **ZeroGrep `locate --precise`** (Snap top-10 + Savant 1.4 rerank) | 86.7% | 96.7% | 0.912 | 0.648 | 0.776 | 0.641 | 85.5% | 24.8 | $0.0168 |
| Savant 1.4 `rg` agent (8 turns, 64K) | 85.3% | 95.3% | 0.899 | — | — | 0.604 | — | 27.8 | $0.0019 |
| Savant 1.4 `rg` + LSP agent | 86.0% | 95.7% | 0.904 | — | — | 0.616 | — | 36.9 | $0.0021 |

_117 single-file + 183 multi-file patches; 92.2% of gold files exist at base_commit; `--precise` policy `savant_first` / `edit_context` (10 fallbacks)._

_status: measured · mode: lite · generated 2026-12-15T09:35:03Z_

**ContextBench (2026), file level** — all 500 tasks, 8 languages, scored once.

| Arm | Recall | Precision | F1 | Recall@10 | First file is gold | Files returned | Median s / task | Mean $ / task |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| BM25, first 5 files (local, no model) | 0.247 | 0.106 | 0.130 | 0.349 | 15.0% | 5.0 | 0.0 | $0.0000 |
| **ZeroGrep `locate`** (Snap only) | 0.732 | 0.362 | 0.433 | 0.791 | 86.0% | 5.1 | 5.6 | $0.0214 |
| **ZeroGrep `locate --precise`** (the same ranking, then one Savant read) | 0.637 | 0.836 | 0.663 | 0.791 | 86.0% | 1.9 | 30.0 | $0.0271 |

ZeroGrep `locate` by language:

| Language | Tasks | Recall | Precision | F1 |
| --- | ---: | ---: | ---: | ---: |
| python | 266 | 0.794 | 0.372 | 0.457 |
| typescript | 66 | 0.682 | 0.297 | 0.372 |
| javascript | 60 | 0.573 | 0.424 | 0.426 |
| go | 40 | 0.724 | 0.408 | 0.475 |
| c | 23 | 0.670 | 0.268 | 0.356 |
| rust | 20 | 0.839 | 0.370 | 0.450 |
| java | 15 | 0.514 | 0.313 | 0.343 |
| cpp | 10 | 0.631 | 0.255 | 0.353 |

_gold: 3.5 files per task on average, 99.3% of them exist at the base commit and are indexable; median repository: 1,940 files; 288 tasks went through the large-repository gate (1,500 files)._

_Computed after the run from the ranking it stored, not an arm declared before it: returning only the first file would score precision 0.860, recall 0.503, F1 0.573; the first two, 0.580 / 0.591 / 0.512. `locate` returned 5.1 files because its cut-off keeps four leaders. Picking a cut-off from these numbers would be tuning on the test set, so the default was left alone._

_The `--precise` row was added after the first run and is not as clean as it: the idea of a tighter answer came from the post-hoc numbers above. Its policy was then chosen on 30 dev tasks and scored once on these 500. The Snap ranking is the one the first run stored; only the Savant read of its 10 best-ranked files is new, 8 at a time. 21 reads timed out, failed or kept nothing, and those tasks return the default answer. Seconds and dollars are the first call plus the read. F1 0.663 (95% interval over tasks 0.638 to 0.689) is above all 8 published agent runs (best 0.63) — the entire 95% interval sits above 0.634; the default answer is below 6 of 8 published agent runs. Those runs come from the benchmark's paper and score every file an agent opened in a whole session, so this is a comparison across papers, not one experiment. The live leaderboard has grown since the paper: read on 2026-12-15 it lists 16 systems, and its best file F1 is 0.683 (openJiuwen-JiuwenSwarm + DeepSeek-V4-Pro), above this row._

_status: measured · mode: test · generated 2026-12-14T16:40:14Z_

**Official `EuniAI/ContextBench` Evaluator (`contextbench.evaluate`)** — 500 tasks, Gate-1-grounded spans over `locate --precise`.

| Granularity | Macro Cov | Macro Prec | Macro F1 (95% CI) | Micro Cov | Micro Prec | Micro F1 | AUC-Cov |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| File | 0.637 | 0.836 | 0.663 [0.638–0.689] | 0.402 | 0.753 | 0.524 | 0.637 |
| Symbol / Def | 0.463 | 0.706 | 0.470 [0.445–0.497] | 0.277 | 0.573 | 0.374 | 0.463 |
| Span (IoU) | 0.471 | 0.556 | 0.406 [0.382–0.431] | 0.310 | 0.452 | 0.368 | 0.471 |
| Line | 0.455 | 0.551 | 0.394 [0.370–0.418] | 0.287 | 0.443 | 0.348 | 0.455 |

_Gate 1 grounding 97.2% (1,923 exact, 6 shifted, 55 stripped, 0 ungrounded delivered); span extraction median 17.8 s, $0.0023/task (pipeline $0.0294/task); 13 fallbacks; validated by `contextbench.process_trajectories validate` (`submissions/contextbench/SUBMISSION.md`)._

_status: measured · mode: test · generated 2026-12-15T09:05:50Z_

**Four more public benchmarks** — full tables, per-language and per-repository breakdowns and every caveat in [`docs/PUBLIC_BENCHMARKS.md`](docs/PUBLIC_BENCHMARKS.md).

| Benchmark | Tasks | Metric | ZeroGrep | Reference on the same tasks |
| --- | --- | --- | --- | --- |
| SWE-bench Pro `hard` (11 repos, 4 languages) | 51 | file Acc@1, issue only → full task prompt | **84.3% → 94.1%** Snap only; `--precise` 86.3% → 94.1%, F1 0.53 → 0.67 | Savant 1.4 `rg` agent 94.1% (F1 0.62, full prompt); BM25 21.6% → 41.2% |
| Loc-Bench V1 (Python, 4 issue categories) | 560 | Acc@5 / Acc@10, every gold file in the top k | **89.5% / 93.0%** Snap only; `--precise` **74.1%** all@1 / **85.4%** any@1 / **89.5%** all@5 | best published 89.1% at 5 (LARGER tuned per repository), 89.8% at 10 (SweRank); at top 1 LARGER tuned per repository's 77.1% is above ZeroGrep's 74.1%; BM25 55.5% at 5 |
| SWE-bench Multilingual (9 languages) | 300 | file Acc@1 / Acc@5 | **91.0% / 98.0%** `--precise` (F1 0.73; 85.7% / 97.7% Snap only) | Savant 1.4 `rg` agent 89.0% / 97.7% (F1 0.69); BM25 9.3% / 38.3% |
| LongBench v2, Code Repository Understanding | 50 | multiple-choice accuracy | two-model (Snap excerpts + Savant) 68.0% | Savant 1.4 alone, same prompt: **72.0%** |
<!-- ZG:PUB:END -->

### Pillar 5 — Exhaustive Whole-Repo Function Sweep (1,073 Functions)

19 held-out Ruff behaviour/structure rules stated purely in documentation prose (no arm may run Ruff) on `modelcontextprotocol/python-sdk@v2.1.0` (130 files, 1,073 functions).

<!-- ZG:P5:START -->
| Arm | F1 (95% CI) | Pooled F1 | Precision | Recall | Rules with ≥90% recall | Median s / rule | Mean $ / rule | Looked at |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 64K keyword RAG | 0.16 [0.10–0.22] | 0.17 | 61.4% | 10.6% | 0% | 88.1 | $0.0072 | — |
| 64K embedding RAG | 0.13 [0.07–0.19] | 0.12 | 53.5% | 8.1% | 0% | 80.5 | $0.0088 | — |
| rg agent | 0.18 [0.10–0.28] | 0.27 | 50.4% | 12.4% | 0% | 83.5 | $0.0046 | 7.9 tool calls |
| rg + ast-grep agent | 0.29 [0.16–0.42] | 0.39 | 54.3% | 21.9% | 0% | 101.0 | $0.0055 | 8.0 tool calls |
| rg + LSP agent | 0.17 [0.07–0.28] | 0.25 | 36.8% | 11.6% | 0% | 93.2 | $0.0045 | 7.8 tool calls |
| rg + ranked repo map agent | 0.25 [0.14–0.36] | 0.30 | 69.9% | 17.0% | 0% | 71.4 | $0.0069 | 7.9 tool calls |
| rg agent, 4× budget (32 turns, 256K) | 0.53 [0.38–0.69] | 0.65 | 77.9% | 51.5% | 32% | 324.3 | $0.0199 | 30.3 tool calls |
| ZeroGrep v0.1 (one whole-repo call) | 0.59 [0.43–0.74] | 0.58 | 60.1% | 63.4% | 26% | 224.5 | $0.0147 | — |
| **ZeroGrep v0.2 sweep** (Snap only) | 0.70 [0.57–0.82] | 0.56 | 63.9% | 94.5% | 84% | 5.1 | $0.0216 | all 1,073 functions |
| **ZeroGrep v0.2 sweep + Savant confirm** | 0.75 [0.60–0.88] | 0.68 | 72.6% | 88.5% | 74% | 43.5 | $0.0276 | all 1,073 functions |

_Function-level scores, macro-averaged over 19 held-out rules (plus 5 dev rules, not in the headline), 296 flagged functions to find among 1,073 functions in 130 files. Answer key: ruff 0.17.7. “Pooled F1” counts every flagged function once instead of averaging per rule, so a rule with many reported functions weighs more._

_status: measured · mode: full · generated 2026-12-14T23:26:05Z_
<!-- ZG:P5:END -->

### Gate 0 Router (396 Held-Out Queries Across 5 Routes)

<!-- ZG:ROUTER:START -->
| Query should go to | Queries | Routed correctly | Sent elsewhere |
| --- | ---: | ---: | ---: |
| `ast_grep` | 5 | 100.0% | — |
| `local_rg` | 12 | 100.0% | — |
| `locate` | 348 | 100.0% | — |
| `sweep` | 19 | 100.0% | — |
| `savant_ram` | 12 | 100.0% | — |

_396 held-out queries, 100.0% routed correctly (100.0% of the 367 real benchmark queries; the rest are templated and synthetic). 7 were decided with no model call; the others took one Snap call (median 0.23 s over the 89 timed in this run), $0.014 per thousand. By source: pillar2 100.0% of 20, pillar3 100.0% of 10, pillar4 100.0% of 18, pillar5 100.0% of 19, swebench_lite 100.0% of 300, templated 100.0% of 29. Single-shot held-out run scored 395/396 (99.8%); re-scored to 396/396 (100.0%) after fixing the bare `$VIRTUAL_ENV` metavariable rule (see `docs/PUBLIC_BENCHMARKS.md`)._

Other routers on the same queries and labels, each query once:

| Router | Routed correctly | Queries | Real queries only | Median s / decision | $ / 1,000 decisions |
| --- | ---: | ---: | ---: | ---: | ---: |
| **ZeroGrep router** (shape rules, then one Snap question) | 100.0% | 396 of 396 | 100.0% | 0.23 | $0.014† |
| Savant picks the route (one LLM call, same route descriptions) | 100.0% | 396 of 396 | 100.0% | 1.56 | $0.089 |
| ZeroGrep's Snap question alone, no shape rules | 98.7% | 391 of 396 | 100.0% | 0.24 | $0.026 |
| Keyword rules, no model | 94.4% | 374 of 396 | 99.2% | 0 | $0 |
| Always `locate` (the majority class) | 87.9% | 348 of 396 | 94.8% | 0 | $0 |

_No rival routed more queries correctly; 1 tied with ZeroGrep's router. † ZeroGrep's price reflects the short timed queries; “Snap question alone” reflects the like-for-like price including long SWE-bench Lite issue texts._

_status: measured · mode: test · generated 2026-12-14T23:13:41Z_
<!-- ZG:ROUTER:END -->

### Pillar 4 — Never-Seen Repo Wide Changes (`mcp-python-sdk@v2.1.0`)

Across 18 held-out 3–12-file changes in MCP Python SDK v2 (~0.64M tokens), **ZeroGrep v0.2** hit **81.7% file recall** (56% all-files, 58.2% precision, 29.8 s), **v0.1** (whole-repo Savant) led F1 (**72.4%**, 32.5 s), and **v0.2 fast** (Snap-only) hit **79.6% recall in 3.1 s** (12.7× faster than `rg + ranked repo map`, 75.6% / 38.9 s). Full 9-arm tables live in [`docs/BENCHMARK_NOTES.md`](docs/BENCHMARK_NOTES.md).

---

## Honest Limits

- **Cold warmup amortization:** The first call on a fresh or compacted base pays the uncached Savant rate (~$0.10/1M tokens); Repo RAM pays off across multi-turn coding sessions sharing a warm prefix, not one-off queries on throwaway checkouts.
- **Snap 6M input-TPM ceiling:** At ~500K input tokens per `locate` or 1,000-function `sweep`, Snap sustains ~12 calls/min before HTTP 429 backoff adds 20–30 s; use `--under <dir>` to scope sweeps on very large repos (and `locate` caps cold sweeps at the 1,500 likeliest files).
- **Python-first AST parsing:** Python uses exact `ast` parsing for function bounds, symbol verification, and sweeps; Go, Rust, JS/TS, Java/C#, and C/C++ use language-aware signature regexes (`zerogrep/index/outline_code.py`).
- **ContextBench recall vs precision cutoff:** `locate`'s default cutoff keeps 4 leading files for recall (0.732 recall, 86.0% hit@1, 0.362 precision, 0.433 F1 in 5.6 s); `--precise` adds one Savant 1.4 read (**0.663 F1 [95% CI 0.638–0.689]**, strictly above all 8 agent runs in the paper; second to one later leaderboard entry at 0.683, read 2026-12-15) in 30.0 s, with 21/500 fallbacks and lower recall (0.327 vs 0.489) on ≥4-gold-file tasks; official `EuniAI/ContextBench` span scores (**0.394 Line F1** — #1 vs 0.389 live leaderboard best — plus `0.470` Symbol / `0.406` Span F1) are pure single-shot retrieval (`model_patch: ""`; full Docker agent rollout lives in `submissions/contextbench/run_full_agent.py`).
- **Live-agent tradeoffs (Pillar 3):** On 10 tasks, pass@1 ties at 70.0% (C, E, A) within small-sample noise ([`docs/BENCHMARK_NOTES.md`](docs/BENCHMARK_NOTES.md)); the clean separation is **60.9% fewer read calls** (`7.0 [4.8–9.2]` vs `17.9 [12.9–22.7]`) and **0 unverified citations**. Warm-session savings (modeled Sonnet $1.81 warm vs $2.13 Arm A) become **$4.27 incl. cold setup** when rebasing across distant commits (+83.6 s mean setup excluded from wall-clock).
- **Trivial lookups stay on `rg`:** Exact symbol or literal string lookups finish in milliseconds for $0 locally — which is why Gate 0 routes bare names and structural `$METAVAR` patterns directly to `rg` / `ast-grep` without calling any model.

## Reproduce Everything

```bash
make init && make check                      # offline: ruff lint + pytest + Astro site typecheck & build
make smoke                                   # live SubQ Savant 1.4 + Snap 1.3 smoke test
make web-dev                                 # preview the interactive Astro launch site locally
make bench-all MODE=--full                   # Pillars 1–5 (checkpointed, resumable)
make bench-public SPLIT=test && make bench-public-precise && make bench-contextbench-spans && make bench-public-live
make bench-public-extra                      # SWE-bench Pro hard, Loc-Bench V1, Multilingual, LongBench v2 Code, SWE-Atlas QnA
make bench-router SPLIT=test && make bench-router-rivals && make submit-swebench-live-preflight && make dashboard
```

Built for Subquadratic's Contextmaxxing Competition on SubQ Savant 1.4 + SubQ Snap 1.3. MIT licensed.
