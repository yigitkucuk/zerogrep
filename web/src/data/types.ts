// Shape of src/data/benchmarks.json, written by scripts/sync-results.mjs.
// Every section is nullable: a results file that is missing or not yet `measured` syncs as null.

type CI = [number, number] | null;
type Repo = { name: string; ref: string };

export type Turn = { cache: number; ttft: number; cost: number; correct: boolean; prompt: number; cached: number; sha: string };
export type Pillar1 = {
  generatedAt: string;
  model: string;
  repos: Repo[];
  baseTokens: number;
  baseSha: string;
  tiers: { key: string; units: number; tokens: number }[];
  edits: { k: number; repo: string; files: string[]; description: string }[];
  turns: { k: number; naive: Turn; tail: Turn }[];
  summary: {
    naive: { cache: number; ttft: number; total: number; cost: number; correct: number; n: number };
    tail: { cache: number; ttft: number; total: number; cost: number; correct: number; n: number };
    costX: number;
    prefixStable: boolean;
  };
};

export type P2Arm = {
  id: string; label: string; recall: number; recallCi: CI; fullSet: number; zeroKw: number; zeroKwCi: CI; zeroKwN: number | null;
  citation: number; citationCi: CI; cached: number; latency: number; cost: number; unverified: number | null; n: number; controls: number;
};
export type P2Example = {
  id: string; pr: number | null; request: string;
  files: { file: string; nameHint: boolean }[];
  runs: { arm: string; found: string[]; promptTokens: number }[];
};
export type Pillar2 = { generatedAt: string; model: string; repos: Repo[]; arms: P2Arm[]; example: P2Example | null };

export type P3Arm = {
  id: string; label: string; n: number; pass: number; passCi: CI; passed: number; reads: number; readsCi: CI; bookkeeping: number;
  turns: number; wall: number; setup: number; cached: number | null; warmCost: number; coldCost: number; sonnet: number;
  sonnetCold: number; unverified: number | null;
};
export type P3Run = { passed: boolean; reads: number; tools: number; turns: number; bookkeeping: number; wall: number; setup: number; cached: number | null };
export type P3Task = { id: string; kind: string; title: string; A: P3Run | null; C: P3Run | null };
export type Pillar3 = { generatedAt: string; executor: string; arms: P3Arm[]; reduction: Record<string, number>; tasks: P3Task[] };

export type P4Arm = { id: string; label: string; recall: number; recallCi: CI; f1: number; f1Ci: CI; precision: number; allFound: number; latency: number; cost: number; n: number };
export type Pillar4 = { generatedAt: string; repos: Repo[]; arms: P4Arm[] };

export type P5Arm = {
  id: string; label: string; f1: number; f1Ci: CI; pooledF1: number; precision: number; recall: number; rules90: number;
  latency: number; cost: number; toolCalls: number | null; judged: number | null; n: number;
};
export type Pillar5 = { generatedAt: string; repo: Repo | null; files: number; functions: number; ruff: string; arms: P5Arm[] };

export type Acc = { n: number; acc1: number; acc3: number; acc5: number; acc10: number; mrr: number; latency: number; cost: number };
export type LiteArm = { all: Acc; funcEdit: Acc } | null;
export type PublishedLite = { system: string; short: string; model: string; acc1: number; acc3: number | null; acc5: number | null; cost?: number; cost_source?: string };
export type SwebenchLite = {
  generatedAt: string; repos: number; bm25: LiteArm; locate: LiteArm; routed: LiteArm; routedToLocate: number | null; precise: LiteArm;
  preciseFellBack: number | null; published: { source: string; metric: string; rows: PublishedLite[]; caveats: string[] };
};

export type LiveArm = { n: number; acc1: number; acc5: number; mrr: number; recall: number; precision: number; f1: number; latency: number; cost: number } | null;
export type SwebenchLive = {
  generatedAt: string; instances: number; repos: number; from: string; to: string; single: number; multi: number;
  bm25: LiveArm; locate: LiveArm; precise: LiveArm;
};

export type CbArm = { n: number; recall: number; precision: number; f1: number; hit1: number; files: number; latency: number; cost: number } | null;
export type Granularity = { f1: number; f1Ci: CI; coverage: number; precision: number; microF1: number } | null;
export type Contextbench = {
  generatedAt: string; tasks: number | null; bm25: CbArm; locate: CbArm; precise: CbArm;
  official: { evaluator: string; cost: number | null; latency: number | null; file: Granularity; symbol: Granularity; span: Granularity; line: Granularity; valid: number; total: number } | null;
  grounding: { exact: number; shifted: number; stripped: number; rate: number; ungroundedDelivered: number; spans: number } | null;
  byLanguage: { lang: string; n: number; f1: number; f1Ci: CI }[];
  published: {
    source: string;
    metric: string;
    live_leader?: { system: string; short: string; model: string; f1: number; precision: number; line_f1_best: number; systems: number; as_of: string };
    rows: { agent: string; model: string; recall: number; precision: number; f1: number }[];
    caveats: string[];
  };
};

export type LocbenchArm = {
  n: number;
  allAcc1: number;
  anyAcc1: number;
  allAcc5: number;
  anyAcc5: number;
  allAcc10: number;
  anyAcc10: number;
  mrr: number;
  latency: number;
  cost: number;
  byCategory: { category: string; n: number; allAcc5: number; anyAcc5: number }[];
} | null;

export type Locbench = {
  generatedAt: string;
  instances: number;
  repos: number;
  bm25: LocbenchArm;
  locate: LocbenchArm;
  precise: LocbenchArm;
  preciseFellBack: number | null;
  published: { method: string; model: string; acc1?: number | null; anyAcc1?: number | null; acc5: number; acc10?: number | null; source: string }[];
};

export type RouteKey = 'ast_grep' | 'local_rg' | 'locate' | 'sweep' | 'savant_ram';
export type Router = {
  generatedAt: string; n: number; accuracy: number; correct: number; realQueries: number; noModel: number; medianLatency: number;
  usdPerThousand: number; byLabel: Record<string, { n: number; accuracy: number }>;
  examples: Record<string, { query: string; source: string; synthetic: boolean; latency: number; usedSnap: boolean; correct: boolean }[]>;
  singleShot: { source: string; correct: number; n: number; note: string };
  baselines: { id: string; label: string; accuracy: number; correct: number; n: number; latency: number | null; usdPerThousand: number }[];
};

export type Bonus = {
  id: string; title: string; file: string; generatedAt: string; mode: string | null; group: string | null; metric: string; metricLabel: string;
  dataset: string | null; n: number | null;
  rows: { id: string; label: string; zerogrep: boolean; value: number; acc5: number | null; f1: number | null; ci: CI; n: number | null; latency: number | null; cost: number | null }[];
  published: { id: string; label: string; model: string; value: number; source: string }[];
};

export type RivalArm = { n: number; acc1: number; acc5: number; f1: number; latency: number; cost: number };
/** {benchmark: {setup: scores}} from our own runs. */
export type Rivals = Partial<Record<'live' | 'multilingual' | 'pro', Record<string, RivalArm>>>;

export type Benchmarks = {
  syncedAt: string;
  repoUrl: string;
  pillar1: Pillar1 | null;
  pillar2: Pillar2 | null;
  pillar3: Pillar3 | null;
  pillar4: Pillar4 | null;
  pillar5: Pillar5 | null;
  swebenchLite: SwebenchLite | null;
  swebenchLive: SwebenchLive | null;
  contextbench: Contextbench | null;
  locbench: Locbench | null;
  router: Router | null;
  bonus: Bonus[];
  rivals: Rivals | null;
  frontier?: {
    vulnbench2?: {
      generatedAt: string | null;
      nApps: number;
      nKnown: number;
      zerogrep: { f1: number; recall: number; macroRecall: number; precision: number; tp: number; fp: number; cost: number; latency: number };
      opus55: { f1: number; recall: number; macroRecall: number; precision: number; tp: number; fp: number; cost: number; latency: number } | null;
      largeRepos: {
        zerogrep: { n: number; tp: number; fp: number; fn: number; recall: number; precision: number } | null;
        opus55: { n: number; tp: number; fp: number; fn: number; recall: number; precision: number } | null;
      };
      published: { name: string; macro_recall?: number; matched?: string; precision?: number }[];
    };
    patchlessbench?: {
      generatedAt: string | null;
      tasks: number;
      fixes: number;
      recall: number;
      precision: number;
      scoreAt3: number | null;
      fixesRaised: number;
      raised: number;
      within300s: number;
      meanElapsedS: number;
      maxElapsedS: number;
      cost: number;
      publishedPublic40: Record<string, { score: number; precision: number; fixes_raised?: number; raised?: number }>;
      publishedFull100: { name: string; recall: number; precision: number; score_at_3?: number | null }[];
    };
    codereview50?: {
      generatedAt: string | null;
      nCases: number;
      usdPerPr: number;
      totalCost: number;
      totalFindings: number;
      kodusHaiku: { f2: number; recall: number; precision: number; matched: number; total: number } | null;
      martianOpus: { strictF1: number; coreF1: number | null; allF1: number | null; recall: number; precision: number } | null;
      kodusRef: { name: string; f2: number; recall: number; precision: number; usd_per_pr: number }[];
    };
    reviewbench?: {
      generatedAt: string | null;
      nPrs: number;
      wholeRepoRam: number;
      totalCost: number;
      usdPerPr: number;
      meanFindingsPerPr: number;
      judgeModel: string;
      high: { f1: number; precision: number; recall: number; matchedTp: number; matched: number; goldenCovered: number; golden: number };
      highMed: { f1: number; precision: number; recall: number } | null;
      all: { f1: number; precision: number; recall: number };
    };
  } | null;
  sources: { file: string; status: string | null; mode: string | null; generatedAt: string | null; used: boolean }[];
};

export type TraceEvent = { turn: number; t: number; tool: string; cat: string; call: string; cache?: number; tDone?: number };
export type Trace = { events: TraceEvent[]; maxTurn: number; final: { passed: boolean; f2p: boolean | null; p2p: boolean | null; wall: number; pytest: string | null } };
export type Traces = Record<string, Trace>;
