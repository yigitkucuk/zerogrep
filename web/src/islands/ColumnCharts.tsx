import { Fragment, useState } from 'react';
import { ZeroGrepMark } from '../components/icons';
import { useInView, useReducedMotion } from '../lib/motion';

export type ColumnBar = {
  id: string;
  label: string;
  value: number;
  tier: 'zg1' | 'zg2' | 'dark' | 'mid' | 'light';
  note: string;
  /** Mean price per task, such as "$0.026". Left out where none was published. */
  cost?: string;
  /** Median time per task, such as "26 s". */
  time?: string;
};

export type ColumnChart = {
  id: string;
  title: string;
  metric: string;
  yMax: number;
  bars: ColumnBar[];
};

const BAR_BG: Record<ColumnBar['tier'], string> = {
  zg1: 'bg-accent-bar',
  zg2: 'bg-accent-bar-2',
  dark: 'bg-[#7A7D84]',
  mid: 'bg-[#9A9DA4]',
  light: 'bg-[#C9CBD0]',
};

const CARD_WIDTH = 188;

/** Bars with rotated labels and a card on hover. ZeroGrep bars carry the mark. */
export function Columns({
  bars,
  yMax,
  revealed,
  height = 192,
  slot = '1fr',
  labelHeight = 84,
  rank,
}: {
  bars: ColumnBar[];
  yMax: number;
  revealed: boolean;
  height?: number;
  /** Widest a column may get, as a grid track size. */
  slot?: string;
  labelHeight?: number;
  /** Shown over the first bar, such as "#1". */
  rank?: string;
}) {
  const reduced = useReducedMotion();
  const [hovered, setHovered] = useState<{ bar: ColumnBar; left: number } | null>(null);
  const shown = revealed || reduced;
  const gridTemplateColumns = `repeat(${bars.length}, minmax(0, ${slot}))`;

  /** Puts the card beside the bar, on whichever side has room. */
  const show = (bar: ColumnBar, el: HTMLElement) => {
    const total = el.parentElement?.offsetWidth ?? 0;
    const right = el.offsetLeft + el.offsetWidth + 6;
    const left = right + CARD_WIDTH <= total ? right : el.offsetLeft - CARD_WIDTH - 6;
    setHovered({ bar, left: Math.max(0, left) });
  };

  return (
    <div>
      <div
        className="relative grid items-end justify-center gap-2 border-b border-ink/85 px-1"
        style={{ height: height + 48, gridTemplateColumns }}
      >
        {bars.map((bar, idx) => {
          const isZg = bar.tier === 'zg1' || bar.tier === 'zg2';
          return (
            <div
              key={bar.id}
              role="img"
              tabIndex={0}
              aria-label={[`${bar.label}: ${bar.value.toFixed(1)}`, bar.cost && `${bar.cost} per task`, bar.time && `${bar.time} per task`, bar.note].filter(Boolean).join(', ')}
              onMouseEnter={(e) => show(bar, e.currentTarget)}
              onMouseLeave={() => setHovered(null)}
              onFocus={(e) => show(bar, e.currentTarget)}
              onBlur={() => setHovered(null)}
              className="flex h-full min-w-0 flex-col items-center justify-end outline-offset-2 transition-opacity duration-150"
              style={{ opacity: hovered && hovered.bar.id !== bar.id ? 0.5 : 1 }}
            >
              {rank && idx === 0 ? (
                <span className="mb-1.5 text-[13px] leading-none font-semibold whitespace-nowrap text-accent-ink">{rank}</span>
              ) : null}
              <span
                className={`mb-1.5 text-[12px] leading-none tabular-nums transition-opacity duration-300 ${
                  isZg ? 'font-semibold text-ink' : 'font-normal text-ink-2'
                } ${shown ? 'opacity-100' : 'opacity-0'}`}
                style={{ transitionDelay: reduced ? '0ms' : `${160 + idx * 45}ms` }}
              >
                {bar.value.toFixed(1)}
              </span>
              <div
                className={`relative w-full max-w-[46px] origin-bottom rounded-t-[1px] transition-transform duration-700 ease-[var(--ease-out-expo)] ${BAR_BG[bar.tier]}`}
                style={{
                  height: Math.max(4, Math.round((bar.value / yMax) * height)),
                  transform: shown ? 'scaleY(1)' : 'scaleY(0.02)',
                  transitionDelay: reduced ? '0ms' : `${idx * 45}ms`,
                }}
              >
                {isZg ? (
                  <ZeroGrepMark contour={false} size={24} className="absolute inset-x-0 bottom-2.5 mx-auto" />
                ) : null}
              </div>
            </div>
          );
        })}

        {hovered ? (
          <div
            aria-hidden="true"
            className="pointer-events-none absolute top-3 z-20 rounded-[9px] border border-line-strong bg-surface px-3 py-2.5 text-left text-[12.5px] leading-[1.45] shadow-[0_8px_24px_-8px_rgba(15,17,21,0.22)]"
            style={{ left: hovered.left, width: CARD_WIDTH }}
          >
            <div className="font-semibold text-ink">{hovered.bar.label}</div>
            <dl className="mt-1.5 grid grid-cols-[1fr_auto] gap-x-3 gap-y-0.5 text-ink-2">
              {[
                ['Score', hovered.bar.value.toFixed(1)],
                ['Cost per task', hovered.bar.cost],
                ['Time per task', hovered.bar.time],
              ].map(([term, value]) =>
                value ? (
                  <Fragment key={term}>
                    <dt>{term}</dt>
                    <dd className="text-right font-medium text-ink tabular-nums">{value}</dd>
                  </Fragment>
                ) : null,
              )}
            </dl>
            <div className="mt-1.5 text-[12px] text-ink-2">{hovered.bar.note}</div>
          </div>
        ) : null}
      </div>

      <div className="grid justify-center gap-2 px-1 pt-2" style={{ height: labelHeight, gridTemplateColumns }}>
        {bars.map((bar) => (
          <div key={bar.id} className="relative min-w-0">
            <span
              className={`absolute top-1 left-1/2 origin-top-right -translate-x-full -rotate-42 whitespace-nowrap text-[12px] leading-none ${
                bar.tier === 'zg1' || bar.tier === 'zg2' ? 'font-semibold text-ink' : 'font-normal text-ink-2'
              }`}
            >
              {bar.label}
            </span>
          </div>
        ))}
      </div>
    </div>
  );
}

export function ColumnCharts({ charts }: { charts: ColumnChart[] }) {
  const [ref, inView] = useInView<HTMLDivElement>({ threshold: 0.12 });

  return (
    <div ref={ref} className="grid min-w-0 gap-10 md:grid-cols-2 md:gap-14">
      {charts.map((c) => (
        <figure key={c.id} className="min-w-0 pl-4 sm:pl-3 md:pl-2">
          <figcaption className="mb-2 pr-4 text-center sm:pr-3 md:pr-2">
            <div className="text-[14px] font-semibold tracking-[-0.015em] text-ink">{c.title}</div>
            <div className="mt-0.5 text-[12.5px] text-ink-2">{c.metric}</div>
          </figcaption>
          <Columns bars={c.bars} yMax={c.yMax} revealed={inView} rank={c.bars[0]?.tier === 'zg1' ? `#1 of ${c.bars.length}` : undefined} />
        </figure>
      ))}
    </div>
  );
}
