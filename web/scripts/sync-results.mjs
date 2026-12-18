#!/usr/bin/env node
// Reads ../results/*.json (read-only) and writes a compact src/data/benchmarks.json + src/data/traces.json.
// Runs before `npm run dev` and `npm run build`. If ../results is missing (e.g. a Vercel CLI upload of web/
// alone), the previously synced files are kept so the build still succeeds.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const WEB = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const RESULTS = path.resolve(WEB, '../results');
const TRACES = path.join(RESULTS, 'traces');
const OUT_DIR = path.join(WEB, 'src/data');
const OUT = path.join(OUT_DIR, 'benchmarks.json');
const OUT_TRACES = path.join(OUT_DIR, 'traces.json');
const PUBLISHED = JSON.parse(fs.readFileSync(path.join(WEB, 'data/published-references.json'), 'utf8'));

const log = (...a) => console.log('[sync-results]', ...a);

if (!fs.existsSync(RESULTS)) {
  if (fs.existsSync(OUT) && fs.existsSync(OUT_TRACES)) {
    log(`no ${RESULTS}; keeping the previously synced data`);
    process.exit(0);
  }
  console.error(`[sync-results] ${RESULTS} not found and no synced data to fall back on`);
  process.exit(1);
}

const sources = [];
function load(file, { requireMeasured = true } = {}) {
  const p = path.join(RESULTS, file);
  if (!fs.existsSync(p)) return null;
  let j;
  try {
    j = JSON.parse(fs.readFileSync(p, 'utf8'));
  } catch (e) {
    log(`skip ${file}: ${e.message}`);
    return null;
  }
  const ok = !requireMeasured || j.status === 'measured';
  sources.push({ file, status: j.status ?? null, mode: j.mode ?? null, generatedAt: j.generated_at ?? null, used: ok });
  return ok ? j : null;
}

const r4 = (x) => (typeof x === 'number' && Number.isFinite(x) ? Math.round(x * 1e4) / 1e4 : x ?? null);
const ci = (o) => (o && Array.isArray(o.ci95) ? o.ci95.map(r4) : null);
const mean = (o) => (o && typeof o === 'object' ? r4(o.mean) : r4(o));

// ---------- Pillar 1 · diff tail ----------
function pillar1() {
  const j = load('pillar1_diff_tail.json');
  if (!j) return null;
  const pick = (t) => ({
    cache: r4(t.cache_hit_pct),
    ttft: r4(t.ttft_s),
    cost: r4(t.cost_usd),
    correct: !!t.correct,
    prompt: t.prompt_tokens,
    cached: t.cached_tokens,
    sha: String(t.prefix_sha256 ?? '').slice(0, 12),
  });
  const ks = j.config.edit_ks;
  const by = (m, k) => j.turns.find((t) => t.method === m && t.k === k);
  return {
    generatedAt: j.generated_at,
    model: j.config.model,
    repos: j.corpus.repos.map((r) => ({ name: r.name, ref: r.ref })),
    baseTokens: j.corpus.base_tokens_est,
    baseSha: String(j.corpus.base_sha256).slice(0, 12),
    tiers: Object.entries(j.corpus.tiers).map(([k, v]) => ({ key: k, units: v.units, tokens: v.est_tokens })),
    edits: j.edits.map((e) => ({ k: e.k, repo: e.repo, files: e.files, description: e.description })),
    turns: ks.map((k) => ({ k, naive: pick(by('naive_repack', k)), tail: pick(by('diff_tail', k)) })),
    summary: {
      naive: {
        cache: r4(j.summary.naive_repack.mean_cache_hit_pct),
        ttft: r4(j.summary.naive_repack.mean_ttft_s),
        total: r4(j.summary.naive_repack.mean_total_s),
        cost: r4(j.summary.naive_repack.total_cost_usd),
        correct: j.summary.naive_repack.correct,
        n: j.summary.naive_repack.n,
      },
      tail: {
        cache: r4(j.summary.diff_tail.mean_cache_hit_pct),
        ttft: r4(j.summary.diff_tail.mean_ttft_s),
        total: r4(j.summary.diff_tail.mean_total_s),
        cost: r4(j.summary.diff_tail.total_cost_usd),
        correct: j.summary.diff_tail.correct,
        n: j.summary.diff_tail.n,
      },
      costX: j.summary.cost_reduction_x,
      prefixStable: !!j.summary.prefix_sha_identical_all_turns,
    },
  };
}

// ---------- Pillar 2 · cross-repo PR localization ----------
const P2_LABELS = {
  zerogrep: 'ZeroGrep',
  repomap_agent: 'rg + ranked repo map agent',
  rag_64k: '64K keyword RAG',
  rg_agent: 'rg agent',
  structural_agent: 'rg + ast-grep agent',
  embed_rag: '64K embedding RAG',
  lsp_agent: 'rg + LSP agent',
};
function pillar2() {
  const j = load('pillar2_pr_localization.json');
  if (!j) return null;
  const arms = Object.entries(j.summary)
    .filter(([, v]) => v && v.file_recall)
    .map(([k, v]) => ({
      id: k,
      label: P2_LABELS[k] ?? k,
      recall: mean(v.file_recall),
      recallCi: ci(v.file_recall),
      fullSet: mean(v.full_set_recall),
      zeroKw: mean(v.zero_keyword_file_recall),
      zeroKwCi: ci(v.zero_keyword_file_recall),
      zeroKwN: v.zero_keyword_file_recall?.n ?? null,
      citation: mean(v.citation_precision),
      citationCi: ci(v.citation_precision),
      cached: r4(v.mean_cached_pct),
      latency: r4(v.mean_latency_s),
      cost: r4(v.mean_cost_usd),
      unverified: v.unverified_citations_delivered ?? null,
      n: v.n_pr,
      controls: v.n_control,
    }));
  return {
    generatedAt: j.generated_at,
    model: j.config.model,
    repos: j.corpus.repos.map((r) => ({ name: r.name, ref: r.ref })),
    arms,
    example: p2Example(j, 'pr03'),
  };
}

// One held-out change: the files it touched and which of them each arm returned.
// zero_keyword_files compares the request with a file's path and changed symbol names, not its contents.
function p2Example(j, id) {
  const item = j.items.find((x) => x.id === id);
  if (!item) return null;
  const runs = j.results.filter((r) => r.item_id === id);
  return {
    id,
    pr: Number(item.subject.match(/#(\d+)/)?.[1]) || null,
    request: item.prompt,
    files: item.gt_files.map((file) => ({ file, nameHint: !item.zero_keyword_files.includes(file) })),
    runs: runs.map((r) => ({ arm: r.arm, found: item.gt_files.filter((f) => r.predicted_files.includes(f)), promptTokens: r.prompt_tokens })),
  };
}

// ---------- Pillar 3 · live agent ----------
const P3_LABELS = {
  A: 'Standard tools',
  B: '+ 64K RAG',
  C: '+ ZeroGrep',
  D: '+ ast-grep + symbol map',
  E: '+ ZeroGrep v0.2 locate (Snap only)',
};
function pillar3() {
  const j = load('pillar3_live_agent.json');
  if (!j) return null;
  const arms = ['A', 'B', 'C', 'D', 'E']
    .filter((a) => j.summary[a])
    .map((a) => {
      const s = j.summary[a];
      return {
        id: a,
        label: P3_LABELS[a],
        n: s.n,
        pass: r4(s.pass_at_1),
        passCi: s.pass_at_1_ci95?.map(r4) ?? null,
        passed: s.passed,
        reads: r4(s.mean_read_tool_calls),
        readsCi: s.mean_read_tool_calls_ci95?.map(r4) ?? null,
        bookkeeping: r4(s.bookkeeping_step_pct),
        turns: r4(s.mean_total_turns),
        wall: r4(s.mean_wall_clock_s),
        setup: r4(s.mean_setup_s),
        cached: r4(s.savant_cached_pct),
        warmCost: r4(s.steady_state_warm_cost_usd),
        coldCost: r4(s.total_cost_incl_cold_setup_usd),
        sonnet: r4(s.modeled_sonnet_total_usd),
        sonnetCold: r4(s.modeled_sonnet_total_incl_cold_setup_usd),
        unverified: s.unverified_citations_delivered ?? null,
      };
    });
  const reduction = {};
  for (const a of ['B', 'C', 'D', 'E']) {
    const v = j.summary[`read_call_reduction_pct_${a}_vs_A`];
    if (typeof v === 'number') reduction[a] = r4(v);
  }
  const runs = Object.fromEntries(j.runs.map((r) => [`${r.task_id}__${r.arm}`, r]));
  const tasks = j.tasks.map((t) => {
    const pickRun = (arm) => {
      const r = runs[`${t.id}__${arm}`];
      if (!r) return null;
      return {
        passed: !!r.passed,
        reads: r.bookkeeping_calls,
        tools: r.tool_calls,
        turns: r.turns,
        bookkeeping: r4(r.bookkeeping_pct),
        wall: r4(r.wall_clock_s),
        setup: r4(r.setup_s),
        cached: r4(r.savant_cached_pct),
      };
    };
    return { id: t.id, kind: t.kind, title: t.title, A: pickRun('A'), C: pickRun('C') };
  });
  return {
    generatedAt: j.generated_at,
    executor: `${j.executor?.provider ?? 'subq'} / ${j.executor?.model ?? ''}`.trim(),
    arms,
    reduction,
    tasks,
  };
}

function traces(p3) {
  if (!p3 || !fs.existsSync(TRACES)) return {};
  const out = {};
  for (const t of p3.tasks) {
    for (const arm of ['A', 'C']) {
      const p = path.join(TRACES, `${t.id}__${arm}.json`);
      if (!fs.existsSync(p)) continue;
      const tr = JSON.parse(fs.readFileSync(p, 'utf8'));
      const events = [];
      for (let i = 0; i < tr.events.length; i++) {
        const e = tr.events[i];
        if (e.type === 'tool_call') {
          const res = tr.events.slice(i + 1).find((x) => x.type === 'tool_result' && x.tool === e.tool);
          const summary = String(e.summary ?? '').replace(/\s+/g, ' ');
          events.push({
            turn: e.turn,
            t: r4(e.t),
            tool: e.tool,
            cat: e.category,
            call: summary.length > 110 ? `${summary.slice(0, 109)}…` : summary,
            ...(res && typeof res.cache_hit_pct === 'number' ? { cache: res.cache_hit_pct, tDone: r4(res.t) } : {}),
          });
        }
      }
      const pytest = tr.events.find((e) => e.type === 'pytest');
      const last = tr.events.at(-1);
      out[`${t.id}__${arm}`] = {
        events,
        maxTurn: Math.max(...tr.events.map((e) => e.turn ?? 0)),
        final: {
          passed: !!tr.final?.passed,
          f2p: tr.final?.f2p_pass ?? null,
          p2p: tr.final?.p2p_pass ?? null,
          wall: r4(tr.final?.wall_clock_s ?? last?.t),
          pytest: pytest?.summary ?? null,
        },
      };
    }
  }
  return out;
}

// ---------- Pillar 4 · never-seen repo ----------
const P4_LABELS = {
  zerogrep_v2: 'ZeroGrep v0.2',
  zerogrep_v2_fast: 'ZeroGrep v0.2 fast (Snap only)',
  zerogrep: 'ZeroGrep v0.1 (whole-repo Savant)',
  repomap_agent: 'rg + ranked repo map agent',
  lsp_agent: 'rg + LSP agent',
  structural_agent: 'rg + ast-grep agent',
  rg_agent: 'rg agent',
  embed_rag: '64K embedding RAG',
  rag_64k: '64K keyword RAG',
};
function pillar4() {
  const j = load('pillar4_fresh_repo.json');
  if (!j) return null;
  const arms = Object.entries(j.summary)
    .filter(([, v]) => v && v.file_recall)
    .map(([k, v]) => ({
      id: k,
      label: P4_LABELS[k] ?? k,
      recall: mean(v.file_recall),
      recallCi: ci(v.file_recall),
      f1: mean(v.f1),
      f1Ci: ci(v.f1),
      precision: mean(v.precision),
      allFound: mean(v.all_found_rate),
      latency: r4(v.median_latency_s),
      cost: r4(v.mean_cost_usd),
      n: v.n,
    }));
  return { generatedAt: j.generated_at, repos: j.corpus.repos.map((r) => ({ name: r.name, ref: r.ref })), arms };
}

// ---------- Pillar 5 · sweep ----------
const P5_LABELS = {
  zerogrep_sweep_confirm: 'ZeroGrep sweep + Savant confirm',
  zerogrep_sweep: 'ZeroGrep sweep (Snap only)',
  zerogrep: 'ZeroGrep v0.1 (one whole-repo call)',
  rg_agent_long: 'rg agent, 4× budget',
  structural_agent: 'rg + ast-grep agent',
  repomap_agent: 'rg + ranked repo map agent',
  rg_agent: 'rg agent',
  lsp_agent: 'rg + LSP agent',
  rag_64k: '64K keyword RAG',
  embed_rag: '64K embedding RAG',
};
function pillar5() {
  const j = load('pillar5_sweep.json');
  if (!j) return null;
  const arms = Object.entries(j.summary)
    .filter(([, v]) => v && v.f1)
    .map(([k, v]) => ({
      id: k,
      label: P5_LABELS[k] ?? k,
      f1: mean(v.f1),
      f1Ci: ci(v.f1),
      pooledF1: r4(v.micro?.f1),
      precision: mean(v.precision),
      recall: mean(v.recall),
      rules90: mean(v.rules_recall_90),
      latency: r4(v.median_latency_s),
      cost: r4(v.mean_cost_usd),
      toolCalls: r4(v.mean_tool_calls),
      judged: v.mean_functions_judged ?? null,
      n: v.n,
    }));
  return {
    generatedAt: j.generated_at,
    repo: j.corpus.repos[0] ? { name: j.corpus.repos[0].name, ref: j.corpus.repos[0].ref } : null,
    files: j.corpus.files,
    functions: j.corpus.functions,
    ruff: j.corpus.ruff,
    arms,
  };
}

// ---------- Public · SWE-bench Lite + precise ----------
const pickAcc = (s) =>
  s && {
    n: s.n,
    acc1: r4(s['acc@1']),
    acc3: r4(s['acc@3']),
    acc5: r4(s['acc@5']),
    acc10: r4(s['acc@10']),
    mrr: r4(s['mrr@10']),
    latency: r4(s.median_latency_s),
    cost: r4(s.mean_cost_usd),
  };
function swebenchLite() {
  const lite = load('public_swebench_lite.json');
  const precise = load('public_swebench_precise.json');
  if (!lite && !precise) return null;
  const arm = (j, key) => {
    const s = j?.summary?.[key];
    if (!s) return null;
    return { all: pickAcc(s), funcEdit: { ...pickAcc(s.patch_edits_existing_function), latency: r4(s.patch_edits_existing_function?.median_latency_s ?? s.median_latency_s), cost: r4(s.patch_edits_existing_function?.mean_cost_usd ?? s.mean_cost_usd) } };
  };
  return {
    generatedAt: precise?.generated_at ?? lite?.generated_at,
    repos: (lite ?? precise).corpus.repos.length,
    bm25: arm(lite, 'bm25'),
    locate: arm(lite, 'zerogrep_locate'),
    routed: arm(lite, 'zerogrep_routed'),
    routedToLocate: r4(lite?.summary?.zerogrep_routed?.routed_to_locate),
    precise: arm(precise, 'zerogrep_precise'),
    preciseFellBack: precise?.summary?.zerogrep_precise?.fell_back ?? null,
    published: PUBLISHED.swebench_lite_274,
  };
}

function swebenchLive() {
  const j = load('public_swebench_live.json');
  if (!j) return null;
  const pick = (s) =>
    s && {
      n: s.n,
      acc1: r4(s['acc@1']),
      acc5: r4(s['acc@5']),
      mrr: r4(s['mrr@10']),
      recall: r4(s.recall),
      precision: r4(s.precision),
      f1: r4(s.f1),
      latency: r4(s.median_latency_s),
      cost: r4(s.mean_cost_usd),
    };
  return {
    generatedAt: j.generated_at,
    instances: j.config.instances,
    repos: j.config.distinct_repos,
    from: String(j.config.created_at_min).slice(0, 10),
    to: String(j.config.created_at_max).slice(0, 10),
    single: j.config.single_file_issues,
    multi: j.config.multi_file_issues,
    bm25: pick(j.summary.bm25),
    locate: pick(j.summary.zerogrep_locate),
    precise: pick(j.summary.zerogrep_precise),
  };
}

// ---------- Public · ContextBench ----------
function contextbench() {
  const base = load('public_contextbench.json');
  const precise = load('public_contextbench_precise.json');
  const official = load('public_contextbench_official.json');
  const spans = load('public_contextbench_spans.json')?.summary; // the three-stage run that the official line score comes from
  if (!base && !precise && !official) return null;
  const pick = (s) =>
    s && {
      n: s.n,
      recall: r4(s.recall),
      precision: r4(s.precision),
      f1: r4(s.f1),
      hit1: r4(s['hit@1']),
      files: r4(s.mean_returned_files),
      latency: r4(s.median_latency_s),
      cost: r4(s.mean_cost_usd),
    };
  const gran = (g) =>
    g && {
      f1: r4(g.macro_f1),
      f1Ci: g.macro_f1_ci95?.map(r4) ?? null,
      coverage: r4(g.macro_coverage),
      precision: r4(g.macro_precision),
      microF1: r4(g.micro_f1),
    };
  const os = official?.summary;
  const LANG_ORDER = ['python', 'go', 'rust', 'typescript', 'c', 'cpp', 'javascript', 'java'];
  const byLanguage = os?.by_language
    ? Object.entries(os.by_language)
        .map(([lang, v]) => ({ lang, n: v.n, f1: r4(v.file?.macro_f1), f1Ci: v.file?.macro_f1_ci95?.map(r4) ?? null }))
        .sort((a, b) => (LANG_ORDER.indexOf(a.lang) + 99) % 99 - (LANG_ORDER.indexOf(b.lang) + 99) % 99)
    : [];
  return {
    generatedAt: official?.generated_at ?? precise?.generated_at ?? base?.generated_at,
    tasks: os?.n ?? base?.summary?.zerogrep_locate?.n ?? null,
    bm25: pick(base?.summary?.bm25),
    locate: pick(base?.summary?.zerogrep_locate),
    precise: pick(precise?.summary?.zerogrep_precise),
    official: os
      ? {
          evaluator: official.config.evaluator,
          cost: r4(spans?.mean_pipeline_cost_usd),
          latency: r4(spans?.median_pipeline_latency_s),
          file: gran(os.file),
          symbol: gran(os.symbol),
          span: gran(os.span),
          line: gran(os.line),
          valid: os.num_valid,
          total: os.num_total,
        }
      : null,
    grounding: official?.span_extraction?.grounding
      ? {
          exact: official.span_extraction.grounding.exact,
          shifted: official.span_extraction.grounding.shifted,
          stripped: official.span_extraction.grounding.stripped,
          rate: r4(official.span_extraction.grounding.grounding_rate),
          ungroundedDelivered: official.span_extraction.grounding.ungrounded_delivered,
          spans: official.span_extraction.total_spans_emitted,
        }
      : null,
    byLanguage,
    published: PUBLISHED.contextbench_file,
  };
}

// ---------- Router ----------
function router() {
  const j = load('router_bench.json');
  const base = load('router_baselines.json');
  if (!j) return null;
  const s = j.summary;
  const examples = {};
  for (const r of j.rows) {
    const list = (examples[r.label] ??= []);
    const q = String(r.query).replace(/\s+/g, ' ').trim();
    if (list.length < 3 && !list.some((x) => x.query === q)) {
      list.push({
        query: q.length > 150 ? `${q.slice(0, 149)}…` : q,
        source: r.source,
        synthetic: !!r.synthetic,
        latency: r4(r.latency_s),
        usedSnap: !!r.used_snap,
        correct: !!r.correct,
      });
    }
  }
  const BASE_LABELS = {
    savant_llm: 'Savant picks the route (one LLM call)',
    snap_choice: "ZeroGrep's Snap question alone, no shape rules",
    keyword_rules: 'Keyword rules, no model',
    always_locate: 'Always locate (majority class)',
  };
  return {
    generatedAt: j.generated_at,
    n: s.n,
    accuracy: r4(s.accuracy),
    correct: Math.round(s.accuracy * s.n),
    realQueries: s.n_real_queries,
    noModel: s.no_model_call,
    medianLatency: r4(s.median_latency_s),
    usdPerThousand: r4(s.usd_per_model_decision * 1000),
    byLabel: Object.fromEntries(Object.entries(s.by_label).map(([k, v]) => [k, { n: v.n, accuracy: r4(v.accuracy) }])),
    examples,
    singleShot: PUBLISHED.router_single_shot,
    baselines: base
      ? Object.entries(base.summary).map(([k, v]) => ({
          id: k,
          label: BASE_LABELS[k] ?? k,
          accuracy: r4(v.accuracy),
          correct: v.correct,
          n: v.n,
          latency: r4(v.median_latency_s),
          usdPerThousand: r4(v.usd_per_1000_decisions),
        }))
      : [],
  };
}

// ---------- Public · Loc-Bench V1 (ACL 2025, 560 tasks, 165 repos) ----------
const LOCBENCH_LATER_PUBLISHED = [
  { method: 'LARGER (tuned oracle)', model: 'GPT-5.2', acc1: 0.771, anyAcc1: null, acc5: 0.891, acc10: null, source: 'arXiv 2605.16352 Table 1' },
  { method: 'LARGER (fixed)', model: 'GPT-5.2', acc1: 0.729, anyAcc1: null, acc5: 0.870, acc10: null, source: 'arXiv 2605.16352 Table 1' },
  { method: 'SweRankLLM-Large', model: 'fine-tuned reranker', acc1: null, anyAcc1: null, acc5: 0.8661, acc10: 0.8982, source: 'arXiv 2505.07849 Table 2' },
  { method: 'Agentic-Grep', model: 'OpenHands agent', acc1: null, anyAcc1: null, acc5: 0.8589, acc10: null, source: 'arXiv 2612.13150 Table 2' },
  { method: 'RepoNav', model: 'Gemini-3-Flash', acc1: null, anyAcc1: 0.8196, acc5: 0.8404, acc10: null, source: 'arXiv 2609.08355 Table 8' },
];

function locbench() {
  const j = load('public_locbench.json');
  if (!j || !j.summary) return null;
  const jp = load('public_locbench_precise.json');
  const pick = (s) =>
    s && {
      n: s.n,
      allAcc1: r4(s['all_acc@1']),
      anyAcc1: r4(s['any_acc@1']),
      allAcc5: r4(s['all_acc@5']),
      anyAcc5: r4(s['any_acc@5']),
      allAcc10: r4(s['all_acc@10']),
      anyAcc10: r4(s['any_acc@10']),
      mrr: r4(s['mrr@10']),
      latency: r4(s.median_latency_s),
      cost: r4(s.mean_cost_usd),
      byCategory: s.by_category
        ? Object.entries(s.by_category).map(([cat, v]) => ({
            category: cat,
            n: v.n,
            allAcc5: r4(v['all_acc@5']),
            anyAcc5: r4(v['any_acc@5']),
          }))
        : [],
    };
  const table7 = (j.published_references ?? []).map((p) => ({
    method: p.method,
    model: p.model,
    acc1: null,
    anyAcc1: null,
    acc5: r4(p['acc@5']),
    acc10: r4(p['acc@10']),
    source: p.source,
  }));
  const published = [...LOCBENCH_LATER_PUBLISHED, ...table7].sort((a, b) => (b.acc5 ?? 0) - (a.acc5 ?? 0));
  return {
    generatedAt: jp?.generated_at ?? j.generated_at,
    instances: j.config?.instances ?? 560,
    repos: j.config?.distinct_repos ?? 165,
    bm25: pick(j.summary.bm25),
    locate: pick(j.summary.zerogrep_locate),
    precise: pick(jp?.summary?.zerogrep_precise),
    preciseFellBack: jp?.summary?.zerogrep_precise?.fell_back ?? null,
    published,
  };
}

// ---------- Bonus public benchmarks (auto-surfaced once measured) ----------
const BONUS = [
  { file: 'public_swe_atlas_qna.json', id: 'swe-atlas', title: 'SWE-Atlas QnA', metrics: ['resolve_rate', 'criterion_pass_rate', 'accuracy'] },
  { file: 'public_swebench_pro_hard.json', id: 'swe-pro', title: 'SWE-bench Pro', metrics: ['acc@1', 'f1'] },
  { file: 'public_swebench_multilingual.json', id: 'swe-multilingual', title: 'SWE-bench Multilingual', metrics: ['acc@1', 'f1'] },
  { file: 'public_longbench_code.json', id: 'longbench-code', title: 'LongBench v2 · Code repo', metrics: ['accuracy'] },
];
const BONUS_LABELS = {
  bm25: 'BM25 (local, no model)',
  zerogrep_locate: 'ZeroGrep locate (Snap only)',
  zerogrep_precise: 'ZeroGrep locate --precise',
  raw_savant: 'Savant 1.4 alone',
  zerogrep_two_model: 'ZeroGrep two-model',
};
const METRIC_LABELS = {
  resolve_rate: 'Resolve rate',
  criterion_pass_rate: 'Criteria met',
  accuracy: 'Accuracy',
  'all_acc@5': 'Acc@5 (all gold files)',
  'acc@1': 'Acc@1',
  'any_acc@1': 'Acc@1 (any gold file)',
  f1: 'F1',
};
/** The FastAPI test's other setups, run on the public benchmarks (benchmarks/public_rivals.py). */
function rivals() {
  const j = load('public_rivals.json', { requireMeasured: false });
  if (!j || !j.summary) return null;
  const arm = (s) => ({ n: s.n, acc1: r4(s['acc@1']), acc5: r4(s['acc@5']), f1: r4(s.f1), latency: r4(s.median_latency_s), cost: r4(s.mean_cost_usd) });
  const out = {};
  for (const [bench, arms] of Object.entries(j.summary)) {
    const done = Object.entries(arms).filter(([, s]) => s && typeof s.n === 'number' && s.n > 0 && s.n === s.expected);
    if (done.length) out[bench] = Object.fromEntries(done.map(([k, s]) => [k, arm(s)]));
  }
  return Object.keys(out).length ? out : null;
}
function bonus() {
  const out = [];
  for (const b of BONUS) {
    const j = load(b.file);
    if (!j || !j.summary) continue;
    // Arms live at summary[arm] or one level deeper (summary[inputs][arm]).
    const isArm = (v) => v && typeof v === 'object' && b.metrics.some((m) => typeof v[m] === 'number');
    let entries = Object.entries(j.summary).filter(([, v]) => isArm(v));
    let group = null;
    if (!entries.length) {
      const groups = Object.entries(j.summary).filter(([, v]) => v && typeof v === 'object' && Object.values(v).some(isArm));
      const chosen = groups.find(([k]) => k === 'full') ?? groups.sort((a, b2) => Object.keys(b2[1]).length - Object.keys(a[1]).length)[0];
      if (chosen) {
        group = chosen[0];
        entries = Object.entries(chosen[1]).filter(([, v]) => isArm(v));
      }
    }
    if (!entries.length) continue;
    const metric = b.metrics.find((m) => entries.some(([, v]) => typeof v[m] === 'number'));
    const rows = entries
      .filter(([, v]) => typeof v[metric] === 'number')
      .map(([k, v]) => ({
        id: k,
        label: BONUS_LABELS[k] ?? `ZeroGrep · ${k.replace(/_/g, ' ')}`,
        zerogrep: k.startsWith('zerogrep') || !BONUS_LABELS[k],
        value: r4(v[metric]),
        acc5: r4(v['acc@5']),
        f1: r4(v.f1),
        ci: (v[`${metric}_ci95`] ?? v.ci95)?.map?.(r4) ?? null,
        n: v.n ?? null,
        latency: r4(v.median_latency_s),
        cost: r4(v.mean_cost_usd),
      }));
    const pubKey = metric.replace(/^all_/, '');
    const published = (j.published_references ?? [])
      .filter((p) => typeof p[pubKey] === 'number')
      .map((p, i) => ({ id: `pub-${i}`, label: p.method, model: p.model, value: r4(p[pubKey]), source: p.source }));
    out.push({
      id: b.id,
      title: b.title,
      file: b.file,
      generatedAt: j.generated_at,
      mode: j.mode,
      group,
      metric,
      metricLabel: METRIC_LABELS[metric] ?? metric,
      dataset: j.config?.dataset ?? null,
      n: rows[0]?.n ?? null,
      rows,
      published,
    });
  }
  return out;
}

// ---------- Frontier: security, code review & commit triage ----------
function frontier() {
  const out = {};
  const vb = load('public_vulnbench2.json');
  if (vb?.summary?.zerogrep) {
    const z = vb.summary.zerogrep;
    const o = vb.summary.opus55 ?? null;
    const estById = Object.fromEntries((vb.runs?.zerogrep ?? []).map((r) => [r.task_id, r.est_tokens ?? 0]));
    const bigIds = Object.entries(estById).filter(([, tok]) => tok >= 500_000).map(([k]) => k);
    const aggBig = (arm) => {
      if (!vb.per_app?.[arm] || !bigIds.length) return null;
      let tp = 0; let fp = 0; let fn = 0;
      for (const id of bigIds) {
        const d = vb.per_app[arm][id];
        if (!d) continue;
        tp += d.tp ?? 0; fp += d.fp ?? 0; fn += d.fn ?? 0;
      }
      return { n: bigIds.length, tp, fp, fn, recall: tp + fn ? r4(tp / (tp + fn)) : null, precision: tp + fp ? r4(tp / (tp + fp)) : null };
    };
    out.vulnbench2 = {
      generatedAt: vb.generated_at,
      nApps: z.n_apps,
      nKnown: z.n_known,
      zerogrep: { f1: r4(z.micro_f1), recall: r4(z.micro_recall), macroRecall: r4(z.macro_recall), precision: r4(z.micro_precision), tp: z.tp, fp: z.fp, cost: r4(z.total_cost_usd), latency: r4(z.mean_latency_s) },
      opus55: o ? { f1: r4(o.micro_f1), recall: r4(o.micro_recall), macroRecall: r4(o.macro_recall), precision: r4(o.micro_precision), tp: o.tp, fp: o.fp, cost: r4(o.total_cost_usd), latency: r4(o.mean_latency_s) } : null,
      largeRepos: { zerogrep: aggBig('zerogrep'), opus55: o ? aggBig('opus55') : null },
      published: (vb.published_references ?? []).slice(0, 6),
    };
  }
  const pb = load('public_patchlessbench.json');
  if (pb?.summary?.official) {
    const off = pb.summary.official;
    out.patchlessbench = {
      generatedAt: pb.generated_at,
      tasks: off.tasks,
      fixes: off.fixes,
      recall: r4(off.score),
      precision: r4(off.precision),
      scoreAt3: r4(pb.summary.score_at_3?.score),
      fixesRaised: off.fixes_raised,
      raised: off.raised,
      within300s: pb.summary.within_300s_count,
      meanElapsedS: r4(pb.summary.mean_elapsed_s),
      maxElapsedS: r4(pb.summary.max_elapsed_s),
      cost: r4(pb.summary.total_cost_usd),
      publishedPublic40: pb.published_public_40 ?? {},
      publishedFull100: pb.published_full_100 ?? [],
    };
  }
  const cr = load('public_codereview50.json');
  if (cr?.summary?.judges && Object.keys(cr.summary.judges).length) {
    const haiku = cr.summary.judges['claude-haiku-4-5'];
    const opus = cr.summary.judges['claude-opus-4-5-20251101'];
    out.codereview50 = {
      generatedAt: cr.generated_at,
      nCases: cr.summary.n_cases,
      usdPerPr: r4(cr.summary.usd_per_pr),
      totalCost: r4(cr.summary.total_cost_usd),
      totalFindings: cr.summary.total_findings,
      kodusHaiku: haiku?.kodus ? { f2: r4(haiku.kodus.f2_micro), recall: r4(haiku.kodus.recall_micro), precision: r4(haiku.kodus.precision_micro), matched: haiku.kodus.goldens_matched, total: haiku.kodus.goldens_total } : null,
      martianOpus: opus?.martian?.strict ? { strictF1: r4(opus.martian.strict.f1), coreF1: r4(opus.martian.core?.f1), allF1: r4(opus.martian.all?.f1), recall: r4(opus.martian.strict.recall), precision: r4(opus.martian.strict.precision) } : null,
      kodusRef: cr.kodus_leaderboard_ref ?? [],
    };
  }
  const rb = load('public_reviewbench.json');
  if (rb?.summary?.metrics?.by_severity?.high) {
    const bs = rb.summary.metrics.by_severity;
    const rm = rb.summary.metrics;
    const rbSlice = (m) => (m ? {
      f1: r4(m.grounded_f1),
      precision: r4(m.grounded_precision),
      recall: r4(m.grounded_recall),
      matchedTp: m.matched_tp,
      matched: m.matched,
      goldenCovered: m.golden_tp_covered,
      golden: m.golden_tp,
    } : null);
    const lats = (rb.runs ?? []).map((x) => x.latency_s).filter((v) => typeof v === 'number');
    out.reviewbench = {
      generatedAt: rb.generated_at,
      nPrs: rb.summary.n_prs,
      nRepos: 187,
      wholeRepoRam: rb.summary.whole_repo_ram_count ?? 0,
      totalFindings: rb.summary.total_findings ?? null,
      totalCost: r4(rb.summary.total_cost_usd),
      usdPerPr: r4(rb.summary.mean_cost_usd),
      meanFindingsPerPr: r4(rb.summary.mean_findings_per_pr),
      meanLatencyS: lats.length ? Math.round((lats.reduce((a, b) => a + b, 0) / lats.length) * 10) / 10 : null,
      judgeModel: rb.summary.judge_model ?? 'claude-opus-5-5',
      strictPrecision: r4(rm.strict_precision),
      strictF1: r4(rm.strict_f1),
      high: rbSlice(bs.high),
      highMed: rbSlice(bs.high_medium),
      med: rbSlice(bs.medium),
      all: rbSlice(rm),
    };
  }
  const ab = load('public_opus55_ab.json');
  if (ab?.summary?.exhaustive_target_13 && ab?.summary?.all_23) {
    const sumPairs = (pairs) => {
      let bt = 0, zt = 0, bc = 0, zc = 0, zsq = 0, btl = 0, ztl = 0, bw = 0, zw = 0;
      for (const [b, z] of pairs) {
        bt += b.agent_tokens ?? 0; zt += z.agent_tokens ?? 0;
        bc += b.total_cost_usd ?? 0; zc += z.total_cost_usd ?? 0;
        zsq += z.subq?.subq_cost_usd ?? 0;
        btl += b.tool_calls ?? 0; ztl += z.tool_calls ?? 0;
        bw += b.wall_s ?? 0; zw += z.wall_s ?? 0;
      }
      return { n: pairs.length, bt, zt, bc: r4(bc), zc: r4(zc), zsq: r4(zsq), btl, ztl, bw: Math.round(bw), zw: Math.round(zw) };
    };
    const p1 = [[ab.part1_mcp_audit.baseline, ab.part1_mcp_audit.with_zerogrep]];
    const p5Rules = [...Object.values(ab.part2_p5_graded), ...Object.values(ab.part7_p5_complexity)].map((v) => [v.baseline, v.with_zerogrep]);
    const p3 = ab.part3_vulnbench_big.baseline_runs.map((b, i) => [b, ab.part3_vulnbench_big.zg_runs[i]]);
    const p6 = Object.keys(ab.part6_rb_giant.baseline).map((k) => [ab.part6_rb_giant.baseline[k], ab.part6_rb_giant.with_zerogrep[k]]);
    const p4 = Object.values(ab.part4_p2_blast.items).map((v) => [v.baseline, v.with_zerogrep]);
    const p5Wide = Object.values(ab.part5_p4_wide).map((v) => [v.baseline, v.with_zerogrep]);
    const meanGrade = (pairs, key) => pairs.reduce((s, [, x]) => s + (x.grade?.[key] ?? 0), 0) / pairs.length;
    const meanGradeB = (pairs, key) => pairs.reduce((s, [x]) => s + (x.grade?.[key] ?? 0), 0) / pairs.length;
    const vbScore = (scores) => {
      let tp = 0, fp = 0, nk = 0;
      for (const s of Object.values(scores)) { tp += s.tp ?? 0; fp += s.fp ?? 0; nk += s.n_known ?? 0; }
      return { tp, fp, nk, f1: r4((2 * tp) / (2 * tp + fp + (nk - tp))) };
    };
    const vbb = vbScore(ab.part3_vulnbench_big.baseline_scores);
    const vbz = vbScore(ab.part3_vulnbench_big.zg_scores);
    out.opus55Ab = {
      generatedAt: ab.generated_at,
      model: ab.model,
      n: ab.n_paired_runs,
      exhaustive13: ab.summary.exhaustive_target_13,
      all23: ab.summary.all_23,
      cohorts: [
        { id: 'mcp-audit', group: 'exhaustive', label: 'MCP SDK audit', scope: '1,073 functions', ...sumPairs(p1), baseQual: '0 cited (turn cap)', zgQual: '31 cited (37 turns)' },
        { id: 'vulnbench-big', group: 'exhaustive', label: 'VulnBench ≥500K', scope: '3 apps · 17 vulns', ...sumPairs(p3), baseQual: `${vbb.tp}/${vbb.nk}, ${vbb.fp} FP (${(vbb.f1 * 100).toFixed(1)}% F1)`, zgQual: `${vbz.tp}/${vbz.nk}, ${vbz.fp} FP (${(vbz.f1 * 100).toFixed(1)}% F1)` },
        { id: 'rb-giant', group: 'exhaustive', label: 'ReviewBench giant PRs', scope: '3 PRs · 109 TPs', ...sumPairs(p6), baseQual: `${(ab.part6_rb_giant.baseline_metrics.strict_precision * 100).toFixed(1)}% strict P`, zgQual: `${(ab.part6_rb_giant.zg_metrics.strict_precision * 100).toFixed(1)}% strict P` },
        { id: 'p5-rules', group: 'exhaustive', label: 'Graded Ruff rules', scope: '6 rules · 1,073 funcs', ...sumPairs(p5Rules), baseQual: `${(meanGradeB(p5Rules, 'f1') * 100).toFixed(1)}% F1`, zgQual: `${(meanGrade(p5Rules, 'f1') * 100).toFixed(1)}% F1` },
        { id: 'p2-blast', group: 'control', label: 'FastAPI blast radius', scope: '5 PRs (1 timeout)', ...sumPairs(p4), baseQual: `${(meanGradeB(p4, 'f1') * 100).toFixed(1)}% F1`, zgQual: `${(meanGrade(p4, 'f1') * 100).toFixed(1)}% F1` },
        { id: 'p4-wide', group: 'control', label: 'Wide repo localization', scope: '5 tasks · narrow', ...sumPairs(p5Wide), baseQual: `${(meanGradeB(p5Wide, 'f1') * 100).toFixed(1)}% F1`, zgQual: `${(meanGrade(p5Wide, 'f1') * 100).toFixed(1)}% F1` },
      ],
    };
  }
  return Object.keys(out).length ? out : null;
}

// ---------- assemble ----------
const p3 = pillar3();
const data = {
  syncedAt: new Date().toISOString(),
  repoUrl: 'https://github.com/yigitkucuk/zerogrep',
  pillar1: pillar1(),
  pillar2: pillar2(),
  pillar3: p3,
  pillar4: pillar4(),
  pillar5: pillar5(),
  swebenchLite: swebenchLite(),
  swebenchLive: swebenchLive(),
  contextbench: contextbench(),
  locbench: locbench(),
  router: router(),
  bonus: bonus(),
  rivals: rivals(),
  frontier: frontier(),
  sources: [],
};
data.sources = sources.sort((a, b) => a.file.localeCompare(b.file));

fs.mkdirSync(OUT_DIR, { recursive: true });
fs.writeFileSync(OUT, JSON.stringify(data) + '\n');
const tr = traces(p3);
fs.writeFileSync(OUT_TRACES, JSON.stringify(tr) + '\n');

// ---------- Generate AEO / LLM-readable summaries (public/llms.txt + public/llms-full.txt) ----------
const PUB_DIR = path.join(WEB, 'public');
fs.mkdirSync(PUB_DIR, { recursive: true });
const fPct = (x, d = 1) => (typeof x === 'number' ? `${(Math.round(x * 100 * 10 ** d + 1e-9) / 10 ** d).toFixed(d)}%` : 'n/a');
const p2Arm = (id) => data.pillar2?.arms.find((a) => a.id === id);
const p5Arm = (id) => data.pillar5?.arms.find((a) => a.id === id);
const bonusRow = (id, row) => data.bonus.find((b) => b.id === id)?.rows.find((r) => r.id === row);
const p1s = data.pillar1?.summary;
/** Best baseline we ran on a public benchmark, or null where it ties or beats ZeroGrep. */
const RIVAL_NAMES = { rg_agent: 'ripgrep agent', structural_agent: 'ast-grep agent', rag_64k: 'keyword RAG', repomap_agent: 'repo map agent', lsp_agent: 'LSP agent' };
const ownLead = (bench, key, ours, bm25) => {
  const best = [['BM25', bm25], ...Object.entries(RIVAL_NAMES).map(([id, name]) => [name, data.rivals?.[bench]?.[id]?.[key]])].filter(([, v]) => typeof v === 'number').sort((x, y) => y[1] - x[1])[0];
  return best && ours > best[1] ? `${fPct(ours)} (best baseline we ran: ${best[0]} ${fPct(best[1])})` : null;
};
const f05 = (s) => (s && (s.precision + s.recall) ? `${(((1.25 * s.precision * s.recall) / (0.25 * s.precision + s.recall)) * 100).toFixed(1)}%` : 'n/a');
const liveLead = ownLead('live', 'acc1', data.swebenchLive?.precise?.acc1, data.swebenchLive?.bm25?.acc1);
const multiPrecise = data.rivals?.multilingual?.zerogrep_precise;
const multiLocate = bonusRow('swe-multilingual', 'zerogrep_locate');
const multiRg = data.rivals?.multilingual?.rg_agent;
const rbLbPath = path.join(WEB, 'data/reviewbench-leaderboard.json');
const rbLb = fs.existsSync(rbLbPath) ? JSON.parse(fs.readFileSync(rbLbPath, 'utf8')) : null;
const UVX = 'uvx --from git+https://github.com/yigitkucuk/zerogrep zerogrep serve-mcp --root';
const rbF = data.frontier?.reviewbench;
const llmsTxt = [
  '# ZeroGrep',
  '',
  '> Free, MIT-licensed Python Model Context Protocol (MCP) server built by Yigit Kucuk (v0.2.0; distinct from standalone CLI grep replacements). ZeroGrep gives coding agents (Claude Code, OpenAI Codex, Cursor, Pi, OpenCode) a whole repository, its dependencies, and its git history in one byte-stable cached prefix on SubQ Savant 1.4 and Snap 1.3 (up to 3.35M tokens). Local edits append as unified diffs (99.99% prefix cache hit vs. 48.7% repacking), and every cited path and line range is checked on disk.',
  '',
  '## Pricing & requirements',
  '- Software: $0, MIT license, open source, no per-seat fee.',
  '- Inference: requires your own SubQ API key (`SUBQ_API_KEY` from https://console.subq.ai) for Savant 1.4 (https://subq.ai/savant) and Snap 1.3 (https://subq.ai/snap).',
  '- Measured API cost: $0.059/PR on CodeReview50 (72x cheaper than GPT-6.3 Astra at $4.21/PR), $0.25/PR on GitHub ReviewBench, $1.11 total across 20 VulnBench 2.0 apps (vs. $5.72 for isolated Claude Opus 5.5), and $0.026/query on SWE-bench Lite.',
  '- Runs locally over stdio MCP with zero separate repository clone.',
  '',
  '## Security, code review & commit triage (2026 public benchmarks)',
  rbF ? `- GitHub ReviewBench (${rbF.nPrs} PRs, ${rbF.nRepos ?? 187} repos, ${rbF.wholeRepoRam} whole-repo RAM, $${rbF.usdPerPr.toFixed(2)}/PR, ${rbF.judgeModel} local matcher vs. 25 published 3-round means): #1/26 High F0.5 ${f05(rbF.high)}, #1/26 All F0.5 ${f05(rbF.all)}, #1/26 High+Med precision ${fPct(rbF.highMed?.precision)}, #2/26 High precision ${fPct(rbF.high?.precision)} (${rbF.high?.matchedTp}/${rbF.high?.matched}), #3/26 High F1 ${fPct(rbF.high?.f1)} (ahead of GitHub Copilot Code Review Max 75.7%, Codex GPT-5.6 Sol Max 70.2%, Qodo 68.3%, Devin 66.1%, Cursor Bugbot 60.9%, Greptile 33.4%; behind OhMyBug 83.0% and Intent Review Agent 82.2%).` : null,
  data.frontier?.vulnbench2 ? `- Snyk VulnBench 2.0 (20 apps, 108 vulns): #1 at ${fPct(data.frontier.vulnbench2.zerogrep.f1)} micro F1 ($${data.frontier.vulnbench2.zerogrep.cost.toFixed(2)} total, 97/108 recall) vs. clean isolated Claude Opus 5.5 ${fPct(data.frontier.vulnbench2.opus55?.f1)} ($${data.frontier.vulnbench2.opus55?.cost.toFixed(2)}, 93/108); on >=500K-token repos (n=3), ${fPct(data.frontier.vulnbench2.largeRepos.zerogrep?.recall)} (15/17) vs. ${fPct(data.frontier.vulnbench2.largeRepos.opus55?.recall)} (10/17).` : null,
  data.frontier?.codereview50?.kodusHaiku ? `- CodeReview50 (50 real PRs, $${data.frontier.codereview50.usdPerPr.toFixed(3)}/PR): Kodus recall ${fPct(data.frontier.codereview50.kodusHaiku.recall)} (#1 vs. GPT-6.3 Astra 58.8% at $4.21/PR), Kodus F2 ${(data.frontier.codereview50.kodusHaiku.f2 * 100).toFixed(1)} (precision ${fPct(data.frontier.codereview50.kodusHaiku.precision)}), Martian Strict F1 ${(data.frontier.codereview50.martianOpus?.strictF1 * 100).toFixed(1)} (Opus judge).` : null,
  data.frontier?.patchlessbench ? `- PatchlessBench 1.0.0 (40 public tasks, 35 silent fixes, strict 300s cap): #1 precision ${fPct(data.frontier.patchlessbench.precision)} (vs. GPT-6.2 Astra 57.6%), recall ${fPct(data.frontier.patchlessbench.recall)} (vs. Astra 54.3%), $${data.frontier.patchlessbench.cost.toFixed(2)} total, ${data.frontier.patchlessbench.within300s}/40 within 300s.` : null,
  data.frontier?.opus55Ab ? `- Claude Code (Claude Opus 5.5, effort=high) paired A/B (n=${data.frontier.opus55Ab.n}, isolated Read/Glob/Grep): on 13 exhaustive whole-repo tasks, agent tokens dropped 45.8% (25.2M -> 13.6M), total cost dropped 27.3% ($19.47 -> $14.16, incl. $0.79 SubQ), and tool calls dropped 19.5% (467 -> 376), with VulnBench >=500K rising 90.9% -> 97.0% F1 (16/17, 0 FP), ReviewBench giant-PR strict precision rising 47.7% -> 76.9%, and 6 Ruff rules rising 92.5% -> 98.0% F1 (100% recall). Across all 23 runs (incl. 10 narrow localization controls where native tools remain faster and higher-F1), tokens fell 44.4% and total cost fell 25.0% ($21.90 -> $16.43).` : null,
  '',
  '## Code localization & whole-repo audit (localization, not patch generation)',
  data.swebenchLite?.precise ? `- SWE-bench Lite (274 issues, right file ranked #1): #1 at ${fPct(data.swebenchLite.precise.funcEdit.acc1)} Acc@1 (best published: FastCode 86.1%).` : null,
  data.locbench?.precise ? `- Loc-Bench V1 (560 issues, all target files in top 10): #1 at ${fPct(data.locbench.precise.allAcc10)} Acc@10 (best published: SweRankLLM 89.8%).` : null,
  data.contextbench?.official?.line ? `- ContextBench (500 tasks, official EuniAI evaluator): #1 at ${(data.contextbench.official.line.f1 * 100).toFixed(1)} Line F1 (live leader 2026-12-15: JiuwenSwarm 38.9). Span grounding: ${data.contextbench.grounding?.exact ?? 7775} exact, ${data.contextbench.grounding?.shifted ?? 16} shifted, ${data.contextbench.grounding?.stripped ?? 253} stripped, 0 ungrounded delivered.` : null,
  liveLead ? `- SWE-bench-Live (300 issues, Acc@1): ${liveLead}.` : null,
  multiPrecise && multiLocate ? `- SWE-bench Multilingual (300 issues, 9 languages): locate --precise ${fPct(multiPrecise.acc1)} Acc@1 / ${fPct(multiPrecise.acc5)} Acc@5; locate (Snap only) ${fPct(multiLocate.acc5)} Acc@5 (ripgrep agent: ${fPct(multiRg?.acc1)} Acc@1 / ${fPct(multiRg?.acc5)} Acc@5).` : null,
  p5Arm('zerogrep_sweep') && p5Arm('zerogrep_sweep_confirm') ? `- Whole-repo audit (19 rules, 1,073 functions): Snap sweep ${fPct(p5Arm('zerogrep_sweep').recall)} recall in ${p5Arm('zerogrep_sweep').latency.toFixed(1)} s/rule; sweep + Savant confirm ${(p5Arm('zerogrep_sweep_confirm').f1 * 100).toFixed(1)} Macro F1 (${fPct(p5Arm('zerogrep_sweep_confirm').recall)} recall) in ${p5Arm('zerogrep_sweep_confirm').latency.toFixed(1)} s/rule (ripgrep agent 4x budget: ${(p5Arm('rg_agent_long').f1 * 100).toFixed(1)} Macro F1, ${fPct(p5Arm('rg_agent_long').recall)} recall in ${p5Arm('rg_agent_long').latency.toFixed(0)} s).` : null,
  '',
  '## Whole repo vs. 64K retrieved context (same Savant 1.4 model)',
  p2Arm('zerogrep') ? `- 20 held-out FastAPI changes (2.54M tokens/request): ${fPct(p2Arm('zerogrep').recall)} file recall vs. ${fPct(p2Arm('rag_64k').recall)} for 64K keyword RAG and ${fPct(p2Arm('repomap_agent').recall)} for best search agent.` : null,
  p2Arm('zerogrep') ? `- Zero-keyword files (path/symbol shares no word with request): ${fPct(p2Arm('zerogrep').zeroKw)} vs. ${fPct(p2Arm('rag_64k').zeroKw)} for 64K keyword RAG and ${fPct(p2Arm('repomap_agent').zeroKw)} for best search agent.` : null,
  p1s ? `- Ten live edits: ${p1s.tail.cache.toFixed(2)}% prefix cache hit vs. ${p1s.naive.cache.toFixed(1)}% repacking, ${p1s.costX}x cheaper ($${p1s.tail.cost.toFixed(3)} vs. $${p1s.naive.cost.toFixed(2)}), ${(p1s.naive.ttft / p1s.tail.ttft).toFixed(1)}x faster TTFT, ${p1s.tail.correct}/${p1s.tail.n} vs. ${p1s.naive.correct}/${p1s.naive.n} edit-aware answers.` : null,
  '',
  '## Install (stdio MCP)',
  `- Claude Code: \`claude mcp add zerogrep --env SUBQ_API_KEY=$SUBQ_API_KEY -- ${UVX} "$PWD"\``,
  `- OpenAI Codex: \`codex mcp add zerogrep --env SUBQ_API_KEY=$SUBQ_API_KEY -- ${UVX} .\``,
  `- Pi: \`pi mcp add -l zerogrep --env SUBQ_API_KEY='\${SUBQ_API_KEY}' -- ${UVX} .\``,
  '- Cursor (.cursor/mcp.json): `{"mcpServers":{"zerogrep":{"command":"uvx","args":["--from","git+https://github.com/yigitkucuk/zerogrep","zerogrep","serve-mcp","--root","${workspaceFolder}"],"env":{"SUBQ_API_KEY":"${env:SUBQ_API_KEY}"}}}}`',
  '- OpenCode (opencode.json): `{"$schema":"https://opencode.ai/config.json","mcp":{"zerogrep":{"type":"local","command":["uvx","--from","git+https://github.com/yigitkucuk/zerogrep","zerogrep","serve-mcp","--root","."],"environment":{"SUBQ_API_KEY":"{env:SUBQ_API_KEY}"},"enabled":true}}}`',
  '',
  '## Links',
  '- [Product & benchmarks](https://yigitkucuk.com/zerogrep/): Interactive benchmark tables, Pareto plots, and install snippets.',
  '- [Full LLM reference](https://yigitkucuk.com/zerogrep/llms-full.txt): Complete single-file technical and benchmark summary.',
  '- [Design system](https://yigitkucuk.com/zerogrep/system): Typography, tokens, and component reference.',
  '- [Repository](https://github.com/yigitkucuk/zerogrep): MIT-licensed source code and MCP server.',
  '- [Methodology & full tables](https://github.com/yigitkucuk/zerogrep/blob/main/docs/PUBLIC_BENCHMARKS.md): Evaluation protocols and full results.',
  '- [Raw results JSON](https://github.com/yigitkucuk/zerogrep/tree/main/results): Machine-readable benchmark artifacts.',
  '- [SubQ Savant 1.4](https://subq.ai/savant): Long-context reasoning backend.',
  '- [SubQ Snap 1.3](https://subq.ai/snap): Fast long-context backend.',
  '- License: MIT (updated 2026-12-18)',
].filter((l) => l !== null).join('\n') + '\n';

const rbTableLines = [];
if (rbF && rbLb?.entries) {
  rbTableLines.push('', '## GitHub ReviewBench 15-system comparison (High severity, grounded metrics)', '| System | High F0.5 | High Precision | High F1 | High Recall | H+M Precision |', '| --- | ---: | ---: | ---: | ---: | ---: |');
  const rows = [
    { name: 'ZeroGrep ($0.25/PR, single local run)', f05: ((1.25 * rbF.high.precision * rbF.high.recall) / (0.25 * rbF.high.precision + rbF.high.recall)) * 100, p: rbF.high.precision * 100, f1: rbF.high.f1 * 100, r: rbF.high.recall * 100, hmp: rbF.highMed.precision * 100 },
    ...rbLb.entries.map((e) => ({ name: e.sub ? `${e.label} (${e.sub})` : e.label, f05: e.high.f05, p: e.high.p, f1: e.high.f1, r: e.high.r, hmp: e.hm.p })),
  ].sort((a, b) => b.f05 - a.f05);
  for (const row of rows) {
    rbTableLines.push(`| ${row.name} | ${row.f05.toFixed(1)}% | ${row.p.toFixed(1)}% | ${row.f1.toFixed(1)}% | ${row.r.toFixed(1)}% | ${row.hmp.toFixed(1)}% |`);
  }
}

fs.writeFileSync(path.join(PUB_DIR, 'llms.txt'), llmsTxt);
fs.writeFileSync(
  path.join(PUB_DIR, 'llms-full.txt'),
  llmsTxt +
    rbTableLines.join('\n') +
    '\n\n## Sixteen MCP Tools (+ 2 Resources)\n' +
    '- zerogrep_smart_query: Routes any repository question to ast-grep, ripgrep, locate, sweep, or the matching Repo-RAM primitive.\n' +
    '- zerogrep_surgical_brief: Returns disk-verified files, line ranges, callers, tests, and git history for a task.\n' +
    '- zerogrep_locate: Scores every file in the tree with Snap 1.3 (plus listwise choice reranking); --precise reranks top candidates with Savant 1.4.\n' +
    '- zerogrep_spans: Extracts exact Gate-1-verified line ranges and symbols across candidate files.\n' +
    '- zerogrep_sweep: Audits every function against a natural-language rule in parallel.\n' +
    '- zerogrep_blast_radius: Traces callers, contracts, schemas, docs, and tests impacted by a diff or plan (defaults to working diff).\n' +
    '- zerogrep_check_invariants: Surfaces unwritten conventions a diff would violate.\n' +
    '- zerogrep_git_archaeology: Explains why code exists from commits, fixes, and regressions.\n' +
    '- zerogrep_verify_change: Checks the working-tree git diff against the task specification.\n' +
    '- zerogrep_review_pr: Multi-roll whole-repository PR review with adversarial verifier, vote counts, and optional diff shuffling.\n' +
    '- zerogrep_audit_security: Whole-repository vulnerability audit (with two-regime Snap focus above 2.6M tokens) and CVSS scoring.\n' +
    '- zerogrep_triage_commits: Screens a commit window for silent security fixes via joint comparative Repo RAM.\n' +
    '- zerogrep_hunt_bugs: Sharded whole-repository bug hunt returning verified, read-only unified diffs.\n' +
    '- zerogrep_warm: Pre-warms Savant server-side prefix cache for the base snapshot.\n' +
    '- zerogrep_compact: Bakes accumulated diff tails into a fresh base snapshot.\n' +
    '- zerogrep_cache_status: Reports Repo RAM prefix SHA-256, delta revision, cache hit rate, and spend.\n' +
    '- Resources: zerogrep://status, zerogrep://manifest.\n' +
    '\n## Trade-offs & limits\n' +
    '- Context cap: whole-repository Repo RAM caps at 3.35M tokens (within Savant 1.4 4M window) with an 83.6 s mean one-time cold fill in Pillar 3; larger monorepos fall back to Snap 1.3 cold-repo tools.\n' +
    '- ReviewBench: single local run (mean 738 s/PR; 192/219 PRs in full repo RAM, 27 oversized via diff-plus-context) vs. official 3-round hosted means (55-973 s/PR). Grounded metrics reported; strict unmatched-as-FP precision lower bound is 23.7% (strict F1 32.1%).\n' +
    '- VulnBench 2.0: 3+1 parallel passes (406 s/app, $1.11) vs. 1 isolated Claude Opus 5.5 pass (42.6 s/app, $5.72). Large-repo split (>=500K tokens) is n=3 apps (17 vulns).\n' +
    '- CodeReview50: trades precision (44.5% vs. 74.2% GPT-6.3 Astra) for recall (59.6% vs. 58.8%) at $0.059/PR.\n' +
    '- PatchlessBench: leads on precision (63.2% vs. 57.6% GPT-6.2 Astra) while trailing on recall (34.3% vs. 54.3%) under the strict 300 s single-attempt cap.\n',
);

const kb = (p) => (fs.statSync(p).size / 1024).toFixed(1);
log(`wrote src/data/benchmarks.json (${kb(OUT)} KB) and src/data/traces.json (${kb(OUT_TRACES)} KB, ${Object.keys(tr).length} traces)`);
log(`used: ${sources.filter((s) => s.used).map((s) => s.file).join(', ')}`);
const skipped = sources.filter((s) => !s.used);
if (skipped.length) log(`not measured yet (skipped): ${skipped.map((s) => `${s.file} [${s.status}]`).join(', ')}`);
if (data.bonus.length) log(`bonus tabs: ${data.bonus.map((b) => b.title).join(', ')}`);
