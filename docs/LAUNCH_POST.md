# ZeroGrep Launch & Submission Kit

- **Repository:** `https://github.com/yigitkucuk/zerogrep`
- **Live Launch Site:** `https://yigitkucuk.com/zerogrep` (built from `web/`; `make web-dev` locally)
- **Launch Video (HyperFrames):** `video/` (`video/renders/zerogrep-launch.mp4`)
- **Single-File Offline Dashboard:** `docs/index.html` (clone and open; zero external requests)
- **Competition:** Subquadratic Contextmaxxing Competition (`https://subq.ai/contextmax`) — deadline **Friday, Dec 18, 2026, 11:59 p.m. PT**
- **Judging Criteria:** (1) **Use of long context** *(official tie-breaker)*, (2) Technical execution, (3) Usefulness, (4) Creativity — plus **Most Viral** (clarity of X post & demo, presentation quality, social reach).

> Option A below is auto-generated from `results/*.json` by `scripts/render_readme_tables.py` (`make dashboard`). Never hand-edit inside the `ZG:LAUNCH` marker block.

---

## Option A — Auto-Generated Tweet + 5-Tweet Technical Thread

<!-- ZG:LAUNCH:START -->
**Tweet**

```text
ZeroGrep: 2.5M-token Repo RAM on SubQ Savant:

- finds 73.9% of PR files vs 63.1% with 64K RAG, same model
- diff-tail edits: 99.99% cache hit, 5.6× cheaper
- #1 SWE-bench 89.0% · Loc-Bench 93.0%

https://github.com/yigitkucuk/zerogrep @subquadratic #BuiltWithSavant #contest
```

**Thread**

```text
1/5 Why one 2.5M-token request: on 20 held-out FastAPI PRs, the same Savant 1.4 model given the whole FastAPI + Starlette + Pydantic stack vs 64K of retrieved context: 73.9% vs 63.1% of the files found; 71.1% vs 53.6% when they share no keyword with the request.
```

```text
2/5 Why 2.5M tokens per call stays cheap: the prefix is byte-stable and edits append to a diff tail. Over 10 live edits: 99.99% prefix-cache hit vs 48.7% naive; $0.2561 vs $1.43 (5.6× cheaper); 10/10 vs 7/10 answers reflect the edit; 2.2× faster TTFT.
```

```text
3/5 Snap 1.3 judges a whole repo's functions or files in one parallel pass, then Savant 1.4 confirms: one audit rule over all 1,073 functions: F1 0.75 vs 0.53 for an rg agent with 4× budget; cold repos: #1 SWE-bench Lite 89.0% Acc@1; #1 Loc-Bench 93.0% Acc@10.
```

```text
4/5 Live coding agent on 10 real FastAPI fixes, graded by the upstream pytest suite (Pillar 3): pass@1 C (+ZeroGrep) 70.0% vs A (rg) 70.0% vs B (RAG) 60.0% vs D (ast-grep) 50.0%; 60.9% fewer read-tool calls; 0 unverified citations; 99.98% warm Savant cache hit.
```

```text
5/5 Drop-in 9-tool MCP server (Claude Code, Cursor, OpenCode, Codex): every cited file:line is checked on disk first; warm Repo RAM amortizes cold setup over a session. Code + dashboard: https://github.com/yigitkucuk/zerogrep @subquadratic #BuiltWithSavant #contest
```

_Generated from results/*.json by `scripts/render_readme_tables.py`; links count as 23 characters._
<!-- ZG:LAUNCH:END -->

---

## Option B — Viral Launch Post (Recommended for X + Video Attachment)

Designed to hook both engineers and judges in the first 2 seconds, while anchoring every claim in measured JSON results (`results/*.json` + `web/data/agent-runs.json`). Attach the 60-second demo video (and `web/public/og.png` as reply/card visual).

**Lead Post (verified ≤280 chars on X):**
```text
ZeroGrep: 2.5M-token Repo RAM on @subquadratic Savant 1.4.

#1 at finding code on:
- SWE-bench Lite: 89.0% Acc@1
- Loc-Bench V1: 93.0% Acc@10
- ContextBench: 39.4 line F1

99.99% cache hit · 81% fewer Claude Code tokens.

https://github.com/yigitkucuk/zerogrep #BuiltWithSavant #contest
```

**Suggested Reply Thread (every reply verified ≤280 chars on X; post beneath the lead tweet):**

1. **Why 2.5M-token full context beats RAG (same-model proof — attach FastAPI #16520 6/6 grid):**
```text
1/4 Same Savant 1.4 model, 20 held-out FastAPI PRs: 2.5M-token full stack vs 64K RAG jumps recall 63.1% → 73.9% (53.6% → 71.1% on zero-keyword files). On FastAPI #16520, ZeroGrep found 6/6 files; every RAG & search agent found 0–3/6.
```

2. **How 2.54M tokens stay cheap while you edit (attach Cache Curve):**
```text
2/4 Repacking after an edit busts the cache (48.7% hit, $1.43 / 10 edits, 7/10 right). ZeroGrep freezes a byte-stable 5-tier prefix and appends live edits as a diff tail: 99.99% cache hit, $0.256 (5.6× cheaper), 2.2× faster TTFT, 10/10 right.
```

3. **Real Claude Code impact + Snap 1.3 sweeps (attach Fable 5.2 table):**
```text
3/4 We asked Claude Code (Claude Fable 5.2) to audit 1,073 functions in mcp-python-sdk for bad-input parsers. One $0.02 ZeroGrep Snap sweep cut agent tokens 81% (2.61M → 499K), total cost 66% ($4.99 → $1.72), time 46%, and tool calls 74% (39 → 10).
```

4. **Drop-in 9-tool MCP server, zero clone required (attach `web/public/og.png`):**
```text
4/4 Zero-clone `uvx` MCP server for Claude Code, Codex, Pi, Cursor (1-click install), and OpenCode. Every file:line is verified on disk (0 unverified citations). MIT, 179 offline tests, full traces in results/: https://github.com/yigitkucuk/zerogrep
```

---

## 60-Second Demo Video Script (Astro Launch Site + Live Terminal)

Record at **1920×1080 (60 fps)** using `make web-dev` (`http://127.0.0.1:5178`) + a clean light-theme terminal (or `docs/index.html` in Record Mode). Every spoken figure is read straight from the screen.

| Time | Visual on Screen | Voice-over |
|---|---|---|
| **0:00–0:08** | **Hero (`web/`):** `#1 at finding code on SWE-bench Lite, Loc-Bench and ContextBench` → hover over `89.0%`, `93.0%`, `39.4`, `99.99%` cards | "Coding agents burn half their turns grepping one file at a time. ZeroGrep puts your entire repository, its dependencies, and its git history — 2.5 million tokens — into one cached SubQ Savant 1.4 prompt. It's #1 on SWE-bench Lite, Loc-Bench, and ContextBench." |
| **0:08–0:18** | **Benchmark Tabs (`#benchmarks`):** click `SWE-bench Lite` → `Loc-Bench` → `ContextBench` → `Multilingual` (`91.0%` vs `rg agent 89.0%`) | "Snap 1.3 scores every file in seconds, then Savant 1.4 reads the top ten side-by-side. That hits 89.0% Acc@1 on SWE-bench Lite, 93.0% Acc@10 on Loc-Bench, 39.4 line F1 on the official ContextBench evaluator, and 91% across nine languages." |
| **0:18–0:28** | **Claude Fable 5.2 (`#fable`) → Long Context (`#long-context`):** show `−81% tokens` / `−66% cost` table, then scroll to FastAPI #16520 `6/6` checkmarks | "In a real Claude Code audit of 1,073 functions, one two-cent ZeroGrep sweep cut agent tokens by 81% and total cost by 66%. And on 20 held-out FastAPI PRs with the exact same Savant model, full 2.5M-token context finds 73.9% of files versus 63.1% for 64K RAG — catching 6 of 6 files on PR #16520 where every baseline missed at least half." |
| **0:28–0:40** | **Prefix Cache (`#cache`):** toggle `Cache hit` → `Total cost` → hover Edit 4 & Edit 10 showing red naive failures vs flat blue `99.99%` line | "The reason multi-million-token Repo RAM stays cheap while you code is our append-only diff tail. Instead of repacking and busting the KV cache down to 48.7%, the base prefix never changes byte-for-byte: 99.99% cache hit across ten live edits, 5.6× cheaper, and 10 out of 10 edit-aware." |
| **0:40–0:52** | **Split-Screen Agent Replay (`#replay`):** watch `Pydantic fields` run side-by-side — `Standard tools: 25 reads, Failed` vs `With ZeroGrep: 3 reads, Passed (2/2 F2P, 4186/4186 P2P)` | "Watch the same coding agent fix a real FastAPI bug side by side. Standard tools burns 25 reads and fails. With one disk-verified ZeroGrep brief, it edits in 3 reads, delivers zero hallucinated citations, and passes all 4,188 pytest tests." |
| **0:52–1:00** | **Install Dock (`#install`) + Terminal:** click Claude Code / Cursor tabs, paste `uvx` command, show `zerogrep doctor` output | "Install in one command with `uvx` for Claude Code, Codex, Pi, Cursor, or OpenCode. MIT licensed, built on SubQ Savant 1.4 and Snap 1.3." |

---

## Ready-to-Paste `subq.ai/contextmax` Submission Copy

**Project Name:** ZeroGrep — Persistent 2.5M-Token Repo RAM for Coding Agents

**One-Liner:** Open-source 9-tool MCP server built on SubQ Savant 1.4 + Snap 1.3 that holds an entire repo, its dependencies, and git history in a 99.99%-cached prompt — #1 at code localization on SWE-bench Lite (89.0%), Loc-Bench V1 (93.0% Acc@10), and ContextBench (39.4 Line F1).

**Project Description (mapped to the 4 official judging criteria):**

- **Use of Long Context (Core Architecture):** ZeroGrep turns SubQ Savant 1.4's 4M-token context window into persistent, KV-cache-stable **Repo RAM** (2.5–2.8M tokens, 3.35M cap) containing 5 deterministic tiers: docs/manifests, source, tests, chronological git history, and sibling dependency repos (`fastapi` + `starlette` + `pydantic`). Live working-tree edits append as unified `<delta rev=N>` tails rather than mutating the prefix, maintaining **99.99% prefix-cache hit** across 10 live edits (vs 48.7% naive repack), **5.6× lower cost** ($0.256 vs $1.43), **2.2× faster TTFT**, and **10/10 vs 7/10** strict-graded edit awareness. In a controlled same-model ablation on 20 held-out FastAPI PRs, giving Savant 1.4 the whole 2.5M-token stack beats 64K keyword RAG (**73.9% vs 63.1%** recall; **71.1% vs 53.6%** on zero-keyword files), 64K embedding RAG (39.4%), and 4 search-agent architectures (`rg`, `ast-grep`, LSP, PageRank repo map). On LongBench v2 Code Repository Understanding (up to 3.05M tokens/question), Savant 1.4 alone scores **72.0%** vs 44% for human experts.
- **Technical Execution & Rigorous Verification:** ZeroGrep pairs Savant 1.4 with SubQ Snap 1.3 (`/v1/systemone`) across a 3-gate pipeline: **Gate 0** routes queries in 0.23 s (99.8% single-shot / 100.0% post-fix on 396 held-out queries), **Gate 1** verifies every cited `file:line` and quote verbatim against disk/AST (**0 unverified citations delivered** across all live runs), and **Gate 2** adjudicates relevance, support, and abstention. Evaluated across **8 public benchmarks + 5 custom pillars** (~2,000+ real issues, 179+ offline tests, full raw JSON traces in `results/`): **#1 SWE-bench Lite** (89.0% Acc@1 / 97.5% Acc@5 on 274 func-edits), **#1 Loc-Bench V1** (93.0% Acc@10 / 89.5% Acc@5 on 560 issues), **#1 ContextBench Line F1** (39.4 on the official `EuniAI/ContextBench` evaluator across 500 tasks in 8 languages), **91.0% Acc@1 / 98.0% Acc@5** on SWE-bench Multilingual, and **86.7% Acc@1** on uncontaminated 2024–25 SWE-bench-Live.
- **Practical Usefulness:** Ships as a drop-in, zero-clone `uvx` 9-tool stdio MCP server for **Claude Code, ChatGPT Codex, Pi, Cursor (one-click deep link), and OpenCode** (`surgical_brief`, `blast_radius`, `check_invariants`, `git_archaeology`, `verify_change`, `locate`, `sweep`, `smart_query`, `cache_status`). In a real Claude Code (`Claude Fable 5.2`) audit of all 1,073 functions in `mcp-python-sdk`, one `$0.02` ZeroGrep sweep cut agent tokens by **81%** (2.61M → 499K), total cost by **66%** ($4.99 → $1.72), wall time by **46%**, and tool calls by **74%** (39 → 10). On 10 pytest-verified live FastAPI fixes, ZeroGrep cut read-tool calls by **60.9%** (17.9 → 7.0) with 99.98% warm cache hit.
- **Creativity:** Treats long context not as a bigger RAG window, but as a byte-stable, append-only memory hierarchy (**Repo RAM**) co-designed with a sub-second decision model (Snap 1.3) for exhaustive whole-repo function sweeps (all 1,073 functions in 5.1 s — 63× faster than a 4×-budget search agent) and deterministic disk-grounded verification.

---

## Pre-Submission Checklist

- [ ] Verify `make check` passes (`ruff check` + `pytest -m "not live"` + Astro `web/` typecheck & build).
- [ ] Run `make dashboard` so `README.md`, `docs/PUBLIC_BENCHMARKS.md`, `docs/LAUNCH_POST.md`, and `docs/index.html` are 100% synced with `results/*.json`.
- [ ] Push clean `main` branch to `https://github.com/yigitkucuk/zerogrep` and verify `https://yigitkucuk.com/zerogrep` is live (plus `uvx --from git+https://github.com/yigitkucuk/zerogrep zerogrep doctor --root .`).
- [ ] Upload `video/renders/zerogrep-launch.mp4` with the X post + reply thread (`@subquadratic #BuiltWithSavant #contest`), and submit at `https://subq.ai/contextmax` before **Friday, Dec 18, 2026, 11:59 p.m. PT**.
