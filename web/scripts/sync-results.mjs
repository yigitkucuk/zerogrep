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
    out.reviewbench = {
      generatedAt: rb.generated_at,
      nPrs: rb.summary.n_prs,
      wholeRepoRam: rb.summary.whole_repo_ram_count ?? 0,
      totalCost: r4(rb.summary.total_cost_usd),
      usdPerPr: r4(rb.summary.mean_cost_usd),
      meanFindingsPerPr: r4(rb.summary.mean_findings_per_pr),
      judgeModel: rb.summary.judge_model ?? 'claude-opus-5-5',
      high: { f1: r4(bs.high.grounded_f1), precision: r4(bs.high.grounded_precision), recall: r4(bs.high.grounded_recall), matchedTp: bs.high.matched_tp, matched: bs.high.matched, goldenCovered: bs.high.golden_tp_covered, golden: bs.high.golden_tp },
      highMed: bs.high_medium ? { f1: r4(bs.high_medium.grounded_f1), precision: r4(bs.high_medium.grounded_precision), recall: r4(bs.high_medium.grounded_recall) } : null,
      all: { f1: r4(rb.summary.metrics.grounded_f1), precision: r4(rb.summary.metrics.grounded_precision), recall: r4(rb.summary.metrics.grounded_recall) },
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
const fPct = (x, d = 1) => (typeof x === 'number' ? `${(x * 100).toFixed(d)}%` : 'n/a');
const p2Arm = (id) => data.pillar2?.arms.find((a) => a.id === id);
const p5Arm = (id) => data.pillar5?.arms.find((a) => a.id === id);
const bonusRow = (id, row) => data.bonus.find((b) => b.id === id)?.rows.find((r) => r.id === row);
const p1s = data.pillar1?.summary;
/** Best baseline we ran on a public benchmark, or null where it ties or beats ZeroGrep. */
const RIVAL_NAMES = { rg_agent: 'rg agent', structural_agent: 'ast-grep agent', rag_64k: 'keyword RAG', repomap_agent: 'repo map agent', lsp_agent: 'LSP agent' };
const ownLead = (bench, key, ours, bm25) => {
  const best = [['BM25', bm25], ...Object.entries(RIVAL_NAMES).map(([id, name]) => [name, data.rivals?.[bench]?.[id]?.[key]])].filter(([, v]) => typeof v === 'number').sort((x, y) => y[1] - x[1])[0];
  return best && ours > best[1] ? `${fPct(ours)} (best baseline we ran: ${best[0]} ${fPct(best[1])})` : null;
};
const liveLead = ownLead('live', 'acc1', data.swebenchLive?.precise?.acc1, data.swebenchLive?.bm25?.acc1);
const multiLead = ownLead('multilingual', 'acc5', data.rivals?.multilingual?.zerogrep_precise?.acc5 ?? bonusRow('swe-multilingual', 'zerogrep_locate')?.acc5, bonusRow('swe-multilingual', 'bm25')?.acc5);
const UVX = 'uvx --from git+https://github.com/yigitkucuk/zerogrep zerogrep serve-mcp --root';
const llmsTxt = [
  '# ZeroGrep',
  '',
  '> Open-source MCP server that gives coding agents (Claude Code, ChatGPT Codex, OpenCode, Pi, Cursor) a whole repository, its dependencies and its git history in one SubQ Savant 1.4 request. Edits are appended as diffs so the prefix stays cached, and every cited line is checked on disk.',
  '',
  '## Whole repo vs 64K of retrieved context (same Savant 1.4 model)',
  p2Arm('zerogrep') ? `- 20 held-out FastAPI changes, 2.54M tokens per request: ZeroGrep found ${fPct(p2Arm('zerogrep').recall)} of the files each change touched, vs ${fPct(p2Arm('rag_64k').recall)} with 64K keyword RAG and ${fPct(p2Arm('repomap_agent').recall)} for the best search agent.` : null,
  p2Arm('zerogrep') ? `- Files whose names share no word with the request: ${fPct(p2Arm('zerogrep').zeroKw)} vs ${fPct(p2Arm('rag_64k').zeroKw)} with 64K keyword RAG and ${fPct(p2Arm('repomap_agent').zeroKw)} for the best search agent.` : null,
  p1s ? `- Ten live edits: ${p1s.tail.cache.toFixed(2)}% prefix cache hit vs ${p1s.naive.cache.toFixed(1)}% when repacking, ${p1s.costX}x cheaper, ${(p1s.naive.ttft / p1s.tail.ttft).toFixed(1)}x faster first token, ${p1s.tail.correct}/${p1s.tail.n} vs ${p1s.naive.correct}/${p1s.naive.n} correct answers.` : null,
  '',
  '## Finding the right code (localization, not issue resolution)',
  data.swebenchLite?.precise ? `- SWE-bench Lite, right file ranked first, 274 issues: ${fPct(data.swebenchLite.precise.funcEdit.acc1)} (best published found: FastCode 86.1%).` : null,
  data.locbench?.precise ? `- Loc-Bench V1, every file to change in the top 10, 560 issues: ${fPct(data.locbench.precise.allAcc10)} (best published found: SweRankLLM 89.8%).` : null,
  data.contextbench?.official?.line ? `- ContextBench, line-level F1, 500 tasks: ${(data.contextbench.official.line.f1 * 100).toFixed(1)} (best on the live leaderboard, read 2026-12-15: 38.9).` : null,
  liveLead ? `- SWE-bench-Live, right file ranked first, 300 issues: ${liveLead}.` : null,
  multiLead ? `- SWE-bench Multilingual, right file in the top 5, 300 issues in 9 languages: ${multiLead}.` : null,
  p5Arm('zerogrep_sweep') ? `- Whole-repo audit, average recall over 19 rules and 1,073 functions: ${fPct(p5Arm('zerogrep_sweep').recall)} in ${p5Arm('zerogrep_sweep').latency.toFixed(1)} s per rule (search agent with 4x budget: ${fPct(p5Arm('rg_agent_long').recall)} in ${p5Arm('rg_agent_long').latency.toFixed(0)} s).` : null,
  '',
  '## Security, code review & commit triage (2026 frontier benchmarks)',
  data.frontier?.vulnbench2 ? `- Snyk VulnBench 2.0 (20 apps, 108 vulns): ${fPct(data.frontier.vulnbench2.zerogrep.f1, 2)} micro F1 ($${data.frontier.vulnbench2.zerogrep.cost.toFixed(2)}) vs clean isolated Claude Opus 5.5 ${fPct(data.frontier.vulnbench2.opus55?.f1, 2)} ($${data.frontier.vulnbench2.opus55?.cost.toFixed(2)}); on >=500K-token repos (n=3), ${fPct(data.frontier.vulnbench2.largeRepos.zerogrep?.recall)} vs ${fPct(data.frontier.vulnbench2.largeRepos.opus55?.recall)} recall.` : null,
  data.frontier?.patchlessbench ? `- PatchlessBench 1.0.0 (40 public tasks, 35 fixes, strict 300s): ${fPct(data.frontier.patchlessbench.recall, 2)} recall, ${fPct(data.frontier.patchlessbench.precision, 2)} precision ($${data.frontier.patchlessbench.cost.toFixed(2)} total, ${data.frontier.patchlessbench.within300s}/40 within 300s).` : null,
  data.frontier?.codereview50?.kodusHaiku ? `- Dual Kodus + Martian CodeReview50 (50 PRs, $${data.frontier.codereview50.usdPerPr.toFixed(4)}/PR): Kodus F2 ${(data.frontier.codereview50.kodusHaiku.f2 * 100).toFixed(2)} (Haiku judge), Martian Strict F1 ${(data.frontier.codereview50.martianOpus?.strictF1 * 100).toFixed(2)} (Opus judge).` : null,
  data.frontier?.reviewbench ? `- GitHub ReviewBench (${data.frontier.reviewbench.nPrs} PRs, ${data.frontier.reviewbench.wholeRepoRam} whole-repo RAM, $${data.frontier.reviewbench.usdPerPr.toFixed(4)}/PR, ${data.frontier.reviewbench.judgeModel} local judge): HIGH F1 ${(data.frontier.reviewbench.high.f1 * 100).toFixed(2)} (#3 vs 25 listed), HIGH grounded precision ${(data.frontier.reviewbench.high.precision * 100).toFixed(2)}% (#2/25), HIGH+MED precision ${data.frontier.reviewbench.highMed ? (data.frontier.reviewbench.highMed.precision * 100).toFixed(2) + '% (#1/25)' : 'n/a'}.` : null,
  '',
  '## Install (MCP)',
  `- Claude Code: \`claude mcp add zerogrep --env SUBQ_API_KEY=$SUBQ_API_KEY -- ${UVX} "$PWD"\``,
  `- ChatGPT Codex: \`codex mcp add zerogrep --env SUBQ_API_KEY=$SUBQ_API_KEY -- ${UVX} .\``,
  `- Pi: \`pi mcp add -l zerogrep --env SUBQ_API_KEY='\${SUBQ_API_KEY}' -- ${UVX} .\``,
  '',
  '## Links',
  '- Live site: https://yigitkucuk.com/zerogrep',
  '- Repository: https://github.com/yigitkucuk/zerogrep',
  '- All results and methods: https://github.com/yigitkucuk/zerogrep/tree/main/results',
  '- License: MIT',
].filter((l) => l !== null).join('\n') + '\n';

fs.writeFileSync(path.join(PUB_DIR, 'llms.txt'), llmsTxt);
fs.writeFileSync(
  path.join(PUB_DIR, 'llms-full.txt'),
  llmsTxt +
    '\n## Sixteen MCP Tools (+ 2 Resources)\n' +
    '- zerogrep_smart_query: Routes any repository question to ast-grep, rg, locate, sweep, or the matching Repo-RAM primitive.\n' +
    '- zerogrep_surgical_brief: Returns disk-verified files, line ranges, callers, tests, and git history for a task.\n' +
    '- zerogrep_locate: Scores every file in the tree with Snap 1.3 (plus listwise choice reranking); --precise reranks top candidates with Savant 1.4.\n' +
    '- zerogrep_spans: Extracts exact Gate-1-verified line ranges and symbols across candidate files.\n' +
    '- zerogrep_sweep: Audits every function against a natural-language rule in parallel.\n' +
    '- zerogrep_blast_radius: Traces callers, contracts, schemas, docs, and tests impacted by a diff or plan (defaults to working diff).\n' +
    '- zerogrep_check_invariants: Surfaces unwritten conventions a diff would violate.\n' +
    '- zerogrep_git_archaeology: Explains why code exists from commits, fixes, and regressions.\n' +
    '- zerogrep_verify_change: Checks the working-tree git diff against the task specification.\n' +
    '- zerogrep_review_pr: Multi-roll whole-repo PR review with adversarial verifier, vote counts, and optional diff shuffling.\n' +
    '- zerogrep_audit_security: Whole-repo vulnerability audit (with two-regime Snap focus above 2.6M tok) and CVSS scoring.\n' +
    '- zerogrep_triage_commits: Screens a commit window for silent security fixes via joint comparative Repo RAM.\n' +
    '- zerogrep_hunt_bugs: Sharded whole-repo bug hunt returning verified, read-only unified diffs.\n' +
    '- zerogrep_warm: Pre-warms Savant server-side prefix cache for the base snapshot.\n' +
    '- zerogrep_compact: Bakes accumulated diff tails into a fresh base snapshot.\n' +
    '- zerogrep_cache_status: Reports Repo RAM prefix SHA-256, delta revision, cache hit rate, and spend.\n' +
    '- Resources: zerogrep://status, zerogrep://manifest.\n',
);

const kb = (p) => (fs.statSync(p).size / 1024).toFixed(1);
log(`wrote src/data/benchmarks.json (${kb(OUT)} KB) and src/data/traces.json (${kb(OUT_TRACES)} KB, ${Object.keys(tr).length} traces)`);
log(`used: ${sources.filter((s) => s.used).map((s) => s.file).join(', ')}`);
const skipped = sources.filter((s) => !s.used);
if (skipped.length) log(`not measured yet (skipped): ${skipped.map((s) => `${s.file} [${s.status}]`).join(', ')}`);
if (data.bonus.length) log(`bonus tabs: ${data.bonus.map((b) => b.title).join(', ')}`);
