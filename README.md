<p align="center">
  <a href="https://yigitkucuk.com/zerogrep/#film">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.png" />
      <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-light.png" />
      <img src="docs/assets/hero-light.png" alt="ZeroGrep — Grep was a workaround for small windows. Open-source Repo RAM for coding agents." width="100%" />
    </picture>
  </a>
</p>

<p align="center">
  <a href="https://yigitkucuk.com/zerogrep/"><strong>Website</strong></a> ·
  <a href="https://yigitkucuk.com/zerogrep/#film">Demo (0:48)</a> ·
  <a href="#install">Install</a> ·
  <a href="#benchmarks">Benchmarks</a> ·
  <a href="#claude-opus-55-ab">Opus 5.5 A/B</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#tools">Tools</a> ·
  <a href="#limits">Limits</a> ·
  <a href="docs/PUBLIC_BENCHMARKS.md">Full report</a>
</p>

**ZeroGrep** is open-source Repo RAM for coding agents. It packs a repository, its sibling dependencies, and its git history into one byte-stable [SubQ Savant 1.4](https://subq.ai/savant) prefix (up to 3.35M of Savant's 4M tokens), appends working-tree edits as an immutable diff tail to stay **99.99% cached**, and verifies every cited `file:line` against disk before returning it over MCP. [SubQ Snap 1.3](https://subq.ai/snap) handles `0.23 s` query routing, cold-repository triage, and whole-repository function sweeps.

## Install

Requires a [SubQ API key](https://console.subq.ai) in `SUBQ_API_KEY`. Zero clone needed: `uvx` runs ZeroGrep directly from GitHub.

```bash
# Claude Code (run from your repository root)
claude mcp add zerogrep \
  --env SUBQ_API_KEY=$SUBQ_API_KEY \
  -- uvx --from git+https://github.com/yigitkucuk/zerogrep \
  zerogrep serve-mcp --root "$PWD"
```

<details>
<summary>Codex, Pi, Cursor, OpenCode, and local CLI</summary>

**Codex:**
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
uv run zerogrep review --root /path/to/repo --shuffle-diff               # multi-roll whole-repo PR review
uv run zerogrep audit --root /path/to/repo                               # whole-repo security audit (CVSS)
uv run zerogrep triage --root /path/to/repo --since HEAD~50              # silent-fix commit triage
uv run zerogrep hunt --root /path/to/repo                                # sharded bug hunt (read-only diffs)
uv run zerogrep spans --root /path/to/repo "where is X parsed?" a.py     # disk-verified line ranges
uv run zerogrep install --client claude --apply                          # writes MCP config (claude|cursor|codex|opencode)
```

</details>

## Benchmarks

### Audits, PR review, and sweeps

| Benchmark | Scope | ZeroGrep | Reference |
| --- | --- | ---: | --- |
| **Snyk VulnBench 2.0** (micro F1) | 20 apps, 108 vulns | **87.4%** (`97/108` R, `$1.11`) | 84.6% Opus 5.5 (`$5.72`, 5.2× cost) |
| **VulnBench 2.0 ≥500K** (recall) | 3 apps, 17 vulns | **88.2%** (`15/17`) | 58.8% Opus 5.5 (`10/17`) |
| **GitHub ReviewBench** *(grounded)*¹ | 219 PRs | **97.0%** H+M P · **79.7** high F1 (`$0.25/PR`) | **#1/25** H+M P · #2/25 high P (`98.4%`) · #3 high F1 |
| **CodeReview50, Kodus** (recall / F2) | 50 PRs, 136 goldens | **59.6%** / 55.8 (`$0.059/PR`) | 58.8% / 61.3 GPT-6.3 Astra (`$4.21/PR`, 72×) |
| **CodeReview50, Martian** (all F1) | 50 PRs, Opus judge | **51.8** (52.4 core) | 48.7 `claude-code` · 48.3 `sourcery` |
| **PatchlessBench 1.0.0** (prec / rec)² | 40 public eps, 300 s | **63.2%** / 34.3% (`$0.12/ep`) | 57.6% / 54.3% GPT-6.2 Astra |
| **Whole-repo sweep** (macro F1, P5) | 19 rules × 1,073 fns | **84.6** (`140.7 s`, +Savant) | 53.2 `rg` agent 4× budget (`324 s`) |

### Code localization

| Benchmark | Scope | ZeroGrep | Best published / reference |
| --- | --- | ---: | --- |
| **SWE-bench Lite** (Acc@1 / @5) | 274 func-edits (300 all) | **89.1% / 97.5%** (88.7% all) | 86.1% FastCode · 97.1% SweRank + GPT-4.1 |
| **Loc-Bench V1** (all-gold @10 / @5) | 560 Python issues | **93.4%** (`ft16`) / **89.5%** | 89.8% SweRankLLM · 89.1% LARGER |
| **ContextBench** (Line F1, official) | 500 tasks, 8 langs | **40.5** (`0.682` File F1) | 38.9 JiuwenSwarm (top of 16, Dec 15) |
| **SWE-bench Multilingual** (Acc@1 / @5 / @10) | 300 issues, 9 langs | **91.0% / 98.0%** (**99.7%** @10 `ft16`) | 89.0% / 97.7% Savant `rg` agent |
| **SWE-bench-Live** (Acc@1 / @5) | 300 issues (2024–25) | **86.7% / 96.7%** | 86.0% / 95.7% Savant `rg` + LSP agent |
| **LongBench v2 Code** (accuracy) | 50 repos (≤4.9M tok) | **72.0%** (Savant 1.4) | 44% human experts (paper) |

<sub>¹ Judged locally with `claude-opus-5-5` (live `review-bench.ai` uses Claude Sonnet 5 for labeling and lists Claude Opus 5 for Harbor runs; `test 25` agreed `75.0 == 75.0` vs. Haiku). `23.5` total / `0.82` high comments per PR; strict unmatched-as-FP precision is `23.7%`. Ahead of Copilot Max (`75.7` high F1), behind OhMyBug (`83.0`) and intent-review-agent (`82.2`). ² 3 episodes hit the 300 s cutoff with 0 alerts. Localization rows measure finding code, not patch resolution; published baselines are from their papers or the Dec 15 ContextBench leaderboard. See <a href="docs/PUBLIC_BENCHMARKS.md">docs/PUBLIC_BENCHMARKS.md</a> for ablations and confidence intervals.</sub>

## Claude Opus 5.5 A/B

23 paired runs across 6 workflows using identical isolated `claude-opus-5-5 --effort high` (`--strict-mcp-config`, `--setting-sources ""`, `Read,Glob,Grep`, plus read-only `git` Bash on ReviewBench only). The ZeroGrep arm adds `mcp__zerogrep__*`; all costs include SubQ spend ([`results/public_opus55_ab.json`](results/public_opus55_ab.json)).

| Suite (`n` paired runs) | Outcome (standard → with ZeroGrep) | Agent tokens | Total cost *(incl. SubQ)* | Tool calls |
| --- | --- | ---: | ---: | ---: |
| **MCP-SDK audit** (`1`, 1,073 fns) | Hit 45-turn cap → **done in 37t (31 sites)** | 5.36M → **512K (−90.4%)** | $2.86 → **$0.95 (−66.8%)** | 74 → **36** |
| **Pillar 5 Ruff graded** (`6` rules, 101 GT) | 95.7% → **99.0%** F1 (`8 → 2` FP, `101/101` R) | 10.58M → **9.51M (−10.1%)** | $9.33 → **$9.00 (−3.6%)** | 246 → **240** |
| **VulnBench ≥500K** (`3` apps, 17 GT) | 90.9% → **97.0%** F1 (`1 → 0` FP, `100%` P) | 983K → **355K (−63.9%)** | $1.48 → **$0.90 (−39.3%)** | 54 → **34** |
| **ReviewBench giant PRs** (`3` PRs, 319 files)<sup>*</sup> | 47.7% → **76.9%** strict P, 30.1 → **32.0%** F1 | 8.27M → **3.27M (−60.5%)** | $5.80 → **$3.32 (−42.7%)** | 93 → **66** |
| **Subtotal: exhaustive (`13` runs)** | Higher F1 & precision on every graded suite | **25.19M → 13.65M (−45.8%)** | **$19.47 → $14.16 (−27.3%)** | **467 → 376** |
| *Boundary: FastAPI 2.66M blast radius (`5` PRs)†* | **19/23** vs. 10/23 TP (`pr18` timed out 600 s) | 1.05M → **621K (−40.8%)**† | $1.35 → **$1.04 (−22.8%)**† | 55 → **32**† |
| *Boundary: mcp-sdk 130-file locate (`5` PRs)* | **18/32** vs. 15/32 TP (67.9% vs. 61.2% F1) | 530K → 647K (+22.2%) | $0.96 → $1.23 (+27.5%) | 40 → 43 |

<sub><sup>*</sup>On <code>Claude-Code-Agent-Monitor #58</code> (113 files, 25 high bugs), both arms hit their turn cap with 0 findings (<code>46&gt;45</code> standard at 4.96M tok; <code>31&gt;30</code> with ZeroGrep after the 20 min MCP timeout at 1.67M tok). Grounded recall across the 3 PRs was <code>22/109</code> (with ZeroGrep) vs. <code>24/109</code> (standard), both at <code>100%</code> grounded precision. †Excludes <code>pr18</code>'s 600 s timeout (4 completed pairs) and the one-time <code>$0.25</code> warmup. Savant-backed suites trade wall-clock time for tokens and accuracy (<code>5,379 s</code> vs. <code>1,840 s</code> across the 13 exhaustive runs); Snap-backed MCP-SDK was <code>37.8%</code> faster (<code>129 s</code> vs. <code>207 s</code>). An earlier single-run <code>Claude Fable 5.2</code> audit on MCP-SDK cut tokens <code>81%</code> (<code>2.61M → 499K</code>, <code>$4.99 → $1.72</code>; <a href="web/data/agent-runs.json">web/data/agent-runs.json</a>).</sub>

## Architecture

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-light.png" />
    <img src="docs/assets/architecture-light.png" alt="ZeroGrep architecture: Coding agent -> SubQ Snap 1.3 router -> SubQ Savant 1.4 byte-stable Repo RAM prefix with append-only diff tail -> Disk verifier" width="100%" />
  </picture>
</p>

- **SubQ Savant 1.4 (Repo RAM & deep reads):** Serializes docs, source, tests, git history, and sibling dependencies into a deterministic, secret-scrubbed prefix (`messages[0..1]`), with working-tree edits appended as `<delta rev=N>` unified diffs (`messages[2]`). Across 10 live edits on a 2.54M-token FastAPI + Starlette + Pydantic stack, cache hits stay at **99.99%** vs. **48.7%** for naive repacking (**5.6× cheaper**, `10/10` vs. `7/10` edit awareness). On 20 held-out FastAPI PRs (same model, paths stripped), 2.5M-token Repo RAM recovers **73.9%** of touched files vs. **63.1%** for 64K keyword RAG (**71.1%** vs. **53.6%** with zero shared keywords), and cuts live-agent read calls by **60.9%** in Pillar 3.
- **SubQ Snap 1.3 (routing, triage & sweeps):** Runs batched calibrated `choice`, `noul`, and `score` calls (`/v1/systemone`, `$0.04/1M` input). Routes queries in **0.23 s** median (**396/396** post-fix; **395/396** single-shot), performs full-text 384K listwise reranking (`ft16`, hitting **99.7%** Acc@10 on Multilingual and **93.4%** ALL@10 on Loc-Bench with zero Savant calls), propagates verified PR findings to sibling files (**+3.84** high F1 in `21.7 s` for `$0.16` on ReviewBench), skims extracted spans (`$0.001/task`), and sweeps every function in parallel (**94.5%** recall in `13.8 s/rule`).
- **Gate 1 & Gate 2 verification:** Every file path, line span, and symbol is checked against disk before delivery (**0 unverified citations**); Snap scores relevance, support, and abstention sufficiency.

<details>
<summary>Example: FastAPI PR #16520 at 2.5M vs. 64K tokens (6/6 vs. 0–3/6)</summary>

Same `subq-savant-1.4` model, same prompt, paths stripped (`pr03` in `results/pillar2_pr_localization.json`):

| File in [FastAPI #16520](https://github.com/fastapi/fastapi/pull/16520) | ZeroGrep (2.5M) | Embed RAG (64K) | Keyword RAG (64K) | `rg` | `ast-grep` | LSP | Repo map |
| --- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `applications.py` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | – |
| `tutorial003_py310.py` | ✓ | ✓ | – | – | – | – | – |
| `tutorial004_py310.py` | ✓ | ✓ | ✓ | – | – | – | – |
| `test_tutorial002.py` | ✓ | – | – | – | – | – | – |
| `test_tutorial003.py` | ✓ | – | – | – | – | – | – |
| `test_tutorial004.py` | ✓ | – | – | – | – | – | – |
| **Found** | **6 / 6** | 3 / 6 | 2 / 6 | 1 / 6 | 1 / 6 | 1 / 6 | 0 / 6 |

</details>

## Tools

ZeroGrep exposes **16 MCP tools** over stdio plus two resources (`zerogrep://status`, `zerogrep://manifest`).

| Tool | Engine | Purpose |
| --- | --- | --- |
| `zerogrep_surgical_brief` | Savant 1.4 | Files, line ranges, symbols, callers, tests, and commits needed for a fix |
| `zerogrep_blast_radius` | Savant 1.4 | Downstream callers, cross-repo contracts, docs, and tests affected by a diff |
| `zerogrep_check_invariants` | Savant 1.4 | Unwritten conventions a change omits or violates, with verified exemplars |
| `zerogrep_git_archaeology` | Savant 1.4 | Joins git history with live source to explain why code exists |
| `zerogrep_verify_change` | Savant 1.4 | FocusPack pre-finish check of `git diff` for parity gaps and missing tests |
| `zerogrep_review_pr` | Snap + Savant | Cached multi-roll PR review, adversarial verifier, and sibling-bug propagation |
| `zerogrep_audit_security` | Snap + Savant | Whole-repo vulnerability audit with attacker-reachability verification |
| `zerogrep_triage_commits` | Snap + Savant | Screens a commit window for silent security fixes |
| `zerogrep_hunt_bugs` | Savant 1.4 | Sharded bug hunt returning verified, read-only unified diffs |
| `zerogrep_locate` | Snap + Savant | Cold-repo file ranking (`ft16` reranking + optional Savant `precise=true`) |
| `zerogrep_spans` | Snap + Savant | Gate-1-verified line ranges and symbols with Snap ordinal span skimming |
| `zerogrep_sweep` | Snap + Savant | Judges every function in parallel against a plain-English rule |
| `zerogrep_smart_query` | Snap 1.3 | Routes a question to `ast-grep`, `rg`, `locate`, `sweep`, or Repo RAM |
| `zerogrep_warm` | Savant 1.4 | Pre-warms the server-side prefix cache for the base snapshot |
| `zerogrep_compact` | Local | Bakes accumulated diff tails into a fresh base snapshot |
| `zerogrep_cache_status` | Local | Prefix SHA-256, delta revision, cache hit rate, and spend |

## Limits

- **ReviewBench judge and length caps:** Judged locally with `claude-opus-5-5` (live `review-bench.ai` uses Sonnet 5 for labeling and lists Opus 5 for Harbor runs). `10/219` PRs hit `finish_reason=length` in the additive `rb-v4` pass and kept their `77.96` base findings.
- **Wall-clock latency:** Multi-pass Savant runs are slower than a single diff pass (VulnBench `406 s/app` vs. `42.6 s/app` for one isolated Opus 5.5 run; `5,379 s` vs. `1,840 s` across the 13 exhaustive Opus 5.5 A/B pairs).
- **Short lookups:** On a 1M-context agent, narrow scoped queries favor native `Read`/`Grep` (see the two boundary rows above). Gate 0 routes literal and `$METAVAR` lookups straight to `rg` / `ast-grep` for `$0`.
- **Precision, recall, and sample sizes:** CodeReview50 `#1` recall (`59.6%`) trades off lower precision (`44.5%` vs. `74.2%` Astra). PatchlessBench reaches `34.3%` recall under its 300 s cap. VulnBench `≥500K` is `n = 3` (directional, and a fresh Dec 18 Opus 5.5 run scored `15/17` vs. `10/17` in the Dec 17 isolated run). Pillar 3 `pass@1` ties at `70.0%` (`n = 10`).
- **Context cap and warmup:** Repo RAM caps at `3.35M` tokens and incurs a one-time cold fill (`~$0.10/1M` tokens, `83.6 s` mean in Pillar 3) amortized over a session. Larger repositories fall back to Snap 1.3 (up to 1,500 candidate files in `locate`).
- **Rate limits and parsing:** Snap's 6M input-TPM ceiling sustains roughly 12 cold `locate` or 1,000-function `sweep` calls per minute; use `--under <dir>` on large trees. Python uses stdlib `ast`; other languages use `tree-sitter` with a regex fallback.

## Reproduce

```bash
make init && make check             # offline: ruff lint + pytest + static site check & build
make smoke                          # live SubQ Savant 1.4 + Snap 1.3 smoke test
make web-dev                        # preview the static site locally
make bench-all MODE=--full          # Pillars 1–5 (checkpointed, resumable)
make bench-public SPLIT=test && make bench-public-precise && make bench-contextbench-spans && make bench-public-live
make bench-public-extra && make bench-router SPLIT=test && make dashboard
```

<details>
<summary>Full auto-generated benchmark tables (Pillars 1–3, 5, public localization, router)</summary>

Generated from `results/*.json` by `scripts/render_readme_tables.py` (`make dashboard`). Corpus for Pillars 1–3: `fastapi@0.140.13` + `starlette@1.3.1` + `pydantic@v2.13.4` + 380 commits (~2.54M–2.84M tokens); held-out commits follow the pin (`0.140.13..0.167.0`). Pillar 4 (MCP Python SDK v2 wide changes) and protocol notes live in [`docs/BENCHMARK_NOTES.md`](docs/BENCHMARK_NOTES.md).

### Pillar 1 — Diff-tail prefix-cache stability (10 live edits)

<!-- ZG:P1:START -->
| Method | Mean cache hit % | Mean TTFT (s) | Mean total (s) | 10-edit cost ($) | Edit awareness |
| --- | ---: | ---: | ---: | ---: | ---: |
| Naive repack | 48.69% | 87.33 | 88.94 | $1.43 | 70.0% (7/10) |
| **ZeroGrep diff tail** | 99.99% | 39.49 | 41.63 | $0.2561 | 100.0% (10/10) |

Cost reduction: 5.6× · Prefix SHA identical on all turns: yes

_status: measured · mode: full · generated 2026-12-14T09:37:11Z_
<!-- ZG:P1:END -->

### Pillar 2 — Cross-repo PR localization & grounding (2.5M tokens)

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

### Pillar 3 — Live coding agent, pytest-verified (10 upstream fixes)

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

### Public localization suites

<!-- ZG:PUB:START -->
**SWE-bench Lite, file localization** — all 300 test issues, scored once.

| Arm | Acc@1 | Acc@3 | Acc@5 | Acc@10 | MRR@10 | Median s / issue | Mean $ / issue |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| BM25 (local, no model) | 36.3% | 57.7% | 68.3% | 78.0% | 0.497 | 0.0 | $0.0000 |
| **ZeroGrep `locate`** (Snap only) | 84.0% | 95.7% | 96.3% | 98.0% | 0.899 | 18.1 | $0.0263 |
| **ZeroGrep `smart_query`** (router, then `locate`) | 84.0% | 95.7% | 96.3% | 98.0% | 0.899 | 18.6 | $0.0263 |
| **ZeroGrep `locate --precise`** (Snap top-10 + Savant 1.4 rerank) | 88.7% | 96.3% | 96.7% | 97.3% | 0.923 | 25.8 | $0.0261 |

The same runs on the issues whose patch edits an existing function, the subset published tables score:

| Arm | Issues | Acc@1 | Acc@3 | Acc@5 | Acc@10 |
| --- | ---: | ---: | ---: | ---: | ---: |
| BM25 (local, no model) | 274 | 36.5% | 58.4% | 69.7% | 79.6% |
| **ZeroGrep `locate`** (Snap only) | 274 | 83.9% | 96.0% | 96.7% | 98.5% |
| **ZeroGrep `smart_query`** (router, then `locate`) | 274 | 83.9% | 96.0% | 96.7% | 98.5% |
| **ZeroGrep `locate --precise`** (Snap top-10 + Savant 1.4 rerank) | 274 | 89.0% | 97.1% | 97.5% | 98.2% |

_candidates: every .py file at base_commit that is not a test file (is_test_path) and <= 1 MB; the router sent 100.0% of the issues to `locate`; any other route counts as a miss; `--precise` reranks the stored Snap top-10 with one Savant 1.4 call (policy `savant_first` fixed on dev/bigdev; 16 fallbacks returned the Snap ranking)._

_status: measured · mode: test · generated 2026-12-17T22:11:28Z_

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
| **ZeroGrep `locate`** (Snap only) | 0.735 | 0.356 | 0.429 | 0.818 | 86.8% | 5.4 | 11.0 | $0.0237 |
| **ZeroGrep `locate --precise`** (the same ranking, then one Savant read) | 0.674 | 0.820 | 0.682 | 0.818 | 86.8% | 2.1 | 67.7 | $0.0444 |

ZeroGrep `locate` by language:

| Language | Tasks | Recall | Precision | F1 |
| --- | ---: | ---: | ---: | ---: |
| python | 266 | 0.794 | 0.358 | 0.447 |
| typescript | 66 | 0.675 | 0.290 | 0.369 |
| javascript | 60 | 0.571 | 0.424 | 0.417 |
| go | 40 | 0.766 | 0.421 | 0.501 |
| c | 23 | 0.701 | 0.286 | 0.376 |
| rust | 20 | 0.844 | 0.358 | 0.441 |
| java | 15 | 0.540 | 0.321 | 0.354 |
| cpp | 10 | 0.595 | 0.269 | 0.361 |

_gold: 3.5 files per task on average, 99.3% of them exist at the base commit and are indexable; median repository: 1,940 files; 288 tasks went through the large-repository gate (1,500 files)._

_Computed after the run from the ranking it stored, not an arm declared before it: returning only the first file would score precision 0.868, recall 0.500, F1 0.572; the first two, 0.605 / 0.604 / 0.528. `locate` returned 5.4 files because its cut-off keeps four leaders. Picking a cut-off from these numbers would be tuning on the test set, so the default was left alone._

_The `--precise` row was added after the first run and is not as clean as it: the idea of a tighter answer came from the post-hoc numbers above. Its policy was then chosen on 30 dev tasks and scored once on these 500. The Snap ranking is the one the first run stored; only the Savant read of its 16 best-ranked files is new, 5 at a time. 2 reads timed out, failed or kept nothing, and those tasks return the default answer. Seconds and dollars are the first call plus the read. F1 0.682 (95% interval over tasks 0.658 to 0.708) is above all 8 published agent runs (best 0.63) — the entire 95% interval sits above 0.634; the default answer is below 6 of 8 published agent runs. Those runs come from the benchmark's paper and score every file an agent opened in a whole session, so this is a comparison across papers, not one experiment. The live leaderboard has grown since the paper: read on 2026-12-15 it lists 16 systems, and its best file F1 is 0.683 (openJiuwen-JiuwenSwarm + DeepSeek-V4-Pro), above this row._

_status: measured · mode: test · generated 2026-12-17T09:34:35Z_

**Official `EuniAI/ContextBench` Evaluator (`contextbench.evaluate`)** — 500 tasks, Gate-1-grounded spans over `locate --precise`.

| Granularity | Macro Cov | Macro Prec | Macro F1 (95% CI) | Micro Cov | Micro Prec | Micro F1 | AUC-Cov |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| File | 0.674 | 0.820 | 0.682 [0.657–0.707] | 0.444 | 0.742 | 0.556 | 0.674 |
| Symbol / Def | 0.617 | 0.487 | 0.453 [0.430–0.474] | 0.413 | 0.395 | 0.404 | 0.617 |
| Span (IoU) | 0.562 | 0.488 | 0.410 [0.386–0.434] | 0.385 | 0.340 | 0.361 | 0.562 |
| Line | 0.563 | 0.474 | 0.405 [0.381–0.428] | 0.365 | 0.338 | 0.351 | 0.563 |

_Gate 1 grounding 96.9% (7,775 exact, 16 shifted, 253 stripped, 0 ungrounded delivered); span extraction median 36.1 s, $0.0063/task (pipeline $0.0507/task); 1 fallbacks; validated by `contextbench.process_trajectories validate` (`submissions/contextbench/SUBMISSION.md`)._

_status: measured · mode: test · generated 2026-12-17T14:54:48Z_

**Four more public benchmarks** — full tables, per-language and per-repository breakdowns and every caveat in [`docs/PUBLIC_BENCHMARKS.md`](docs/PUBLIC_BENCHMARKS.md).

| Benchmark | Tasks | Metric | ZeroGrep | Reference on the same tasks |
| --- | --- | --- | --- | --- |
| SWE-bench Pro `hard` (11 repos, 4 languages) | 51 | file Acc@1, issue only → full task prompt | **84.3% → 94.1%** Snap only; `--precise` 86.3% → 94.1%, F1 0.53 → 0.67 | Savant 1.4 `rg` agent 94.1% (F1 0.62, full prompt); BM25 21.6% → 41.2% |
| Loc-Bench V1 (Python, 4 issue categories) | 560 | Acc@5 / Acc@10, every gold file in the top k | **89.5% / 93.4%** Snap only; `--precise` **74.1%** all@1 / **85.4%** any@1 / **89.5%** all@5 | best published 89.1% at 5 (LARGER tuned per repository), 89.8% at 10 (SweRank); at top 1 LARGER tuned per repository's 77.1% is above ZeroGrep's 74.1%; BM25 55.5% at 5 |
| SWE-bench Multilingual (9 languages) | 300 | file Acc@1 / Acc@5 | **91.0% / 98.0%** `--precise` (F1 0.73; 87.0% / 99.3% Snap only) | Savant 1.4 `rg` agent 89.0% / 97.7% (F1 0.69); BM25 9.3% / 38.3% |
| LongBench v2, Code Repository Understanding | 50 | multiple-choice accuracy | two-model (Snap excerpts + Savant) 68.0% | Savant 1.4 alone, same prompt: **72.0%** |
<!-- ZG:PUB:END -->

### Pillar 5 — Exhaustive whole-repo function sweep (1,073 functions)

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
| **ZeroGrep v0.2 sweep** (Snap only) | 0.70 [0.56–0.82] | 0.56 | 63.8% | 94.5% | 84% | 13.8 | $0.0216 | all 1,073 functions |
| **ZeroGrep v0.2 sweep + Savant confirm** | 0.85 [0.75–0.93] | 0.83 | 82.2% | 93.9% | 79% | 140.7 | $0.0287 | all 1,073 functions |

_Function-level scores, macro-averaged over 19 held-out rules (plus 5 dev rules, not in the headline), 296 flagged functions to find among 1,073 functions in 130 files. Answer key: ruff 0.17.7. “Pooled F1” counts every flagged function once instead of averaging per rule, so a rule with many reported functions weighs more._

_status: measured · mode: full · generated 2026-12-16T14:53:08Z_
<!-- ZG:P5:END -->

### Gate 0 router (396 held-out queries)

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

</details>

---

[Public benchmarks](docs/PUBLIC_BENCHMARKS.md) · [Methodology notes](docs/BENCHMARK_NOTES.md) · [Offline dashboard](docs/index.html) · [ContextBench submission](submissions/contextbench/SUBMISSION.md) · Built for Subquadratic's Contextmaxxing Competition on [SubQ Savant 1.4 & Snap 1.3](https://subq.ai) · MIT License
