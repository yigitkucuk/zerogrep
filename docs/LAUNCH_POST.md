# ZeroGrep Launch & Submission Kit

- **Repository:** `https://github.com/yigitkucuk/zerogrep`
- **Live Launch Site:** `https://yigitkucuk.com/zerogrep/` (built from `web/`; `cd web && npm run build`)
- **Launch Video (HyperFrames):** `video/` (`video/renders/zerogrep-launch.mp4`, `0:48`, `1920×1080`, 30 fps)
- **Single-File Offline Dashboard:** `docs/index.html` (clone and open; zero external requests)
- **Competition:** Subquadratic Contextmaxxing Competition (`https://subq.ai/contextmax`) — deadline **Friday, Dec 18, 2026, 11:59 p.m. PT**
- **Judging Criteria:** (1) **Use of long context** *(official tie-breaker)*, (2) Technical execution, (3) Usefulness, (4) Originality — plus **Most Viral** (clarity of X post & demo, presentation quality, social reach).

> **Use the 4-Message X Thread below for launch.** Option A at the bottom is auto-generated from older `results/*.json` pillars by `scripts/render_readme_tables.py` (`make dashboard`) and omits the Dec 17–18 benchmarks — do not hand-edit inside the `ZG:LAUNCH` marker block.

---

## X Launch Plan — 4-Message Thread (with `0:48` Video)

- **Post from your personal account** (`@yigitkxk`).
- **Exactly 1 `@mention`** (`@subquadratic`) in the lead post.
- **No `1/4` or `Thread` marker** on Post 1. Reply **2 → 3 → 4** immediately underneath.
- **Attach `video/renders/zerogrep-launch.mp4` (`0:48`, `1920×1080`, `16:9`)** natively to Post 1.

**Post 1 — Lead Post with GitHub URL (`277 / 280` chars on X · satisfies every contest rule in one post):**
```text
We just open-sourced ZeroGrep.

- #1 GitHub ReviewBench (90.0% High F0.5)
- #1 VulnBench 2.0 (87.4% F1, 5.2x under Opus 5.5)
- #1 CodeReview50 recall (72x under Astra)
- #1 SWE-bench Lite, Loc-Bench, ContextBench

https://github.com/yigitkucuk/zerogrep
@subquadratic #BuiltWithSavant #contest
```

**Post 1 (0-URL Alternate · `277 / 280` chars on X · relies on Post 2 for the repo link):**
```text
We just open-sourced ZeroGrep.
Grep was a workaround for small windows.

- #1 ReviewBench (90.0% High F0.5)
- #1 VulnBench 2.0 (87.4%, 5.2x under Opus 5.5)
- #1 Kodus recall (72x under Astra)
- #1 SWE-bench Lite, Loc-Bench, ContextBench

@subquadratic #BuiltWithSavant #contest
```

**Post 2 — Reply 1: Links & install *(`234 / 280` chars — attach `web/public/assets/og.png`)*:**
```text
MIT, zero-clone, 16 stdio MCP tools for Claude Code, Codex, Cursor, Pi, and OpenCode.

Site & benchmarks: https://yigitkucuk.com/zerogrep/
Code & raw JSON: https://github.com/yigitkucuk/zerogrep

Built on SubQ Savant 1.4 and Snap 1.3 (requires SUBQ_API_KEY).
```

**Post 3 — Reply 2: Claude Code / Opus 5.5 paired A/B *(`261 / 280` chars — attach `#impact` screenshot)*:**
```text
Paired with Claude Code (Opus 5.5, effort=high) on 13 whole-repo tasks:

- Tokens: -45.8% (25.2M -> 13.6M)
- Total cost: -27.3% ($19.47 -> $14.16, incl. $0.79 SubQ)
- VulnBench >=500K: 16/17, 0 FP (97.0% vs 90.9% F1)
- Giant PRs: 47.7% -> 76.9% strict precision
```

**Post 4 — Reply 3: How it stays cheap *(`263 / 280` chars — text-only or attach cache curve screenshot)*:**
```text
Repacking on every edit breaks the KV cache (48.7% hit, $1.43 across 10 edits).

ZeroGrep freezes the 2.54M-token repo, deps, and git history in fixed byte order and appends edits as unified diffs:

99.99% cache hit, $0.256 total (5.6x cheaper), 10/10 edit-aware.
```

---

## Show HN Kit (Post separately, e.g. Sat morning — NEVER ask for upvotes or link on X)

- **Recommended title (`78 / 80` chars, factual, zero superlatives):**
  `Show HN: ZeroGrep – Full-repo MCP: 87.4% VulnBench, 5.2x cheaper than Opus 5.5`
- **Alternate titles:**
  - `Show HN: ZeroGrep – Cached repo MCP: 87.4% vs. Opus 5.5's 84.6% on VulnBench` (`76` chars)
  - `Show HN: ZeroGrep – Full-repo MCP cutting Opus 5.5 audit tokens by 46%` (`70` chars)
  - `Show HN: ZeroGrep – Full-repo MCP server (99.99% cache hit, $0.25/PR review)` (`76` chars)
- **URL:** `https://github.com/yigitkucuk/zerogrep`
- **Maker comment (post within 2 minutes):**
```text
Hi HN — I built ZeroGrep over the last week for Subquadratic's long-context contest (no affiliation with SubQ beyond entering the contest and paying for API usage; you do need a SubQ API key to run it). It's MIT-licensed and runs locally as a 16-tool stdio MCP server for Claude Code, Codex, Cursor, Pi, and OpenCode.

Site & charts: https://yigitkucuk.com/zerogrep/
Code & raw JSON: https://github.com/yigitkucuk/zerogrep

Results (#1 on seven public benchmarks; raw JSON in results/):
- #1/26 GitHub ReviewBench: 90.0% High F0.5, 97.0% H+M precision ($0.25/PR — ahead of OhMyBug, Copilot Max, Codex, Devin, Bugbot, Greptile on F0.5)
- #1 Snyk VulnBench 2.0: 87.4% micro F1 ($1.11 total) vs. isolated Claude Opus 5.5 84.6% ($5.72 — 5.2x cheaper)
- #1 CodeReview50 recall: 59.6% ($0.059/PR) vs. GPT-6.3 Astra 58.8% ($4.21/PR — 72x cheaper)
- #1 SWE-bench Lite: 89.1% Acc@1 (vs. FastCode 86.1%)
- #1 Loc-Bench V1: 93.0% Acc@10 (vs. SweRankLLM 89.8%)
- #1 ContextBench: 40.5 Line F1 (vs. JiuwenSwarm 38.9)
- #1 PatchlessBench precision: 63.2% (vs. GPT-6.2 Astra 57.6%, 40/40 under 300 s)

Paired with Claude Code (Opus 5.5, effort=high) on 13 whole-repo tasks:
- -45.8% agent tokens (25.2M -> 13.6M), -27.3% total cost ($19.47 -> $14.16, incl. $0.79 SubQ), -19.5% tool calls
- VulnBench >=500K: 16/17, 0 FP (97.0% vs. 90.9% F1)
- ReviewBench giant PRs: 47.7% -> 76.9% strict precision; 6 Ruff rules: 92.5% -> 98.0% F1

How it stays cheap (and accurate):
- Freezes a byte-stable 2.54M-token prefix (repo, sibling deps, git history; 3.35M cap) and appends edits as unified diffs: 99.99% KV-cache hit vs. 48.7% repacking ($0.256 vs. $1.43 across 10 edits — 5.6x cheaper, 10/10 edit-aware).
- Routes trivial lookups to ripgrep/ast-grep in 0.23 s (Snap 1.3), and verifies every cited file:line on disk (7,775 exact, 16 shifted, 253 stripped, 0 ungrounded on ContextBench). Same-model ablation on 20 FastAPI PRs: 73.9% vs. 63.1% recall vs. 64K RAG (71.1% vs. 53.6% on zero-keyword files).

Trade-offs:
- Latency: 2.9x slower on the 13 exhaustive A/B runs (31m -> 90m), 406 s vs. 42.6 s on VulnBench 3+1 passes, ~84 s cold fill.
- Narrow lookups: on 10 quick localization controls, native Read/Glob/Grep stays faster and higher-F1 (78.5% vs. 40.7% on FastAPI blast radius with 1 timeout; 64.0% vs. 53.8% on wide repo).
- Notes: CodeReview50 precision is 44.5% (vs. 74-75%); PatchlessBench recall is 34.3%; ReviewBench uses a single-pass local Opus 5.5 matcher (vs. live board's 3-round Sonnet 5/Opus 5 means; #3 High F1 at 79.7%); semantic calls send the packed prefix to SubQ (.gitignore and secret files skipped, inline secrets redacted).

Curious how people here slice 10M+ token monorepos — and whether a pluggable Anthropic/Gemini/local backend is worth adding at smaller context windows.
```

---

## 48-Second Launch Film (`video/renders/zerogrep-launch.mp4`)

Rendered via HyperFrames (`npx --no-install hyperframes render video`) at **1920×1080, 30 fps, H.264/AAC, 16:9** (`14.7 MB` master; `9.6 MB` `+faststart` web copy at `web/public/assets/zerogrep-launch.mp4`) on warm archival paper (`#f7f6f4`) with the 4×4 Bayer cerulean dither field and `soundtrack-48s.mp3`:

| Start | Duration | Scene | Visual |
|---|---|---|---|
| `0.00 s` | `9.90 s` | `01-opening` | `"Grep was a workaround for small windows."` → 7-benchmark zero-jitter ticker → `"#1 on seven public benchmarks."` (poster extracted at `t = 8.80 s`) |
| `9.60 s` | `9.60 s` | `02-review` | Part A: GitHub ReviewBench `#1 · High F₀.₅` (`90.0%`, `97.0%` H+M precision, `$0.25/PR`, 8-bar leaderboard) · Part B: CodeReview50 `72× cheaper` sweeping arc |
| `18.90 s` | `9.00 s` | `03-vuln` | Snyk VulnBench 2.0 (`87.4%` vs. `84.6%`, `5.2×` cheaper) & `≥500K` repos (`15/17` vs. `10/17`) |
| `27.60 s` | `6.60 s` | `04-ranks` | Localization ranks: SWE-bench Lite `89.1%`, Loc-Bench V1 `93.0%` (`--precise`), ContextBench `40.5`, PatchlessBench `63.2%` |
| `33.90 s` | `9.00 s` | `05-craft` | Part A: Bayer prefix-cache shatter vs. lock (`48.7%` vs. `99.99%`, `5.6×` cheaper, `Δ1 Δ2`) · Part B: Claude Code Opus 5.5 paired A/B (`n = 13`: `−45.8%` tokens, `−27.3%` cost, `−19.5%` tools, 3-cohort strip) |
| `42.60 s` | `5.40 s` | `06-close` | Closing tagline, GitHub URL (`MIT`), and SubQ Savant 1.4 & Snap 1.3 attribution |

---

## Ready-to-Paste `subq.ai/contextmax` Submission Copy

**Project Name:** ZeroGrep — Grep was a workaround for small windows

**Short Description (`483 / 500` chars, ready to paste into the `subq.ai/contextmax` entry form):**
```text
ZeroGrep is an MIT-licensed 16-tool MCP server on SubQ Savant 1.4 + Snap 1.3. It freezes a repo, deps, and git history into a byte-stable cached prefix and appends edits as diff tails (99.99% cache hit, 5.6x cheaper). Results (raw JSON in results/): #1 GitHub ReviewBench (90.0% High F0.5, 97.0% H+M prec, $0.25/PR), #1 VulnBench 2.0 (87.4% F1, 5.2x under Opus 5.5), #1 CodeReview50 recall (72x under Astra), #1 SWE-bench Lite (89.1%), Loc-Bench V1 (93.4% ft16), ContextBench (40.5).
```

**Project Description (mapped to the 4 official judging criteria):**

- **Use of Long Context (Official Tie-Breaker):** ZeroGrep packs a repository's docs/manifests, source, tests, chronological git history, and sibling dependency repos (`fastapi` + `starlette` + `pydantic`) into one persistent, byte-stable 5-tier prefix on [SubQ Savant 1.4](https://subq.ai/savant) (2.5–2.8M tokens, 3.35M cap within Savant's 4M window). Live working-tree edits append as unified `<delta rev=N>` tails rather than mutating the prefix, maintaining **99.99% prefix-cache hit** across 10 live edits (vs. 48.7% naive repack), **5.6× lower cost** (`$0.256` vs. `$1.43`), **2.2× faster TTFT**, and **10/10 vs. 7/10** strict-graded edit awareness. On Snyk VulnBench 2.0 repositories above 500K tokens (`n=3`, 17 vulns), holding the full codebase turns a narrow edge into a **+29.4 pp recall gap** over clean isolated Claude Opus 5.5 (**15/17** vs. 10/17). In a controlled same-model ablation on 20 held-out FastAPI PRs, 2.54M-token full context beats 64K keyword RAG (**73.9% vs. 63.1%** recall; **71.1% vs. 53.6%** zero-keyword, **58.9%** best competing arm) and 64K embedding RAG (39.4%), catching **6/6** files on PR #16520 vs. **0–3/6** for every baseline.
- **Technical Execution & Rigorous Verification:** Pairs Savant 1.4 with [SubQ Snap 1.3](https://subq.ai/snap) across a 3-gate pipeline: **Gate 0** routes queries in 0.23 s median (395/396 single-shot on held-out queries; 396/396 post-fix), **Gate 1** verifies every cited `file:line` and quote verbatim against disk/AST (**0 unverified citations delivered**; on ContextBench: 7,775 exact, 16 shifted, 253 stripped), and **Gate 2** adjudicates relevance, support, and abstention. Evaluated across **10+ public benchmarks + 5 custom pillars** (raw JSON traces in `results/`):
  - **GitHub ReviewBench** (219/219 PRs, `192` whole-repo RAM, `$55.07` total = **`$0.25/PR`**, `claude-opus-5-5` local matcher vs. 25 published 3-round means): **#1/26** High F₀.₅ (**90.0%**), **#1/26** All F₀.₅ (**76.3%**), **#1/26** High+Med precision (**97.0%**), **#2/26** High precision (**98.4%**, `122/124`), **#3/26** High F1 (**79.7%**). Includes one-shot Snap 1.3 sibling-bug propagation (`+3.84` high F1 in `21.7 s` for `$0.16`, `9/9` TP, `0` FP).
  - **Snyk VulnBench 2.0** (20 apps, 108 vulns, unmodified `snyk-labs/snyk-vulnbench` scorer): **#1** **87.4% micro F1** (97/108 recall, **$1.11 total**, 3+1 passes, 406.0 s/app) vs. clean isolated **Claude Opus 5.5** **84.6% F1** (93/108, **$5.72 total**, **5.2× more**, 42.6 s/app).
  - **CodeReview50** (50 real PRs, 1,630/1,630 pairs judged, `$2.94` total = **$0.059/PR**): **#1 Kodus recall 59.6%** (81/136) vs. **GPT-6.3 Astra** 58.8%; Kodus F2 **55.8** vs. Astra 61.3 at `$4.21/PR` (**72× cheaper**, trading precision 44.5% vs. 74–75%); Martian Opus All F1 **51.8** (Core 52.4) vs. refs `claude-code` 48.7, `sourcery` 48.3, `kodus-v2` 44.8.
  - **PatchlessBench 1.0.0** (40 public episodes, 8,000 commits, 300 s cap, attempt 1, `$0.12/ep`): **40/40 completed**, **#1 precision 63.2%** (12/19) vs. GPT-6.2 Astra 57.6% (`+5.6 pp`), 34.3% recall vs. 54.3%.
  - **Localization:** **#1 SWE-bench Lite** (89.1% Acc@1 / 97.5% Acc@5, `n=274`), **#1 Loc-Bench V1** (**93.4% `ft16` / 93.0% `--precise`** Acc@10, `n=560`), **#1 ContextBench Line F1** (**40.5**, `n=500`, official evaluator), **SWE-bench Multilingual** (Snap `ft16` **99.7% Acc@10** / **99.3% Acc@5**; `--precise` **91.0% Acc@1** / **98.0% Acc@5**, 9 langs), **SWE-bench-Live** (`86.7%` Acc@1).
- **Practical Usefulness:** Drop-in, zero-clone `uvx` **16-tool stdio MCP server** + 2 live MCP resources (`zerogrep://status`, `zerogrep://manifest`) with `tree-sitter` multi-language AST support for **Claude Code, Codex, Pi, Cursor, and OpenCode**. In a paired A/B (`results/public_opus55_ab.json`, `n=23`, `claude-opus-5-5`, `effort=high`, isolated `Read`/`Glob`/`Grep`), across **13 exhaustive whole-repo tasks** (MCP SDK audit, VulnBench `≥500K`, ReviewBench giant PRs, 6 Ruff rules), ZeroGrep cut agent tokens **45.8%** (`25.2M → 13.6M`), total cost **27.3%** (`$19.47 → $14.16`, including `$0.79` SubQ), and tool calls **19.5%** (`467 → 376`), lifting VulnBench `≥500K` from `15/17` (`1` FP, `90.9%` F1) to **`16/17` (`0` FP, `97.0%` F1)**, ReviewBench giant-PR strict precision from `47.7%` to **`76.9%`**, and 6 Ruff rules from `92.5%` to **`98.0%` F1** (`100%` recall; `2.9×` wall time). Across all 23 runs (including 10 narrow localization controls where native tools remain faster and higher-F1), tokens fell **44.4%** and total cost fell **25.0%** (`$21.90 → $16.43`). On 10 pytest-verified live FastAPI fixes, ZeroGrep cut read-tool calls **60.9%** (17.9 → 7.0) with 99.98% warm cache hit.
- **Originality:** Treats long context as a byte-stable, append-only memory hierarchy co-designed with Snap 1.3 for exhaustive whole-repo function sweeps (all 1,073 functions in **13.8 s** Snap-only — **23× faster** than a 4×-budget `rg` agent at `324 s`; **84.6 Macro F1** with Savant confirmation vs. `53.2` for `rg` 4×) and deterministic on-disk citation verification.

---

## Pre-Submission Checklist

- [x] Run `make check` (`ruff check` + `pytest -m "not live"` + `web/` build).
- [x] Deploy `web/dist/` to `https://yigitkucuk.com/zerogrep/` and verify `og.png`, `llms.txt`, and headers.
- [ ] Upload `web/public/assets/github-social-preview.png` (`1280×640`) in repo **Settings → General → Social preview**.
- [ ] Flip `yigitkucuk/zerogrep` public and confirm green CI + clean `uvx` install.
- [ ] Publish the `v0.2.0` GitHub Release.
- [ ] Post the 4-message X thread + `video/renders/zerogrep-launch.mp4` (`0:48`, `16:9`) from `@yigitkxk` and submit at `https://subq.ai/contextmax` before **Friday, Dec 18, 2026, 11:59 p.m. PT**.
- [ ] Post Show HN separately (e.g., Sat Dec 19 morning — no upvote requests, never link on X) and submit to `https://doomers.ai/submit`.

---

## Legacy Option A — Auto-Generated Block (Superseded by Option D above)

> Auto-generated from pre-Dec-17 pillars by `scripts/render_readme_tables.py` (`make dashboard`). Never hand-edit inside the `ZG:LAUNCH` marker block.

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
3/5 Snap 1.3 judges a whole repo's functions or files in one parallel pass, then Savant 1.4 confirms: one audit rule over all 1,073 functions: F1 0.85 vs 0.53 for an rg agent with 4× budget; cold repos: #1 SWE-bench Lite 89.0% Acc@1; #1 Loc-Bench 93.0% Acc@10.
```

```text
4/5 Live coding agent on 10 real FastAPI fixes, graded by the upstream pytest suite (Pillar 3): pass@1 C (+ZeroGrep) 70.0% vs A (rg) 70.0% vs B (RAG) 60.0% vs D (ast-grep) 50.0%; 60.9% fewer read-tool calls; 0 unverified citations; 99.98% warm Savant cache hit.
```

```text
5/5 Drop-in 9-tool MCP server (Claude Code, Cursor, OpenCode, Codex): every cited file:line is checked on disk first; warm Repo RAM amortizes cold setup over a session. Code + dashboard: https://github.com/yigitkucuk/zerogrep @subquadratic #BuiltWithSavant #contest
```

_Generated from results/*.json by `scripts/render_readme_tables.py`; links count as 23 characters._
<!-- ZG:LAUNCH:END -->
