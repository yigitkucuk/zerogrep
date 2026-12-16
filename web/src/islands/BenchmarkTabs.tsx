import { useRef, useState, type KeyboardEvent } from 'react';
import { Segmented } from '../components/Segmented';
import { useInView } from '../lib/motion';
import { Columns, type ColumnBar } from './ColumnCharts';

export type BenchmarkMetric = {
  id: string;
  label: string;
  /** Formatted ZeroGrep score. */
  score: string;
  /** What the score measures, such as "File Acc@1 on 274 issues". */
  measures: string;
  /** How far ahead, such as "2.9 points ahead of FastCode, the best published score." */
  lead: string;
  yMax: number;
  bars: ColumnBar[];
};

export type Benchmark = {
  id: string;
  tab: string;
  name: string;
  /** True where ZeroGrep beats every published score we found. */
  first: boolean;
  /** "#1" against every published score, or "#1 of 6" among the setups we ran. Empty for no ranking. */
  rank: string;
  source: string;
  metrics: BenchmarkMetric[];
};

export function BenchmarkTabs({ benchmarks }: { benchmarks: Benchmark[] }) {
  const [active, setActive] = useState(benchmarks[0].id);
  const [metricId, setMetricId] = useState(benchmarks[0].metrics[0].id);
  const [ref, inView] = useInView<HTMLDivElement>({ threshold: 0.15 });
  const tabs = useRef<Record<string, HTMLButtonElement | null>>({});

  const bench = benchmarks.find((b) => b.id === active) ?? benchmarks[0];
  const metric = bench.metrics.find((m) => m.id === metricId) ?? bench.metrics[0];

  const select = (id: string) => {
    setActive(id);
    setMetricId((benchmarks.find((b) => b.id === id) ?? benchmarks[0]).metrics[0].id);
  };

  const onKeyDown = (e: KeyboardEvent<HTMLButtonElement>) => {
    const i = benchmarks.findIndex((b) => b.id === active);
    const n = benchmarks.length;
    const next = { ArrowRight: (i + 1) % n, ArrowLeft: (i - 1 + n) % n, Home: 0, End: n - 1 }[e.key];
    if (next === undefined) return;
    e.preventDefault();
    select(benchmarks[next].id);
    tabs.current[benchmarks[next].id]?.focus();
  };

  return (
    <div ref={ref} className="min-w-0">
      <div role="tablist" aria-label="Benchmark" className="grid grid-cols-2 gap-[2px] rounded-[7px] border border-line bg-subtle p-[3px] sm:grid-cols-3 lg:grid-cols-6">
        {benchmarks.map((b) => {
          const on = b.id === active;
          return (
            <button
              key={b.id}
              ref={(el) => {
                tabs.current[b.id] = el;
              }}
              id={`benchmark-tab-${b.id}`}
              type="button"
              role="tab"
              aria-selected={on}
              aria-controls="benchmark-panel"
              tabIndex={on ? 0 : -1}
              onClick={() => select(b.id)}
              onKeyDown={onKeyDown}
              className={`flex h-9 items-center justify-center gap-1.5 rounded-[5px] px-2 text-[13px] font-medium whitespace-nowrap transition-colors duration-150 ${
                on ? 'bg-surface text-ink shadow-[0_1px_2px_rgba(15,17,21,0.08)]' : 'text-ink-2 hover:text-ink'
              }`}
            >
              {b.tab}
              {b.first ? <span className="font-semibold text-accent-ink">#1</span> : null}
            </button>
          );
        })}
      </div>

      <div
        id="benchmark-panel"
        role="tabpanel"
        aria-labelledby={`benchmark-tab-${bench.id}`}
        className="mt-9 grid min-w-0 items-start gap-8 md:grid-cols-[minmax(0,17rem)_minmax(0,1fr)] md:gap-10"
      >
        <div className="md:pt-3">
          <h3 className="text-[20px] leading-[1.2] font-semibold tracking-[-0.025em] text-ink">
            {bench.rank ? <span className="text-accent-ink">{bench.rank} on </span> : null}
            {bench.name} {metric.label}
          </h3>
          <p className="mt-4 text-[52px] leading-none font-semibold tracking-[-0.045em] text-ink tabular-nums">{metric.score}</p>
          <p className="mt-3 text-[14px] leading-[1.55] font-medium text-ink">{metric.measures}</p>
          <p className="mt-1 text-[14px] leading-[1.55] text-ink-2">{metric.lead}</p>
          {bench.metrics.length > 1 ? (
            <div className="mt-5">
              <Segmented
                emphasis="surface"
                label="Metric"
                value={metric.id}
                onChange={setMetricId}
                options={bench.metrics.map((m) => ({ value: m.id, label: m.label }))}
              />
            </div>
          ) : null}
          <p className="mt-5 text-[12.5px] leading-[1.55] text-ink-2">{bench.source}</p>
        </div>

        <div className="min-w-0 pl-4 md:pl-6">
          <Columns
            key={`${bench.id}-${metric.id}`}
            bars={metric.bars}
            yMax={metric.yMax}
            revealed={inView}
            height={236}
            slot="76px"
            labelHeight={104}
            rank={metric.bars[0]?.tier === 'zg1' ? bench.rank || undefined : undefined}
          />
        </div>
      </div>
    </div>
  );
}
