#!/usr/bin/env node
// Zero-dependency static build for ZeroGrep's website (web/src + web/public + web/data -> web/dist).
// - Assembles compact window.ZG_DATA from synced JSON (works without ../results on standalone Vercel deploys)
// - Bundles & safely minifies JS into content-hashed immutable bundles (app.<hash>.js, field.<hash>.js)
// - Minifies & inlines tokens.css + system.css directly into HTML (0 render-blocking CSS requests)
// - Pre-renders live semantic SSR markup (hero podium, install dock, benchmark tables) for 0.000 CLS and
//   non-JS AI search crawlers (replaced seamlessly when JS hydrates)
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const WEB = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const ROOT = path.resolve(WEB, '..');
const SRC = path.join(WEB, 'src');
const DATA = path.join(WEB, 'data');
const PUB = path.join(WEB, 'public');
const DIST = path.join(WEB, 'dist');

const readJson = (p) => JSON.parse(fs.readFileSync(p, 'utf8'));
const pick = (obj, keys) => {
  if (!obj || typeof obj !== 'object') return obj;
  const out = {};
  for (const k of keys) if (Object.prototype.hasOwnProperty.call(obj, k)) out[k] = obj[k];
  return out;
};
const esc = (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const hash8 = (s) => crypto.createHash('sha256').update(s).digest('hex').slice(0, 8);
const r4 = (x) => Math.round(x * 1e4) / 1e4;
const pct = (x, d = 1) => {
  const f = 10 ** d;
  return `${(Math.round(x * 100 * f + 1e-9) / f).toFixed(d)}%`;
};

// ---------- 1. Build compact ZG_DATA payload ----------
function buildPayload() {
  const b = readJson(path.join(SRC, 'data/benchmarks.json'));
  const t = readJson(path.join(SRC, 'data/traces.json'));
  const a = readJson(path.join(DATA, 'agent-runs.json'));
  const cbLb = readJson(path.join(DATA, 'contextbench-leaderboard.json'));
  const rbLbPath = path.join(DATA, 'reviewbench-leaderboard.json');
  const rbLb = fs.existsSync(rbLbPath) ? readJson(rbLbPath) : null;

  const slimB = {
    repoUrl: b.repoUrl,
    pillar1: {
      tiers: b.pillar1.tiers.map((x) => pick(x, ['key', 'tokens'])),
      edits: b.pillar1.edits.map((x) => pick(x, ['k', 'repo', 'description'])),
      turns: b.pillar1.turns.map((x) => ({
        k: x.k,
        naive: pick(x.naive, ['cache', 'ttft', 'cost', 'correct']),
        tail: pick(x.tail, ['cache', 'ttft', 'cost', 'correct', 'prompt']),
      })),
      summary: {
        naive: pick(b.pillar1.summary.naive, ['cache', 'ttft', 'cost', 'correct', 'n']),
        tail: pick(b.pillar1.summary.tail, ['cache', 'ttft', 'cost', 'correct', 'n']),
        costX: b.pillar1.summary.costX,
      },
    },
    pillar2: {
      arms: b.pillar2.arms.map((x) => pick(x, ['id', 'label', 'recall', 'recallCi', 'zeroKw', 'zeroKwCi', 'cost', 'latency'])),
      example: {
        pr: b.pillar2.example.pr,
        files: b.pillar2.example.files,
        runs: b.pillar2.example.runs.map((x) => pick(x, ['arm', 'found'])),
      },
    },
    pillar3: {
      tasks: b.pillar3.tasks.filter((x) => ['s02', 'h01', 'h06'].includes(x.id)).map((x) => pick(x, ['id', 'title'])),
    },
    pillar4: {
      arms: b.pillar4.arms.map((x) => pick(x, ['id', 'recall', 'recallCi', 'f1', 'latency', 'cost'])),
    },
    pillar5: {
      arms: b.pillar5.arms.map((x) => pick(x, ['id', 'f1', 'f1Ci', 'recall', 'latency', 'cost'])),
    },
    swebenchLite: {
      bm25: { funcEdit: pick(b.swebenchLite.bm25.funcEdit, ['acc1', 'acc5', 'cost', 'latency']) },
      locate: { funcEdit: pick(b.swebenchLite.locate.funcEdit, ['acc1', 'acc5', 'cost', 'latency']) },
      precise: { funcEdit: pick(b.swebenchLite.precise.funcEdit, ['acc1', 'acc5', 'cost', 'latency']) },
      published: {
        rows: b.swebenchLite.published.rows
          .filter((r) => ['FastCode', 'SweRankEmbed-Large + ', 'LocAgent', 'OpenHands'].some((p) => r.system.startsWith(p)))
          .map((r) => pick(r, ['system', 'acc1', 'acc5', 'cost', 'latency'])),
      },
    },
    swebenchLive: {
      bm25: pick(b.swebenchLive.bm25, ['acc1', 'acc5', 'f1', 'cost', 'latency']),
      locate: pick(b.swebenchLive.locate, ['acc1', 'acc5', 'f1', 'cost', 'latency']),
      precise: pick(b.swebenchLive.precise, ['acc1', 'acc5', 'f1', 'cost', 'latency']),
    },
    contextbench: {
      official: {
        cost: b.contextbench.official.cost,
        latency: b.contextbench.official.latency,
        line: pick(b.contextbench.official.line, ['f1']),
      },
      published: {
        live_leader: pick(b.contextbench.published.live_leader, ['short', 'line_f1_best']),
      },
    },
    locbench: {
      bm25: pick(b.locbench.bm25, ['allAcc5', 'allAcc10', 'cost', 'latency']),
      precise: pick(b.locbench.precise, ['allAcc5', 'allAcc10', 'cost', 'latency']),
      published: b.locbench.published.map((r) => pick(r, ['method', 'model', 'acc5', 'acc10'])),
    },
    router: {
      medianLatency: b.router.medianLatency,
      baselines: b.router.baselines.filter((x) => x.id === 'savant_llm').map((x) => pick(x, ['id', 'latency'])),
    },
    bonus: b.bonus
      .filter((x) => ['swe-pro', 'swe-multilingual'].includes(x.id))
      .map((x) => ({
        id: x.id,
        rows: x.rows.map((r) => pick(r, ['id', 'value', 'acc5', 'f1', 'cost', 'latency'])),
      })),
    rivals: b.rivals ?? {},
    frontier: b.frontier,
  };

  const replayTraces = {};
  for (const key of ['s02__A', 's02__C', 'h01__A', 'h01__C', 'h06__A', 'h06__C']) {
    if (t[key]) {
      replayTraces[key] = {
        maxTurn: t[key].maxTurn,
        final: pick(t[key].final, ['passed', 'pytest']),
        events: t[key].events.map((ev) => pick(ev, ['turn', 'tool', 'cat', 'call', 'cache'])),
      };
    }
  }

  const slimA = {
    agents: {
      claude: {
        baseline: pick(a.agents.claude.baseline, ['agentTokens', 'agentListCostUsd', 'subqCostUsd', 'wallSeconds', 'toolCalls']),
        withZeroGrep: pick(a.agents.claude.withZeroGrep, ['agentTokens', 'agentListCostUsd', 'subqCostUsd', 'wallSeconds', 'toolCalls']),
      },
    },
  };

  const slimCb = {
    systems: cbLb.systems.map((s) => pick(s, ['name', 'short', 'contextF1'])),
  };

  // Assemble ReviewBench from raw results if present, otherwise from synced benchmarks.json (for standalone Vercel deploys)
  let rbData = null;
  const rbResPath = path.join(ROOT, 'results/public_reviewbench.json');
  const mkSliceRaw = (m) => {
    const p = r4(m.grounded_precision * 100);
    const r = r4(m.grounded_recall * 100);
    const f1 = r4(m.grounded_f1 * 100);
    const f05 = p + r ? r4((1.25 * p * r) / (0.25 * p + r)) : 0;
    return { p, r, f1, f05, matchedTp: m.matched_tp, matched: m.matched, covered: m.golden_tp_covered, goldenTp: m.golden_tp };
  };
  const mkSliceSynced = (m) => {
    const p = r4(m.precision * 100);
    const r = r4(m.recall * 100);
    const f1 = r4(m.f1 * 100);
    const f05 = p + r ? r4((1.25 * p * r) / (0.25 * p + r)) : 0;
    return { p, r, f1, f05, matchedTp: m.matchedTp, matched: m.matched, covered: m.goldenCovered, goldenTp: m.golden };
  };

  if (rbLb && fs.existsSync(rbResPath)) {
    const rbRes = readJson(rbResPath);
    const rs = rbRes.summary;
    const rm = rs.metrics;
    const lats = (rbRes.runs ?? []).map((x) => x.latency_s).filter((v) => typeof v === 'number');
    rbData = {
      nPrs: rs.n_prs,
      nRepos: 187,
      wholeRepoRam: rs.whole_repo_ram_count,
      totalFindings: rs.total_findings,
      meanFindingsPerPr: rs.mean_findings_per_pr,
      totalCostUsd: Math.round(rs.total_cost_usd * 100) / 100,
      meanCostUsd: r4(rs.mean_cost_usd),
      meanLatencyS: lats.length ? Math.round((lats.reduce((x, y) => x + y, 0) / lats.length) * 10) / 10 : null,
      judgeModel: rs.judge_model,
      strictPrecision: Math.round(rm.strict_precision * 10000) / 100,
      strictF1: Math.round(rm.strict_f1 * 10000) / 100,
      zerogrep: {
        high: mkSliceRaw(rm.by_severity.high),
        hm: mkSliceRaw(rm.by_severity.high_medium),
        med: mkSliceRaw(rm.by_severity.medium),
        all: mkSliceRaw(rm),
      },
      source: rbLb.source,
      fetchedAt: rbLb.fetchedAt,
      totalPublishedConfigs: rbLb.totalPublishedConfigs,
      ranksAll25: rbLb.ranksAll25,
      entries: rbLb.entries,
    };
  } else if (rbLb && b.frontier?.reviewbench?.med) {
    const rf = b.frontier.reviewbench;
    rbData = {
      nPrs: rf.nPrs,
      nRepos: rf.nRepos ?? 187,
      wholeRepoRam: rf.wholeRepoRam,
      totalFindings: rf.totalFindings,
      meanFindingsPerPr: rf.meanFindingsPerPr,
      totalCostUsd: Math.round(rf.totalCost * 100) / 100,
      meanCostUsd: r4(rf.usdPerPr),
      meanLatencyS: rf.meanLatencyS,
      judgeModel: rf.judgeModel,
      strictPrecision: Math.round(rf.strictPrecision * 10000) / 100,
      strictF1: Math.round(rf.strictF1 * 10000) / 100,
      zerogrep: {
        high: mkSliceSynced(rf.high),
        hm: mkSliceSynced(rf.highMed),
        med: mkSliceSynced(rf.med),
        all: mkSliceSynced(rf.all),
      },
      source: rbLb.source,
      fetchedAt: rbLb.fetchedAt,
      totalPublishedConfigs: rbLb.totalPublishedConfigs,
      ranksAll25: rbLb.ranksAll25,
      entries: rbLb.entries,
    };
  }

  return {
    benchmarks: slimB,
    traces: replayTraces,
    agentRuns: slimA,
    contextbenchLeaderboard: slimCb,
    reviewbench: rbData,
  };
}

// ---------- 2. Safe CSS minifier (preserves strings & calc() +/- spaces) ----------
function minifyCss(src) {
  let out = '';
  let i = 0;
  const n = src.length;
  let inStr = null;
  let pendingSpace = false;
  while (i < n) {
    const ch = src[i];
    if (inStr) {
      out += ch;
      if (ch === '\\' && i + 1 < n) out += src[++i];
      else if (ch === inStr) inStr = null;
      i++;
      continue;
    }
    if (ch === '/' && src[i + 1] === '*') {
      const end = src.indexOf('*/', i + 2);
      i = end === -1 ? n : end + 2;
      continue;
    }
    if (ch === '"' || ch === "'") {
      if (pendingSpace) { out += ' '; pendingSpace = false; }
      inStr = ch;
      out += ch;
      i++;
      continue;
    }
    if (/\s/.test(ch)) {
      pendingSpace = true;
      i++;
      continue;
    }
    if ('{}:;,>~'.includes(ch)) {
      // Remove trailing space before punctuation and drop redundant semicolon before '}'
      if (ch === '}' && out.endsWith(';')) out = out.slice(0, -1);
      // Preserve space before ':' when it starts a pseudo-class after a tag/class/bracket (e.g. `a :hover`)
      // Note: CSS property declarations never have whitespace between property name and ':'
      if (ch === ':' && pendingSpace && /[a-zA-Z0-9_\])*-]$/.test(out)) out += ' ';
      out += ch;
      pendingSpace = false;
      i++;
      continue;
    }
    if (pendingSpace && out.length > 0 && !'{}:;,>~('.includes(out[out.length - 1]) && ch !== ')') {
      out += ' ';
    }
    pendingSpace = false;
    out += ch;
    i++;
  }
  return out.trim();
}

// ---------- 3. Safe JS minifier (lex-aware comment, whitespace & indentation stripper) ----------
const REGEX_PREV_KW = new Set(['return', 'case', 'delete', 'void', 'typeof', 'yield', 'throw', 'in', 'instanceof', 'of', 'new', 'do', 'else', 'await']);
const isIdentChar = (c) => /[a-zA-Z0-9_$]/.test(c);

function minifyJs(src) {
  let out = '';
  let i = 0;
  const n = src.length;
  let lastSig = ''; // last non-ws/comment token char or identifier
  let pendingSpace = false;
  let pendingNewline = false;
  // Track template literal brace nesting
  const tplStack = [];

  const canBeRegex = () => {
    if (!lastSig) return true;
    if (REGEX_PREV_KW.has(lastSig)) return true;
    if (lastSig === '++' || lastSig === '--') return true;
    if (lastSig.length === 1 && '([{:;,=!?&|+-*%^~<>'.includes(lastSig)) return true;
    return false;
  };

  const flushSpace = (nextCh) => {
    if (pendingNewline) {
      // Keep newline to preserve ASI safely whenever out doesn't end with an explicit continuation/terminator
      const prev = out[out.length - 1] || '';
      const prev2 = out.slice(-2);
      const safeDrop =
        !prev ||
        '{;,(?:=['.includes(prev) ||
        prev2 === '&&' || prev2 === '||' || prev2 === '=>' || prev2 === '??' ||
        '},;)]'.includes(nextCh);
      if (!safeDrop) {
        out += '\n';
      }
      pendingNewline = false;
      pendingSpace = false;
      return;
    }
    if (!pendingSpace) return;
    pendingSpace = false;
    const prev = out[out.length - 1] || '';
    if (!prev) return;
    if (
      (isIdentChar(prev) && isIdentChar(nextCh)) ||
      (prev === '+' && nextCh === '+') ||
      (prev === '-' && nextCh === '-') ||
      (prev === '/' && nextCh === '/') ||
      (prev === '/' && nextCh === '*') ||
      (prev === '<' && nextCh === '!') ||
      (prev === '-' && nextCh === '-')
    ) {
      out += ' ';
    }
  };

  const readTemplateChunk = () => {
    let chunk = '';
    while (i < n) {
      const ch = src[i];
      chunk += ch;
      if (ch === '\\' && i + 1 < n) {
        chunk += src[++i];
        i++;
      } else if (ch === '`') {
        i++;
        lastSig = '`';
        break;
      } else if (ch === '$' && src[i + 1] === '{') {
        chunk += src[++i];
        i++;
        tplStack.push(0);
        lastSig = '{';
        break;
      } else {
        i++;
      }
    }
    // Strip pure indentation between HTML tags inside template chunks (skip if <pre> or <code>)
    if (!/<(pre|code)\b/i.test(chunk) && chunk.includes('>\n')) {
      chunk = chunk.replace(/>\r?\n[ \t]+</g, '><').replace(/>\r?\n[ \t]+/g, '> ');
    }
    out += chunk;
  };

  while (i < n) {
    const ch = src[i];

    // Whitespace
    if (ch === ' ' || ch === '\t' || ch === '\r' || ch === '\f' || ch === '\v') {
      pendingSpace = true;
      i++;
      continue;
    }
    if (ch === '\n') {
      pendingNewline = true;
      i++;
      continue;
    }

    // Line comment
    if (ch === '/' && src[i + 1] === '/') {
      const end = src.indexOf('\n', i + 2);
      if (end === -1) break;
      pendingNewline = true;
      i = end + 1;
      continue;
    }

    // Block comment
    if (ch === '/' && src[i + 1] === '*') {
      const end = src.indexOf('*/', i + 2);
      if (end === -1) break;
      if (src.slice(i + 2, end).includes('\n')) pendingNewline = true;
      else pendingSpace = true;
      i = end + 2;
      continue;
    }

    // Strings
    if (ch === '"' || ch === "'") {
      flushSpace(ch);
      const quote = ch;
      out += ch;
      i++;
      while (i < n) {
        const c = src[i];
        out += c;
        if (c === '\\' && i + 1 < n) out += src[++i];
        else if (c === quote) { i++; break; }
        i++;
      }
      lastSig = quote;
      continue;
    }

    // Template literal
    if (ch === '`') {
      flushSpace(ch);
      out += ch;
      i++;
      readTemplateChunk();
      continue;
    }

    // Regex literal
    if (ch === '/' && canBeRegex()) {
      flushSpace(ch);
      out += ch;
      i++;
      let inClass = false;
      while (i < n) {
        const c = src[i];
        out += c;
        if (c === '\\' && i + 1 < n) {
          out += src[++i];
        } else if (c === '[') {
          inClass = true;
        } else if (c === ']') {
          inClass = false;
        } else if (c === '/' && !inClass) {
          i++;
          while (i < n && /[a-zA-Z]/.test(src[i])) out += src[i++];
          break;
        }
        i++;
      }
      lastSig = 'regex';
      continue;
    }

    // Closing brace ending a template interpolation
    if (ch === '}' && tplStack.length > 0) {
      if (tplStack[tplStack.length - 1] === 0) {
        tplStack.pop();
        pendingSpace = false;
        pendingNewline = false;
        out += '}';
        i++;
        readTemplateChunk();
        continue;
      }
      tplStack[tplStack.length - 1]--;
    } else if (ch === '{' && tplStack.length > 0) {
      tplStack[tplStack.length - 1]++;
    }

    // Identifiers / numbers
    if (isIdentChar(ch)) {
      flushSpace(ch);
      let j = i;
      while (j < n && isIdentChar(src[j])) j++;
      const tok = src.slice(i, j);
      out += tok;
      lastSig = tok;
      i = j;
      continue;
    }

    // Two-char ++ / -- for regex disambiguation
    if ((ch === '+' && src[i + 1] === '+') || (ch === '-' && src[i + 1] === '-')) {
      flushSpace(ch);
      out += ch + ch;
      lastSig = ch + ch;
      i += 2;
      continue;
    }

    flushSpace(ch);
    out += ch;
    lastSig = ch;
    i++;
  }

  return out.trim();
}

// ---------- 4. Progressive-enhancement SSR snippets (0 CLS + non-JS AI crawlable) ----------
function renderSsr(payload) {
  const b = payload.benchmarks;
  const rb = payload.reviewbench;
  const vb = b.frontier?.vulnbench2;
  const cr = b.frontier?.codereview50;
  const pb = b.frontier?.patchlessbench;
  const lite = b.swebenchLite;
  const lb = b.locbench;
  const cb = b.contextbench;
  const p1 = b.pillar1;
  const p5 = b.pillar5;
  const pad = (sz) => `<svg width="${sz}" height="${sz}" viewBox="0 0 ${sz} ${sz}" aria-hidden="true"></svg>`;

  // Exact hero podium markup (matches app.js renderHeroLedger height sub-pixel for sub-pixel)
  const cards = [
    { href: '#reviewbench', bench: 'GitHub ReviewBench', tip: 'ReviewBench', hasLogo: true, val: rb ? `${rb.zerogrep.high.f05.toFixed(1)}%` : '90.0%', note: rb ? `High F₀.₅ · $${rb.meanCostUsd.toFixed(2)}/PR` : 'High F₀.₅ · $0.25/PR', r2: 'OhMyBug', r2Val: '88.2%' },
    { href: '#frontier', bench: 'VulnBench 2.0', tip: 'VulnBench 2.0', hasLogo: true, val: vb ? pct(vb.zerogrep.f1) : '87.4%', note: vb ? `Micro F1 · $${vb.zerogrep.cost.toFixed(2)}` : 'Micro F1 · $1.11', r2: 'Claude Opus 5.5', r2Val: vb?.opus55 ? pct(vb.opus55.f1) : '84.6%' },
    { href: '#pareto-plot-root', bench: 'CodeReview50', tip: 'CodeReview50', hasLogo: true, val: cr?.kodusHaiku ? pct(cr.kodusHaiku.recall) : '59.6%', note: cr ? `Recall · $${cr.usdPerPr.toFixed(3)}/PR` : 'Recall · $0.059/PR', r2: 'GPT-6.3 Astra', r2Val: cr?.kodusRef?.[0] ? `${cr.kodusRef[0].recall.toFixed(1)}%` : '58.8%' },
    { href: '#frontier-more-root', bench: 'PatchlessBench', tip: 'PatchlessBench', hasLogo: false, val: pb ? pct(pb.precision) : '63.2%', note: 'Precision · 40 eps', r2: 'GPT-6.2 Astra', r2Val: '57.6%' },
  ];
  const strip = [
    { href: '#benchmarks', rank: '#1', lbl: 'SWE-bench Lite', val: pct(lite.precise.funcEdit.acc1) },
    { href: '#benchmarks', rank: '#1', lbl: 'Loc-Bench V1', val: `${(lb.precise.allAcc10 * 100).toFixed(1)}%` },
    { href: '#benchmarks', rank: '#1', lbl: 'ContextBench', val: (cb.official.line.f1 * 100).toFixed(1) },
    { href: '#cache', rank: '', lbl: 'Prefix cache', val: `${p1.summary.tail.cache.toFixed(2)}%` },
  ];
  const heroLedger = `<div class="ledger-podium-grid" data-ssr="1">${cards.map((c, i) => `<a class="ledger-card" href="${c.href}"><div class="ledger-card-top"><span class="ledger-bench">${c.hasLogo ? `<span class="ledger-bench-logo" data-ssr-blogo="${i}">${pad(13)}</span>` : ''}<span data-bench-tip="${esc(c.tip)}">${esc(c.bench)}</span></span><span class="ledger-badge-num">#1</span></div><div class="ledger-metric-row"><span class="ledger-value ledger-value-accent">${esc(c.val)}</span><span class="ledger-metric-note">${esc(c.note)}</span></div><div class="ledger-runner"><span class="ledger-runner-rank">#2</span><span class="ledger-runner-logo" data-ssr-rlogo="${i}">${pad(12)}</span><span>${esc(c.r2)}</span><span class="ledger-runner-val">${esc(c.r2Val)}</span></div></a>`).join('')}</div><div class="ledger-strip">${strip.map((s) => `<a class="ledger-strip-item" href="${s.href}"><span class="ledger-strip-left">${s.rank ? `<span class="ledger-strip-rank">${esc(s.rank)}</span>` : ''}<span class="ledger-strip-lbl" data-bench-tip="${esc(s.lbl)}">${esc(s.lbl)}</span></span><span class="ledger-strip-val">${esc(s.val)}</span></a>`).join('')}</div>`;

  // Exact install dock markup: Claude Code visible (matches hydrated height -> 0 CLS),
  // plus remaining 4 harnesses as standard hidden role="tabpanel" nodes so non-JS crawlers
  // and coding agents reading raw HTML see all 5 copy-pasteable install snippets & Cursor deeplink.
  const gitSrc = 'git+https://github.com/yigitkucuk/zerogrep';
  const cursorCfg = {
    command: 'uvx',
    args: ['--from', gitSrc, 'zerogrep', 'serve-mcp', '--root', '${workspaceFolder}'],
    env: { SUBQ_API_KEY: '${env:SUBQ_API_KEY}' },
  };
  const cursorHref = `cursor://anysphere.cursor-deeplink/mcp/install?name=zerogrep&config=${encodeURIComponent(Buffer.from(JSON.stringify(cursorCfg)).toString('base64'))}`;
  const harnesses = [
    {
      id: 'claude',
      label: 'Claude Code',
      short: 'Claude',
      note: 'Run from your repository root.',
      cmd: `claude mcp add zerogrep \\\n  --env SUBQ_API_KEY=$SUBQ_API_KEY \\\n  -- uvx --from ${gitSrc} \\\n  zerogrep serve-mcp --root "$PWD"`,
    },
    {
      id: 'chatgpt',
      label: 'OpenAI Codex',
      short: 'Codex',
      note: 'Writes to ~/.codex/config.toml.',
      cmd: `codex mcp add zerogrep \\\n  --env SUBQ_API_KEY=$SUBQ_API_KEY \\\n  -- uvx --from ${gitSrc} \\\n  zerogrep serve-mcp --root .`,
    },
    {
      id: 'pi',
      label: 'Pi',
      short: 'Pi',
      note: 'Writes .pi/mcp.json. Drop -l for ~/.pi/agent/mcp.json.',
      cmd: `pi mcp add -l zerogrep \\\n  --env SUBQ_API_KEY='\${SUBQ_API_KEY}' \\\n  -- uvx --from ${gitSrc} \\\n  zerogrep serve-mcp --root .`,
    },
    {
      id: 'cursor',
      label: 'Cursor',
      short: 'Cursor',
      file: '.cursor/mcp.json',
      deepLink: cursorHref,
      cmd: JSON.stringify({ mcpServers: { zerogrep: cursorCfg } }, null, 2),
    },
    {
      id: 'opencode',
      label: 'OpenCode',
      short: 'OpenCode',
      file: 'opencode.json',
      cmd: JSON.stringify({
        $schema: 'https://opencode.ai/config.json',
        mcp: {
          zerogrep: {
            type: 'local',
            command: ['uvx', '--from', gitSrc, 'zerogrep', 'serve-mcp', '--root', '.'],
            environment: { SUBQ_API_KEY: '{env:SUBQ_API_KEY}' },
            enabled: true,
          },
        },
      }, null, 2),
    },
  ];
  const installPanels = harnesses.map((h, i) => {
    const pid = i === 0 ? 'agent-install-panel' : `agent-install-panel-${h.id}`;
    const hiddenAttr = i === 0 ? '' : ' hidden';
    const meta = h.file ? `<div class="code-meta-bar"><div class="code-meta-bar-left">${h.deepLink ? `<a class="btn-solid" href="${esc(h.deepLink)}"><span>Add to Cursor</span></a>` : ''}<span>${h.deepLink ? 'or add to ' : 'Add to '}<code class="inline-code">${esc(h.file)}</code></span></div></div>` : '';
    const copy = h.file ? '' : `<button type="button" class="copy-btn" aria-label="Copy ${esc(h.label)} install command"><span class="copy-btn-icons" aria-hidden="true">${pad(14)}</span><span class="copy-btn-label">Copy</span></button>`;
    const note = h.note ? `<div class="code-panel-note" style="margin-block-start:0.625rem;">${esc(h.note)}</div>` : '';
    return `<div class="code-frame-body" id="${pid}" role="tabpanel" aria-labelledby="agent-tab-${h.id}"${hiddenAttr}><div>${meta}<div class="code-frame-row"><pre class="code-pre"><code>${esc(h.cmd)}</code></pre>${copy}</div>${note}</div></div>`;
  }).join('');
  const installDock = `<div class="code-frame-head"><div class="tab-strip" id="install-tabs"><div class="tab-list" role="tablist" aria-label="Coding agent">${harnesses.map((h, i) => `<button type="button" class="tab-btn tab-btn-agent" role="tab" id="agent-tab-${h.id}" aria-controls="${i === 0 ? 'agent-install-panel' : `agent-install-panel-${h.id}`}" aria-selected="${i === 0 ? 'true' : 'false'}" tabindex="${i === 0 ? '0' : '-1'}" data-value="${h.id}" aria-label="${esc(h.label)}">${pad(14)}<span>${esc(h.short)}</span></button>`).join('')}</div></div><span class="code-frame-label code-frame-label-hide-sm" aria-hidden="true">stdio mcp</span></div>${installPanels}`;

  // Concise semantic SSR tables below the fold (replaced by interactive charts when JS hydrates)
  const frontierTable = `<div class="table-scroll ssr-only-fallback"><table class="booktabs"><thead><tr><th>Benchmark</th><th>ZeroGrep</th><th>Runner-up / Baseline</th><th>Cost</th></tr></thead><tbody><tr><td>Snyk VulnBench 2.0 (20 apps, 108 vulns)</td><td>${pct(vb.zerogrep.f1)} micro F1 (97/108 recall)</td><td>Claude Opus 5.5 isolated: ${pct(vb.opus55.f1)} (93/108)</td><td>$${vb.zerogrep.cost.toFixed(2)} vs $${vb.opus55.cost.toFixed(2)}</td></tr><tr><td>CodeReview50 (50 PRs, Kodus judge)</td><td>${pct(cr.kodusHaiku.recall)} recall, ${(cr.kodusHaiku.f2 * 100).toFixed(1)} F2, ${pct(cr.kodusHaiku.precision)} precision</td><td>GPT-6.3 Astra: 58.8% recall, 61.3 F2</td><td>$${cr.usdPerPr.toFixed(3)}/PR vs $4.208/PR</td></tr><tr><td>PatchlessBench 1.0.0 (40 public tasks)</td><td>${pct(pb.precision)} precision, ${pct(pb.recall)} recall</td><td>GPT-6.2 Astra: 57.6% precision, 54.3% recall</td><td>$${pb.cost.toFixed(2)} total</td></tr></tbody></table></div>`;

  let reviewbenchTable = '';
  if (rb) {
    const rows = [
      { name: 'ZeroGrep ($0.25/PR, single local run)', f05: rb.zerogrep.high.f05, p: rb.zerogrep.high.p, f1: rb.zerogrep.high.f1, r: rb.zerogrep.high.r, hmp: rb.zerogrep.hm.p },
      ...rb.entries.map((e) => ({ name: e.sub ? `${e.label} (${e.sub})` : e.label, f05: e.high.f05, p: e.high.p, f1: e.high.f1, r: e.high.r, hmp: e.hm.p })),
    ].sort((x, y) => y.f05 - x.f05);
    reviewbenchTable = `<div class="table-scroll ssr-only-fallback"><table class="booktabs"><thead><tr><th>System</th><th>High F0.5</th><th>High Precision</th><th>High F1</th><th>High Recall</th><th>High+Med Precision</th></tr></thead><tbody>${rows.map((r) => `<tr><td>${esc(r.name)}</td><td>${r.f05.toFixed(1)}%</td><td>${r.p.toFixed(1)}%</td><td>${r.f1.toFixed(1)}%</td><td>${r.r.toFixed(1)}%</td><td>${r.hmp.toFixed(1)}%</td></tr>`).join('')}</tbody></table></div>`;
  }

  const p5Confirm = p5.arms.find((x) => x.id === 'zerogrep_sweep_confirm');
  const p5Snap = p5.arms.find((x) => x.id === 'zerogrep_sweep');
  const mlPrecise = b.rivals?.multilingual?.zerogrep_precise;
  const mlLocate = b.bonus.find((x) => x.id === 'swe-multilingual')?.rows?.find((r) => r.id === 'zerogrep_locate');
  const locTable = `<div class="table-scroll ssr-only-fallback"><table class="booktabs"><thead><tr><th>Benchmark</th><th>Metric</th><th>ZeroGrep</th><th>Comparison</th></tr></thead><tbody><tr><td>SWE-bench Lite (274 issues)</td><td>Acc@1 / Acc@5</td><td>${pct(lite.precise.funcEdit.acc1)} / ${pct(lite.precise.funcEdit.acc5)}</td><td>FastCode 86.1% Acc@1</td></tr><tr><td>Loc-Bench V1 (560 tasks)</td><td>Acc@10 (all gold files)</td><td>${pct(lb.precise.allAcc10)}</td><td>SweRankLLM-Large 89.8%</td></tr><tr><td>ContextBench (500 tasks)</td><td>Official Line F1</td><td>${(cb.official.line.f1 * 100).toFixed(1)}</td><td>JiuwenSwarm 38.9</td></tr><tr><td>SWE-bench-Live (300 issues)</td><td>Acc@1 / Acc@5</td><td>${pct(b.swebenchLive.precise.acc1)} / ${pct(b.swebenchLive.precise.acc5)}</td><td>LSP agent 86.0% Acc@1</td></tr>${mlPrecise && mlLocate ? `<tr><td>SWE-bench Multilingual (300 issues, 9 langs)</td><td>Acc@1 / Acc@5</td><td>${pct(mlPrecise.acc1)} / ${pct(mlPrecise.acc5)} (Snap locate: ${pct(mlLocate.acc5)} Acc@5)</td><td>ripgrep agent 89.0% / 97.7%</td></tr>` : ''}${p5Confirm && p5Snap ? `<tr><td>Whole-repo audit (19 rules, 1,073 functions)</td><td>Macro F1 / Recall</td><td>${(p5Confirm.f1 * 100).toFixed(1)} F1 (${pct(p5Snap.recall)} Snap recall in ${p5Snap.latency.toFixed(1)} s)</td><td>ripgrep agent 4x: 53.2 F1 (324 s)</td></tr>` : ''}</tbody></table></div>`;

  let opusAbTable = '';
  const ab = b.frontier?.opus55Ab;
  if (ab?.cohorts) {
    const fmtM = (n) => (n >= 1e6 ? `${(n / 1e6).toFixed(2)}M` : `${Math.round(n / 1e3)}K`);
    opusAbTable = `<div class="table-scroll ssr-only-fallback"><table class="booktabs"><thead><tr><th>Cohort</th><th>Tokens</th><th>Total cost</th><th>Tools</th><th>Quality (base → +ZG)</th></tr></thead><tbody>${ab.cohorts.map((c) => `<tr><td>${esc(c.label)} (n=${c.n})</td><td>${fmtM(c.bt)} → ${fmtM(c.zt)}</td><td>$${c.bc.toFixed(2)} → $${c.zc.toFixed(2)}</td><td>${c.btl} → ${c.ztl}</td><td>${esc(c.baseQual)} → ${esc(c.zgQual)}</td></tr>`).join('')}</tbody></table></div>`;
  }

  return { heroLedger, installDock, frontierTable, reviewbenchTable, locTable, opusAbTable };
}

function copyDir(from, to) {
  fs.mkdirSync(to, { recursive: true });
  for (const entry of fs.readdirSync(from, { withFileTypes: true })) {
    const s = path.join(from, entry.name);
    const d = path.join(to, entry.name);
    if (entry.isDirectory()) copyDir(s, d);
    else fs.copyFileSync(s, d);
  }
}

function stripHtmlWhitespace(html) {
  // Strip HTML comments (outside script/style/pre) and collapse indentation safely
  const kept = [];
  const masked = html.replace(/<(script|style|pre)\b[^>]*>[\s\S]*?<\/\1>/gi, (m) => {
    kept.push(m);
    return `\u0000BLOCK_${kept.length - 1}\u0000`;
  });
  const compact = masked
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/\n[ \t]+/g, '\n')
    .replace(/>\n+</g, '><')
    .trim();
  return compact.replace(/\u0000BLOCK_(\d+)\u0000/g, (_, idx) => kept[Number(idx)]);
}

// ---------- 5. Execute build ----------
const t0 = Date.now();
fs.rmSync(DIST, { recursive: true, force: true });
fs.mkdirSync(DIST, { recursive: true });

// Copy public/ -> dist/
if (fs.existsSync(PUB)) copyDir(PUB, DIST);

// Copy DESIGN.md & compatibility copies (old Astro root icons + redesign/assets/llms*.txt)
if (fs.existsSync(path.join(SRC, 'DESIGN.md'))) {
  fs.copyFileSync(path.join(SRC, 'DESIGN.md'), path.join(DIST, 'DESIGN.md'));
}
fs.mkdirSync(path.join(DIST, 'assets'), { recursive: true });
for (const f of ['llms.txt', 'llms-full.txt']) {
  const srcF = path.join(PUB, f);
  if (fs.existsSync(srcF)) fs.copyFileSync(srcF, path.join(DIST, 'assets', f));
}
for (const f of ['favicon.svg', 'favicon.png', 'apple-touch-icon.png']) {
  const srcF = path.join(PUB, 'assets', f);
  if (fs.existsSync(srcF)) fs.copyFileSync(srcF, path.join(DIST, f));
}

// CSS bundle (minified & inlined)
const rawCss = fs.readFileSync(path.join(SRC, 'tokens.css'), 'utf8') + '\n' + fs.readFileSync(path.join(SRC, 'system.css'), 'utf8');
const minCss = minifyCss(rawCss);

// JS bundles (content-hashed, syntax-verified)
const payload = buildPayload();
const dataJs = `window.ZG_DATA=${JSON.stringify(payload)};`;
const vendorsMin = minifyJs(fs.readFileSync(path.join(SRC, 'vendors.js'), 'utf8'));
const chartsMin = minifyJs(fs.readFileSync(path.join(SRC, 'charts.js'), 'utf8'));
const fieldMin = minifyJs(fs.readFileSync(path.join(SRC, 'field.js'), 'utf8'));
const appMin = minifyJs(fs.readFileSync(path.join(SRC, 'app.js'), 'utf8'));

const mainBundle = [dataJs, vendorsMin, chartsMin, fieldMin, appMin].join('\n;\n') + '\n';
const fieldBundle = fieldMin + '\n';

// Syntax check both generated bundles
new vm.Script(mainBundle, { filename: 'app.bundle.js' });
new vm.Script(fieldBundle, { filename: 'field.bundle.js' });

const mainFile = `app.${hash8(mainBundle)}.js`;
const fieldFile = `field.${hash8(fieldBundle)}.js`;
fs.writeFileSync(path.join(DIST, mainFile), mainBundle);
fs.writeFileSync(path.join(DIST, fieldFile), fieldBundle);

// Build index.html
const ssr = renderSsr(payload);
let indexHtml = fs.readFileSync(path.join(SRC, 'index.html'), 'utf8');
indexHtml = indexHtml
  .replace(/<!-- ZG:STYLES -->[\s\S]*?<!-- \/ZG:STYLES -->/, () => `<style>${minCss}</style>`)
  .replace(/<!-- ZG:SCRIPTS -->[\s\S]*?<!-- \/ZG:SCRIPTS -->/, () => `<script src="./${mainFile}" defer></script>`)
  .replace('<!-- ZG:SSR:HERO_LEDGER -->', () => ssr.heroLedger)
  .replace('<!-- ZG:SSR:INSTALL_DOCK -->', () => ssr.installDock)
  .replace('<!-- ZG:SSR:FRONTIER -->', () => ssr.frontierTable)
  .replace('<!-- ZG:SSR:REVIEWBENCH -->', () => ssr.reviewbenchTable)
  .replace('<!-- ZG:SSR:LOC -->', () => ssr.locTable)
  .replace('<!-- ZG:SSR:OPUS_AB -->', () => ssr.opusAbTable);
indexHtml = stripHtmlWhitespace(indexHtml) + '\n';
fs.writeFileSync(path.join(DIST, 'index.html'), indexHtml);

// Build system.html
let sysHtml = fs.readFileSync(path.join(SRC, 'system.html'), 'utf8');
sysHtml = sysHtml
  .replace(/<!-- ZG:STYLES -->[\s\S]*?<!-- \/ZG:STYLES -->/, () => `<style>${minCss}</style>`)
  .replace(/<!-- ZG:SCRIPTS -->[\s\S]*?<!-- \/ZG:SCRIPTS -->/, () => `<script src="./${fieldFile}" defer></script>`);
sysHtml = stripHtmlWhitespace(sysHtml) + '\n';
fs.writeFileSync(path.join(DIST, 'system.html'), sysHtml);

const kb = (n) => `${(n / 1024).toFixed(1)} KB`;
console.log(`[build] dist/ ready in ${Date.now() - t0} ms`);
console.log(`[build] index.html: ${kb(Buffer.byteLength(indexHtml))} (includes ${kb(Buffer.byteLength(minCss))} inlined CSS + SSR)`);
console.log(`[build] ${mainFile}: ${kb(Buffer.byteLength(mainBundle))} (data ${kb(Buffer.byteLength(dataJs))} + vendors/charts/field/app)`);
console.log(`[build] ${fieldFile}: ${kb(Buffer.byteLength(fieldBundle))}`);
