import { data } from '../data';
import type { RivalArm } from '../data';

/** One system on one public benchmark, from our own runs. */
export type OwnRun = { id: string; label: string; acc1: number; acc5: number; f1: number | null; cost: number; latency: number };
export type OwnMetric = 'acc1' | 'acc5' | 'f1';
export type OwnBenchmark = { full: OwnRun | null; snap: OwnRun | null; baselines: OwnRun[] };

const LABELS: Record<string, string> = {
  rg_agent: 'rg agent',
  structural_agent: 'ast-grep agent',
  rag_64k: 'Keyword RAG',
  repomap_agent: 'Repo map agent',
  lsp_agent: 'LSP agent',
};

type Scores = { acc1?: number; value?: number; acc5: number | null; f1?: number | null; cost: number | null; latency: number | null };
const run = (id: string, label: string, s: Scores | RivalArm | null | undefined): OwnRun | null =>
  s ? { id, label, acc1: ('value' in s ? s.value : s.acc1) ?? 0, acc5: s.acc5 ?? 0, f1: s.f1 ?? null, cost: s.cost ?? 0, latency: s.latency ?? 0 } : null;

const bonusRow = (bench: string, arm: string) => data.bonus.find((b) => b.id === bench)?.rows.find((r) => r.id === arm);

function build(bench: 'live' | 'multilingual' | 'pro', full: Scores | null | undefined, snap: Scores | null | undefined, bm25: Scores | null | undefined): OwnBenchmark {
  const rivals = data.rivals?.[bench] ?? {};
  return {
    full: run('zg', 'ZeroGrep', full ?? rivals.zerogrep_precise),
    snap: run('zg-snap', 'Snap only', snap),
    baselines: [
      ...Object.entries(LABELS).map(([id, label]) => run(id, label, rivals[id])),
      run('bm25', 'BM25', bm25),
    ].filter((r) => r !== null),
  };
}

export const ownRuns = {
  live: build('live', data.swebenchLive?.precise, data.swebenchLive?.locate, data.swebenchLive?.bm25),
  multilingual: build('multilingual', null, bonusRow('swe-multilingual', 'zerogrep_locate'), bonusRow('swe-multilingual', 'bm25')),
  pro: build('pro', bonusRow('swe-pro', 'zerogrep_precise'), bonusRow('swe-pro', 'zerogrep_locate'), bonusRow('swe-pro', 'bm25')),
};

/** ZeroGrep's main score and the best baseline, or null where a baseline ties or beats it. */
export function leadOver(b: OwnBenchmark, k: OwnMetric) {
  const ours = b.full ?? b.snap;
  const oursVal = ours?.[k];
  if (ours == null || oursVal == null) return null;
  const candidates = b.baselines.filter((r) => r[k] != null);
  const best = [...candidates].sort((x, y) => (y[k] ?? 0) - (x[k] ?? 0))[0];
  const bestVal = best?.[k];
  return best && bestVal != null && oursVal > bestVal ? { ours, best, oursVal, bestVal } : null;
}
