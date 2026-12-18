# ZeroGrep Launch & Submission Kit

- **Repository:** `https://github.com/yigitkucuk/zerogrep`
- **Live Launch Site:** `https://yigitkucuk.com/zerogrep` (built from `web/`; `make web-dev` locally)
- **Launch Video (HyperFrames):** `video/` (`video/renders/zerogrep-launch.mp4`)
- **Single-File Offline Dashboard:** `docs/index.html` (clone and open; zero external requests)
- **Competition:** Subquadratic Contextmaxxing Competition (`https://subq.ai/contextmax`) — deadline **Friday, Dec 18, 2026, 11:59 p.m. PT**
- **Judging Criteria:** (1) **Use of long context** *(official tie-breaker)*, (2) Technical execution, (3) Usefulness, (4) Creativity — plus **Most Viral** (clarity of X post & demo, presentation quality, social reach).

> **Use the Recommended Option D section below for launch.** Option A at the bottom is auto-generated from older `results/*.json` pillars by `scripts/render_readme_tables.py` (`make dashboard`) and omits the Dec 17 frontier benchmarks (VulnBench 2.0, CodeReview50, PatchlessBench) — do not hand-edit inside the `ZG:LAUNCH` marker block.

---

## Recommended — Option D: Open-Source Ship (X + 59 s Video Attachment)

Built around our highest-multiple non-funding format (`390×` median reach multiple among the Top 200 AI launches on X), paired with 2026 Phoenix ranking mechanics:
- **Post from your personal founder account** (2× reach under 10K vs. company account).
- **Exactly 1 `@mention`** (`@subquadratic`) — stays below X's Nov 5, 2026 two-mention real-time spam-review trigger.
- **Zero external URLs in the main post** — links go in Reply 1 to protect dwell time.
- **No `1/` or `Thread` marker** on the main post (standalone posts draw `590K / 28.3×` vs. `493K / 21.3×` for posts marked as threads).
- **Attach `video/renders/zerogrep-launch.mp4` (`0:48`, `1920×1080`, `16:9`)** natively to the lead post.
- **Post all caveats immediately in Reply 2** to pre-empt Community Notes.

**Lead Post — no external URL (`278` chars on X · 1 `@mention`, put GitHub link in Reply 1):**
```text
We just open-sourced ZeroGrep: Repo RAM for coding agents.

- #1 VulnBench 2.0 (87.4% F1, 5.2x cheaper)
- #1 ReviewBench H+M precision (97.0%)
- #1 Kodus recall ($0.059/PR, 72x under Astra)
- #1 SWE-bench Lite, Loc-Bench V1, ContextBench

@subquadratic #BuiltWithSavant #contest
```

**Single-Post Variant — with repo link inside (`275` chars on X · satisfies every contest rule in one post):**
```text
Open-sourced ZeroGrep: Repo RAM for coding agents.

- #1 VulnBench 2.0 (87.4% F1, 5.2x cheaper)
- #1 ReviewBench H+M prec (97.0%)
- #1 Kodus recall (72x under Astra)
- #1 SWE-bench Lite, Loc-Bench, ContextBench

https://github.com/yigitkucuk/zerogrep @subquadratic #BuiltWithSavant #contest
```

**Reply Chain (post immediately beneath the lead post — every reply verified `<=275` chars):**

1. **Code, site & install *(`226` chars on X — attach `web/public/assets/og.png`)*:**
```text
Code, raw JSON traces & 1-command install (MIT, 16 MCP tools for Claude Code, Codex, Cursor, OpenCode — zero clone):

GitHub: https://github.com/yigitkucuk/zerogrep
Site: https://yigitkucuk.com/zerogrep

Needs a SubQ API key (Savant 1.4 + Snap 1.3).
```

2. **Fair caveats up front *(`264` chars — pre-empts Community Notes)*:**
```text
Fair caveats up front (full JSON in results/):
- ReviewBench: local claude-opus-5-5 judge (live board uses Sonnet 5 / Opus 5).
- VulnBench 2.0: 3+1 passes (406s/app) vs 1 Opus 5.5 run (42.6s). >=500K is n=3.
- CodeReview50: #1 recall, lower prec (44.5% vs 74-75%).
```

3. **Why 2.5M tokens stay cheap while you edit *(`273` chars — attach Cache Curve)*:**
```text
Why 2.5M tokens/call doesn't nuke your bill:

Repacking after edits busts KV cache (48.7% hit, $1.43 / 10 edits, 7/10 right).

ZeroGrep freezes a byte-stable 5-tier prefix (repo + deps + git) and appends edits as a diff tail: 99.99% hit, $0.256 (5.6x cheaper), 10/10 right.
```

4. **Localization, Multilingual & live Claude Code audit *(`275` chars)*:**
```text
Same stack on code retrieval & audits:
- #1 SWE-bench Lite: 89.1% Acc@1
- #1 Loc-Bench V1: 93.4% ALL@10
- #1 ContextBench: 40.5 Line F1
- Multilingual: 99.7% Acc@10 (Snap ft16)
- Whole-repo audit (1,073 fns): 84.6 vs 53.2 F1

1 live Claude Code audit: -81% tokens, -66% cost.
```

5. **Same-model FastAPI `#16520` proof *(271 chars — attach `6/6` vs `0–3/6` grid)*:**
```text
Same Savant 1.4 model, 20 held-out FastAPI PRs (paths stripped):
2.5M full stack (FastAPI + Starlette + Pydantic) vs 64K RAG: 73.9% vs 63.1% recall (71.1% vs 53.6% on zero-keyword files).

On FastAPI #16520, ZeroGrep found 6/6 files. Every RAG & search agent found 0-3/6.
```

6. **Martian & PatchlessBench *(optional, `275` chars)*:**
```text
On CodeReview50 with the Martian Opus judge: 51.8 All F1 (52.4 Core) vs published refs claude-code (48.7), sourcery (48.3), kodus-v2 (44.8).

On PatchlessBench (40 public episodes, 300s cap, attempt 1): 40/40 completed, 63.2% precision vs GPT-6.2 Astra 57.6% ($0.12/episode).
```

7. **Bonus — 13 paired `Claude Opus 5.5` exhaustive-workflow runs *(optional, `272` chars)*:**
```text
We also ran Claude Opus 5.5 with vs without ZeroGrep MCP (23 paired runs, 6 workflows):
- 13 exhaustive runs (audits, VulnBench >=500K, 319-file PRs): -45.8% tokens, -27.3% cost
- VulnBench: 90.9% -> 97.0% F1 (100% P, 0 FP)
- MCP-SDK audit: -90.4% tokens (base hit turn cap)
```

**T+24h Follow-Up Post *(257 chars — quote-tweet your launch post with the #1 real objection + 1 shipped fix)*:**
```text
24h after open-sourcing ZeroGrep, the #1 objection was latency on VulnBench 2.0 (406s/app vs 42.6s for Opus 5.5).

Here's why: [exact honest answer + Snap-only 13.8s mode vs 3+1 Savant confirm mode]. Also shipped [1 fix from GitHub issues].

Full breakdown:
```

---

## Show HN Kit (Post ~20 min before X — NEVER ask for upvotes anywhere)

- **Title (78 chars, plain, zero adjectives):**
  `Show HN: ZeroGrep – Local MCP server holding a full repo in 2.5M cached tokens`
- **URL:** `https://github.com/yigitkucuk/zerogrep`
- **First comment outline (write in your own plain voice):**
  1. Why append-only diff tails solved KV-cache thrashing (`48.7% → 99.99%`) for multi-million-token repository context on SubQ Savant 1.4.
  2. Verified Dec 17 results and **where it loses** (`406 s` vs. `42.6 s` on VulnBench `3+1` passes, `n=3` on `≥500K`, `44.5%` precision vs. `74–75%` on Kodus CodeReview50, `34.3%` vs. `54.3%` recall on PatchlessBench).
  3. Zero-clone `uvx` install, MIT license, and clear note that it requires `SUBQ_API_KEY`.
  4. Ask readers how they handle whole-repo audits and caching versus iterative `rg` loops.

---

## 59-Second Overview Film (`video/renders/zerogrep-launch.mp4`)

Rendered via HyperFrames (`npx --no-install hyperframes render video`) at **1920×1080, 30 fps, H.264/AAC, 16:9** on warm archival paper (`#f7f6f4`) with animated SVG motion graphics (keyhole vs. Repo RAM, domino cache invalidation vs. locked prefix, live Pareto scatter, expanding call graph, 1,073-function laser sweep, 30-turn swimlane race, and self-drawing diamond mark) plus the 4×4 Bayer cerulean dither field:

| Time | Scene | Visual |
|---|---|---|
| `0:00–0:07` | `01-opening` | Animated 72-tile SVG split: hopping `rg` keyhole (`1 / 72`) vs. illuminated 5-tier Repo RAM (`72 / 72 · 99.99%`) + pulsing `ΔN` tail |
| `0:07–0:16` | `02-cache` | Dual memory strip: domino cache invalidation (`48.7%`, `$1.43`) vs. locked SHA-256 prefix + curved `Δ1..Δ10` arcs (`99.99%`, `$0.256`) + live E1–E10 curve |
| `0:16–0:25` | `03-pareto` | Animated log-scale CodeReview50 Pareto scatter with monochrome vendor logos (`$4.21` Astra → `$0.059` ZeroGrep, `72× less` dimension arrow) |
| `0:25–0:34` | `04-security` | 17-node vulnerability graph expanding `10/17 → 15/17` (`≥500K`, `n=3`) beside rising VulnBench 2.0 column bars (`87.4%` vs `84.6%`, `5.2× less`) |
| `0:34–0:42.5` | `05-sweep` | Laser sweep over 1,073-function matrix (`13.8 s`, `84.6` vs `53.2` F1) above rising localization triptych (`89.1%` / `93.0%` / `40.1`) |
| `0:42.5–0:51` | `06-race` | Synchronized 30-turn FastAPI `#16547` swimlane race (`3` reads `✓ 4,188/4,188` at turn 14 vs `25` reads `×` at turn 30) + Claude Code token-compression bar (`−81%`) |
| `0:51–0:59` | `07-close` | Self-drawing ZeroGrep diamond mark, rising Bayer dither horizon, `zerogrep install --client claude --apply`, client marks, GitHub URL |

---

## Ready-to-Paste `subq.ai/contextmax` Submission Copy

**Project Name:** ZeroGrep — Open-Source Repo RAM for Coding Agents

**Short Description (`<=500` chars, ready to paste into the `subq.ai/contextmax` entry form):**
```text
ZeroGrep is an MIT-licensed 16-tool MCP server and CLI on SubQ Savant 1.4 + Snap 1.3 that packs a repo, deps, and git history into one cached 2.5M-token prefix and appends edits as diff tails (99.99% cache hit, 5.6x cheaper). Results (raw JSON in results/): 79.74 HIGH F1 / 98.4% prec on GitHub ReviewBench (219 PRs, Opus 5.5 local judge, $0.25/PR), 87.4% F1 on Snyk VulnBench 2.0 (5.2x under Opus 5.5), 40.49 Line F1 on ContextBench, 93.4% ALL@10 on Loc-Bench V1, and 99.7% Acc@10 on Multilingual.
```

**Project Description (mapped to the 4 official judging criteria):**

- **Use of Long Context (Official Tie-Breaker):** ZeroGrep turns SubQ Savant 1.4's 4M-token context window into persistent, KV-cache-stable **Repo RAM** (2.5–2.8M tokens, 3.35M cap) containing 5 deterministic tiers: docs/manifests, source, tests, chronological git history, and sibling dependency repos (`fastapi` + `starlette` + `pydantic`). Live working-tree edits append as unified `<delta rev=N>` tails rather than mutating the prefix, maintaining **99.99% prefix-cache hit** across 10 live edits (vs. 48.7% naive repack), **5.6× lower cost** ($0.256 vs. $1.43), **2.2× faster TTFT**, and **10/10 vs. 7/10** strict-graded edit awareness. On Snyk VulnBench 2.0 repositories above 500K tokens (`n=3`, 17 vulns), holding the full codebase turns a narrow edge into a **+29.4 pp recall gap** over clean isolated Claude Opus 5.5 (**15/17** vs. 10/17). In a controlled same-model ablation on 20 held-out FastAPI PRs, 2.5M-token full context beats 64K keyword RAG (**73.9% vs. 63.1%** recall; **71.1% vs. 53.6%** zero-keyword, **58.9%** best competing arm) and 64K embedding RAG (39.4%), catching **6/6** files on PR #16520 vs. **0–3/6** for every baseline.
- **Technical Execution & Rigorous Verification:** Pairs Savant 1.4 with SubQ Snap 1.3 across a 3-gate pipeline: **Gate 0** routes queries in 0.23 s median (395/396 single-shot on held-out queries), **Gate 1** verifies every cited `file:line` and quote verbatim against disk/AST (**0 unverified citations delivered**), and **Gate 2** adjudicates relevance, support, and abstention. Evaluated across **10+ public benchmarks + 5 custom pillars** (raw JSON traces in `results/`):
  - **GitHub ReviewBench** (219/219 PRs, `192` whole-repo RAM, `$55.07` total = **`$0.2515/PR`**, `claude-opus-5-5` local judge): **`79.74` HIGH F1** (`#3` vs. 25 listed entries on `review-bench.ai`), **`98.39%` HIGH grounded precision** (`122/124`, `#2/25` overall / `#1` in top 11 by F1), **`96.99%` HIGH+MED precision** (`#1/25` overall), `63.64` ALL F1 (`23.5` total / `0.82` `high` comments/PR). Full 4-step ablation (`71.87 → 74.12 → 77.96 → 79.74`), including **one-shot Snap 1.3 sibling-bug propagation** (`+3.84` HIGH F1 in `21.7 s` for `$0.16`, `9/9` TP, `0` FP).
  - **Snyk VulnBench 2.0** (20 apps, 108 vulns, unmodified `snyk-labs/snyk-vulnbench` scorer): **87.39% Micro F1** (97/108 recall, 85.09% precision, **$1.11 total**, 3+1 passes, 406.0 s/app) vs. clean isolated **Claude Opus 5.5** **84.55% F1** (93/108, **$5.72 total**, **5.2× more**, 42.6 s/app).
  - **CodeReview50** (50 real PRs, 1,630/1,630 pairs judged, `$2.94` total = **$0.0587/PR**): **#1 Kodus recall 59.56%** (81/136) vs. **GPT-6.3 Astra** 58.8%; **#2 Kodus Micro F2 55.79** vs. Astra 61.3 at `$4.208/PR` (**72× cheaper**, trading precision 44.5% vs. 74.2%); **Martian Opus All F1 51.83** (Core 52.38) vs. refs `claude-code` 48.7, `sourcery` 48.3, `kodus-v2` 44.8.
  - **PatchlessBench 1.0.0** (40 public episodes, 8,000 commits, 300 s cap, attempt 1, `$0.12/ep`): **40/40 completed**, **63.16% precision** (12/19) vs. GPT-6.2 Astra 57.58% (`+5.6 pp`), 34.29% recall vs. 54.29%.
  - **Localization:** **#1 SWE-bench Lite** (89.1% Acc@1 / 97.5% Acc@5, `n=274`), **#1 Loc-Bench V1** (**93.39% ALL@10** / 89.5% Acc@5, `n=560`), **#1 ContextBench Line F1** (**40.49** with pre-registered Snap 1.3 ordinal span skimmer, `n=500`, read Dec 15), **SWE-bench Multilingual** (Snap `ft16` **`87.0%` Acc@1 / `99.3%` Acc@5 / `99.7%` Acc@10**; precise `91.0%` / `98.0%`, 9 langs), **SWE-bench-Live** (`86.7%` Acc@1).
- **Practical Usefulness:** Drop-in, zero-clone `uvx` **16-tool stdio MCP server** + 2 live MCP resources (`zerogrep://status`, `zerogrep://manifest`) with `tree-sitter` multi-language AST support for **Claude Code, Codex, Pi, Cursor, and OpenCode** (covering security audit, PR review, commit triage, bug hunting, blast radius, invariants, git archaeology, surgical briefs, sweeps, and cache management). In a live Claude Code (`Claude Fable 5.2`, `n=1`) audit of all 1,073 functions in `mcp-python-sdk`, one `$0.02` Snap sweep cut agent tokens **81%** (2.61M → 499K), total cost **66%** ($4.99 → $1.72), wall time **46%**, and tool calls **74%** (39 → 10). On 10 pytest-verified live FastAPI fixes, ZeroGrep cut read-tool calls **60.9%** (17.9 → 7.0) with 99.98% warm cache hit.
- **Creativity:** Treats long context as a byte-stable, append-only memory hierarchy (**Repo RAM**) co-designed with Snap 1.3 for exhaustive whole-repo function sweeps (all 1,073 functions in **13.8 s** Snap-only — **23× faster** than a 4×-budget `rg` agent at `324 s`; **84.6 Macro F1** with Savant confirmation vs. `53.2` for `rg` 4×) and deterministic on-disk citation verification.

---

## Pre-Submission Checklist

- [ ] Run `make check` (`ruff check` + `pytest -m "not live"` + Astro `web/` build).
- [ ] Test clean-machine install: `uvx --from git+https://github.com/yigitkucuk/zerogrep zerogrep doctor --root .`
- [ ] Check X account health (`Settings → Under the Hood` JSON if `≥10` posts in past month + `doomers.ai/guides/twitter-shadowban-checker`).
- [ ] Push clean `main` branch and verify `https://yigitkucuk.com/zerogrep` serves the updated site + `og.png`.
- [ ] Post Show HN (organic, no upvote requests) ~20 min before X.
- [ ] Post Option D Lead Post + `video/renders/zerogrep-launch.mp4` (`0:59`, `16:9`) from personal founder account, immediately attach Replies 1–6, and submit at `https://subq.ai/contextmax` before **Friday, Dec 18, 2026, 11:59 p.m. PT**.
- [ ] Submit launch to `https://doomers.ai/submit` (Launch Index) at T+4h.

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
