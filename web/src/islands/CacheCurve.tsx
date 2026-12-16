import { useMemo, useState, type KeyboardEvent, type PointerEvent } from 'react';
import { Segmented } from '../components/Segmented';
import type { Pillar1 } from '../data';
import { fixed, int, pctOf, secs, usd } from '../lib/format';
import { useInView, useReducedMotion, useWidth } from '../lib/motion';

type Metric = 'cache' | 'cost' | 'ttft';

const TIER_LABEL: Record<string, string> = {
  T1_MANIFEST_DOCS: 'Docs',
  T2_SOURCE: 'Source',
  T3_TESTS: 'Tests',
  T4_GIT_HISTORY: 'Git history',
  T5_EXTRA_REPOS: 'Dependencies',
};

const TIER_COLOR = ['#181B22', '#474D59', '#757C8A', '#A1A8B4', '#CFD3DC'];

function getSeries(p1: Pillar1, metric: Metric) {
  let cn = 0;
  let ct = 0;
  return p1.turns.map((t) => {
    if (metric === 'cost') {
      cn += t.naive.cost;
      ct += t.tail.cost;
      return { k: t.k, naive: cn, tail: ct, naiveOk: t.naive.correct, tailOk: t.tail.correct };
    }
    if (metric === 'ttft') {
      return { k: t.k, naive: t.naive.ttft, tail: t.tail.ttft, naiveOk: t.naive.correct, tailOk: t.tail.correct };
    }
    return { k: t.k, naive: t.naive.cache, tail: t.tail.cache, naiveOk: t.naive.correct, tailOk: t.tail.correct };
  });
}

function niceMax(v: number, metric: Metric) {
  if (metric === 'cache') return 100;
  const step = metric === 'cost' ? 0.4 : 25;
  return Math.ceil((v * 1.06) / step) * step;
}

const fmtVal = (m: Metric, v: number) => (m === 'cache' ? pctOf(v, 2) : m === 'cost' ? usd(v, 3) : secs(v));
const fmtTick = (m: Metric, v: number) =>
  m === 'cache' ? `${fixed(v, 0)}%` : m === 'cost' ? `$${fixed(v, 2)}` : `${fixed(v, 0)}s`;

function LinePlot({
  p1,
  metric,
  k,
  setK,
}: {
  p1: Pillar1;
  metric: Metric;
  k: number | null;
  setK: (k: number | null) => void;
}) {
  const [wrapRef, width] = useWidth<HTMLDivElement>();
  const [viewRef, inView] = useInView<HTMLDivElement>({ threshold: 0.2 });
  const reduced = useReducedMotion();
  const pts = useMemo(() => getSeries(p1, metric), [p1, metric]);

  const W = Math.max(width, 280);
  const H = W < 480 ? 228 : 268;
  const m = { l: 46, r: 28, t: 20, b: 30 };
  const yMax = niceMax(Math.max(...pts.map((p) => Math.max(p.naive, p.tail))), metric);
  const n = pts.length;
  const x = (kk: number) => m.l + ((kk - 1) / (n - 1)) * (W - m.l - m.r);
  const y = (v: number) => m.t + (1 - v / yMax) * (H - m.t - m.b);

  const linePath = (key: 'naive' | 'tail') =>
    pts.map((p, i) => `${i ? 'L' : 'M'}${x(p.k).toFixed(1)},${y(p[key]).toFixed(1)}`).join(' ');

  const steps = metric === 'ttft' ? 3 : 4;
  const ticks = Array.from({ length: steps + 1 }, (_, i) => (yMax / steps) * i);
  const drawn = inView || reduced;
  const wide = W >= 480;

  const onMove = (e: PointerEvent<SVGRectElement>) => {
    const r = e.currentTarget.getBoundingClientRect();
    const px = ((e.clientX - r.left) / r.width) * (W - m.l - m.r);
    const kk = Math.round(px / ((W - m.l - m.r) / (n - 1))) + 1;
    setK(Math.min(n, Math.max(1, kk)));
  };

  const onKey = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === 'ArrowRight') setK(Math.min(n, (k ?? 0) + 1));
    else if (e.key === 'ArrowLeft') setK(Math.max(1, (k ?? n + 1) - 1));
    else if (e.key === 'Home') setK(1);
    else if (e.key === 'End') setK(n);
    else if (e.key === 'Escape') setK(null);
    else return;
    e.preventDefault();
  };

  return (
    <div
      ref={(el) => {
        wrapRef.current = el;
        viewRef.current = el;
      }}
      tabIndex={0}
      role="group"
      aria-label={`Prefix cache chart, ${metric}. Hover or use arrow keys to inspect edits 1 to 10.`}
      onKeyDown={onKey}
      onBlur={() => setK(null)}
      className="relative min-w-0 select-none"
    >
      <svg width={W} height={H} viewBox={`0 0 ${W} ${H}`} className="block max-w-full" aria-hidden="true">
        {ticks.map((t) => (
          <g key={t}>
            <line
              x1={m.l}
              x2={W - m.r}
              y1={y(t) + 0.5}
              y2={y(t) + 0.5}
              stroke={t === 0 ? 'rgba(15,17,21,0.22)' : 'rgba(15,17,21,0.11)'}
              strokeDasharray={t === 0 ? undefined : '2 3'}
            />
            <text
              x={m.l - 10}
              y={y(t)}
              dy="0.32em"
              textAnchor="end"
              className="fill-ink-2 text-[12px] tabular-nums"
            >
              {fmtTick(metric, t)}
            </text>
          </g>
        ))}

        {pts.map((p) => (
          <text
            key={p.k}
            x={x(p.k)}
            y={H - 8}
            textAnchor="middle"
            className={`text-[12px] tabular-nums ${k === p.k ? 'fill-ink font-semibold' : 'fill-ink-2'}`}
          >
            {wide ? `Edit ${p.k}` : p.k}
          </text>
        ))}

        {k ? (
          <line
            x1={x(k) + 0.5}
            x2={x(k) + 0.5}
            y1={m.t}
            y2={y(0)}
            stroke="rgba(15,17,21,0.22)"
            strokeDasharray="2 3"
          />
        ) : null}

        {drawn ? (
          <g key={metric}>
            <path
              d={linePath('naive')}
              fill="none"
              stroke="#767C87"
              strokeWidth={1.6}
              strokeDasharray="4 3.5"
              strokeLinejoin="round"
            />
            <path
              d={linePath('tail')}
              pathLength={1}
              fill="none"
              stroke="#0B84F3"
              strokeWidth={2.25}
              strokeLinejoin="round"
              className={reduced ? '' : 'animate-draw'}
            />

            {/* Line labels */}
            {wide && metric === 'cache' ? (
              <g pointerEvents="none">
                <text x={x(1.15)} y={y(100) + 16} className="fill-accent-ink font-sans text-[12.5px] font-semibold">
                  ZeroGrep · {pctOf(p1.summary.tail.cache, 2)} cached on average
                </text>
                <text x={x(1.15)} y={y(41)} className="fill-ink-2 font-sans text-[12.5px] font-medium">
                  Repacking the repo · {fixed(Math.min(...pts.map((p) => p.naive)), 0)}% to {fixed(Math.max(...pts.map((p) => p.naive)), 0)}% cached
                </text>
              </g>
            ) : null}

            {wide && metric === 'cost' ? (
              <g pointerEvents="none">
                <text x={x(5.8)} y={y(pts[7].naive) - 10} className="fill-ink-2 font-sans text-[12.5px] font-medium">
                  Repacking · {usd(p1.summary.naive.cost, 2)} total
                </text>
                <text x={x(5.8)} y={y(pts[7].tail) - 10} className="fill-accent-ink font-sans text-[12.5px] font-semibold">
                  ZeroGrep · {usd(p1.summary.tail.cost, 3)} total ({fixed(p1.summary.costX, 1)}× cheaper)
                </text>
              </g>
            ) : null}

            {wide && metric === 'ttft' ? (
              <g pointerEvents="none">
                <text x={x(1.15)} y={y(pts[1].naive) - 10} className="fill-ink-2 font-sans text-[12.5px] font-medium">
                  Repacking · {secs(p1.summary.naive.ttft)} on average
                </text>
                <text x={x(1.15)} y={y(pts[1].tail) + 24} className="fill-accent-ink font-sans text-[12.5px] font-semibold">
                  ZeroGrep · {secs(p1.summary.tail.ttft)} on average ({fixed(p1.summary.naive.ttft / p1.summary.tail.ttft, 1)}× faster)
                </text>
              </g>
            ) : null}

            {pts.map((p) => {
              const active = k === p.k;
              const faded = k != null && !active;
              const staleNaive = !p.naiveOk;
              return (
                <g key={p.k}>
                  <circle
                    cx={x(p.k)}
                    cy={y(p.tail)}
                    r={active ? 4.75 : 3.25}
                    fill="#0B84F3"
                    stroke="#FAF9F6"
                    strokeWidth={1.75}
                    opacity={faded ? 0.35 : 1}
                  />
                  <circle
                    cx={x(p.k)}
                    cy={y(p.naive)}
                    r={active ? 4.5 : 3.25}
                    fill="#FAF9F6"
                    stroke={staleNaive ? '#C81E1E' : '#767C87'}
                    strokeWidth={staleNaive ? 1.85 : 1.5}
                    opacity={faded ? 0.3 : 1}
                  />
                </g>
              );
            })}
          </g>
        ) : null}

        <rect
          x={m.l - 12}
          y={0}
          width={W - m.l - m.r + 24}
          height={H}
          fill="transparent"
          className="cursor-crosshair"
          onPointerMove={onMove}
          onPointerDown={onMove}
          onPointerLeave={(e) => e.pointerType === 'mouse' && setK(null)}
        />
      </svg>
    </div>
  );
}

export function CacheCurve({ p1 }: { p1: Pillar1 }) {
  const [metric, setMetric] = useState<Metric>('cache');
  const [k, setK] = useState<number | null>(null);

  const s = p1.summary;
  const totalEst = p1.tiers.reduce((acc, t) => acc + t.tokens, 0);
  const lastTurn = p1.turns[p1.turns.length - 1];
  const deltaTokens = lastTurn.tail.prompt - p1.turns[0].tail.prompt;
  const activeEdit = k ? p1.edits.find((e) => e.k === k) : null;
  const activeSeries = k ? getSeries(p1, metric)[k - 1] : null;

  return (
    <div className="min-w-0">
      <dl className="grid grid-cols-2 border-y border-line sm:grid-cols-4">
        {[
          ['Cache hit', pctOf(s.tail.cache, 2), pctOf(s.naive.cache, 1)],
          ['Cost of ten edits', usd(s.tail.cost, 3), usd(s.naive.cost, 2)],
          ['Time to first token', secs(s.tail.ttft), secs(s.naive.ttft)],
          ['Correct answers', `${s.tail.correct}/${s.tail.n}`, `${s.naive.correct}/${s.naive.n}`],
        ].map(([label, value, rival], i) => (
          <div key={label} className={`px-3 py-4 sm:px-4 border-line ${i > 1 ? 'max-sm:border-t' : ''} ${i % 2 ? 'border-l' : i ? 'sm:border-l' : ''}`}>
            <dt className="text-[12.5px] font-medium text-ink">{label}</dt>
            <dd className="mt-1.5 whitespace-nowrap tabular-nums">
              <span className={`block text-[24px] leading-none font-semibold tracking-[-0.035em] ${i ? 'text-ink' : 'text-accent-ink'}`}>{value}</span>
              <span className="mt-2 block text-[12.5px] text-ink-2">Repacking: {rival}</span>
            </dd>
          </div>
        ))}
      </dl>

      {/* Legend, or the edit under the pointer, and the metric switch */}
      <div className="mt-8 flex flex-col items-start gap-3 text-[12.5px] sm:flex-row sm:items-center sm:justify-between sm:gap-6">
        <div className="flex min-h-[42px] w-full min-w-0 flex-wrap content-center items-center gap-x-5 gap-y-1 sm:w-auto sm:flex-1">
          {k && activeEdit && activeSeries ? (
            <>
              <span className="max-w-full min-w-0 truncate text-ink-2">
                <span className="font-semibold text-ink">Edit {k}</span> in {activeEdit.repo}: {activeEdit.description}
              </span>
              <span className="whitespace-nowrap tabular-nums">
                <strong className="font-semibold text-accent-ink">{fmtVal(metric, activeSeries.tail)}</strong>
                <span className="text-ink-2"> vs {fmtVal(metric, activeSeries.naive)}</span>
                {activeSeries.naiveOk ? null : <span className="ml-3 text-err">Repacking answered wrong</span>}
              </span>
            </>
          ) : (
            <>
              <span className="inline-flex items-center gap-2 font-medium text-ink">
                <span aria-hidden="true" className="inline-block h-[2px] w-4 bg-accent" />
                ZeroGrep
              </span>
              <span className="inline-flex items-center gap-2 text-ink-2">
                <span aria-hidden="true" className="inline-block w-4 border-t-[1.5px] border-dashed border-ink-3" />
                Repacking after each edit
              </span>
              <span className="inline-flex items-center gap-1.5 text-ink-2">
                <span aria-hidden="true" className="inline-block size-2 rounded-full border-[1.5px] border-err bg-canvas" />
                Wrong answer
              </span>
            </>
          )}
        </div>

        <Segmented
          emphasis="surface"
          label="Prefix cache metric"
          value={metric}
          onChange={setMetric}
          options={[
            { value: 'cache', label: 'Cache hit' },
            { value: 'cost', label: 'Total cost' },
            { value: 'ttft', label: 'First token' },
          ]}
        />
      </div>

      {/* Plot */}
      <div className="mt-3 min-w-0">
        <LinePlot p1={p1} metric={metric} k={k} setK={setK} />
      </div>

      {/* What one request holds */}
      <div className="mt-8">
        <p className="text-[13px] text-ink-2">
          What each request holds: a frozen <span className="whitespace-nowrap">2.54M-token</span> base, then{' '}
          <span className="font-medium text-accent-ink">{int(deltaTokens)} tokens of diffs</span> after ten edits.
        </p>

        <div className="mt-2.5 flex h-1.5 w-full overflow-hidden rounded-[2px]" aria-hidden="true">
          {p1.tiers.map((t, i) => (
            <span
              key={t.key}
              className="h-full border-e border-canvas last:border-e-0"
              style={{ width: `${(t.tokens / totalEst) * 99.6}%`, backgroundColor: TIER_COLOR[i] ?? '#999' }}
            />
          ))}
          <span className="h-full flex-1 bg-accent" />
        </div>

        <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-[12.5px] text-ink-2">
          {p1.tiers.map((t, i) => (
            <span key={t.key} className="inline-flex items-center gap-1.5">
              <span
                aria-hidden="true"
                className="inline-block size-1.5 rounded-[1px]"
                style={{ backgroundColor: TIER_COLOR[i] ?? '#999' }}
              />
              <span>
                {TIER_LABEL[t.key] ?? t.key}
              </span>
            </span>
          ))}
          <span className="inline-flex items-center gap-1.5 text-accent-ink">
            <span aria-hidden="true" className="inline-block size-1.5 rounded-[1px] bg-accent" />
            <span>Your edits</span>
          </span>
        </div>
      </div>
    </div>
  );
}
