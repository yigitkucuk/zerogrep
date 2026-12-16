import { useMemo, useState } from 'react';
import { Segmented } from '../components/Segmented';
import type { Pillar4, Pillar5 } from '../data';
import { fixed, secs, usd } from '../lib/format';
import { useWidth } from '../lib/motion';

type ViewId = 'sweep' | 'fresh';

type Point = {
  id: string;
  label: string;
  x: number;
  y: number;
  color: string;
  tagText: string;
  family: string;
  dx?: number;
  dy?: number;
  meta: string;
  ci?: [number, number] | null;
};

type Curve = { id: string; color: string; pts: Point[] };

const FAMILIES = {
  zg: { color: '#0B84F3', text: '#0369C7' },
  strong: { color: '#5F646E', text: '#4B5059' },
  slate: { color: '#9A9DA4', text: '#4B5059' },
};

function Marker({ cx, cy, r, fill, active }: { cx: number; cy: number; r: number; fill: string; active: boolean }) {
  return <circle cx={cx} cy={cy} r={active ? r + 1.5 : r} fill={fill} stroke="#FAF9F6" strokeWidth={1.5} />;
}

export function SpeedPlot({ p4, p5 }: { p4: Pillar4; p5: Pillar5 }) {
  const [view, setView] = useState<ViewId>('sweep');
  const [hovered, setHovered] = useState<Point | null>(null);
  const [wrapRef, width] = useWidth<HTMLDivElement>();

  const config = useMemo(() => {
    if (view === 'sweep') {
      const a = (id: string) => p5.arms.find((x) => x.id === id);
      const pts: Point[] = [];
      const add = (
        id: string,
        label: string,
        fam: keyof typeof FAMILIES,
       
        family: string,
        dx = 10,
        dy = -10,
      ) => {
        const arm = a(id);
        if (!arm) return;
        pts.push({
          id,
          label,
          x: arm.latency,
          y: +(arm.f1 * 100).toFixed(1),
          color: FAMILIES[fam].color,
          tagText: FAMILIES[fam].text,
          family,
          dx,
          dy,
          ci: arm.f1Ci ? [+(arm.f1Ci[0] * 100).toFixed(1), +(arm.f1Ci[1] * 100).toFixed(1)] : null,
          meta: `Recall ${(arm.recall * 100).toFixed(1)}% · ${secs(arm.latency)}/rule · ${usd(arm.cost, 4)}`,
        });
      };
      add('zerogrep_sweep', 'ZeroGrep Snap', 'zg', 'ZeroGrep', 2, 8);
      add('zerogrep_sweep_confirm', 'ZeroGrep + Savant', 'zg', 'ZeroGrep', 12, -9);
      add('rg_agent_long', 'rg agent, 4× budget', 'strong', 'Agent baseline', -112, -29);
      add('structural_agent', 'rg + ast-grep', 'slate', 'Agent baseline', -40, -26);
      add('repomap_agent', 'Repo map agent', 'slate', 'Agent baseline', -106, -9);
      add('rg_agent', 'rg agent', 'slate', 'Agent baseline', -72, 2);
      add('rag_64k', '64K RAG', 'slate', 'RAG baseline', 12, 4);
      add('embed_rag', 'Embed RAG', 'slate', 'RAG baseline', -82, 10);

      const zgCurve: Curve = {
        id: 'zg-frontier',
        color: FAMILIES.zg.color,
        pts: pts.filter((p) => p.id === 'zerogrep_sweep' || p.id === 'zerogrep_sweep_confirm'),
      };
      const rgCurve: Curve = {
        id: 'rg-curve',
        color: '#C9CBD0',
        pts: pts.filter((p) => p.id === 'rg_agent' || p.id === 'rg_agent_long'),
      };
      return {
        title: '19 rules, 1,073 functions',
        yLabel: 'Macro F1 (%)',
        xLabel: 'Median seconds per rule, log scale',
        xTicks: [3, 5, 10, 30, 100, 350],
        xDomain: [3, 420] as [number, number],
        yTicks: [0, 20, 40, 60, 80, 100],
        yDomain: [0, 100] as [number, number],
        pts,
        curves: [zgCurve, rgCurve],
        fmtX: (v: number) => `${v}s`,
        fmtY: (v: number) => `${v.toFixed(1)}%`,
      };
    }

    // Fresh repo (Pillar 4)
    const a = (id: string) => p4.arms.find((x) => x.id === id);
    const pts: Point[] = [];
    const add4 = (id: string, label: string, fam: keyof typeof FAMILIES, family: string, dx = 10, dy = -8) => {
      const arm = a(id);
      if (!arm) return;
      pts.push({
        id,
        label,
        x: arm.latency,
        y: +(arm.recall * 100).toFixed(1),
        color: FAMILIES[fam].color,
        tagText: FAMILIES[fam].text,
        family,
        dx,
        dy,
        ci: arm.recallCi ? [+(arm.recallCi[0] * 100).toFixed(1), +(arm.recallCi[1] * 100).toFixed(1)] : null,
        meta: `F1 ${(arm.f1 * 100).toFixed(1)}% · ${secs(arm.latency)} · ${usd(arm.cost, 4)}`,
      });
    };
    add4('zerogrep_v2_fast', 'ZeroGrep Snap', 'zg', 'ZeroGrep', 2, 8);
    add4('zerogrep_v2', 'ZeroGrep', 'zg', 'ZeroGrep', -28, -27);
    add4('repomap_agent', 'Repo map agent', 'slate', 'Agent baseline', -106, -9);
    add4('lsp_agent', 'rg + LSP', 'slate', 'Agent baseline', -70, -9);
    add4('structural_agent', 'rg + ast-grep', 'slate', 'Agent baseline', -45, 9);
    add4('rg_agent', 'rg agent', 'strong', 'Agent baseline', -8, 10);
    add4('embed_rag', 'Embed RAG', 'slate', 'RAG baseline', -82, 12);
    add4('rag_64k', '64K RAG', 'slate', 'RAG baseline', 10, 8);

    const zgC: Curve = {
      id: 'zg4',
      color: FAMILIES.zg.color,
      pts: pts.filter((p) => p.id === 'zerogrep_v2_fast' || p.id === 'zerogrep_v2'),
    };
    return {
      title: '18 changes to MCP Python SDK v2',
      yLabel: 'File Recall (%)',
      xLabel: 'Median seconds per change, log scale',
      xTicks: [2, 5, 10, 20, 50],
      xDomain: [2, 55] as [number, number],
      yTicks: [50, 60, 70, 80, 90],
      yDomain: [50, 90] as [number, number],
      pts,
      curves: [zgC],
      fmtX: (v: number) => `${v}s`,
      fmtY: (v: number) => `${v.toFixed(1)}%`,
    };
  }, [view]);

  const W = Math.max(width, 320);
  const H = W < 540 ? 310 : 390;
  const m = { l: 48, r: 24, t: 24, b: 44 };
  const plotW = W - m.l - m.r;
  const plotH = H - m.t - m.b;

  const [xMin, xMax] = config.xDomain;
  const [yMin, yMax] = config.yDomain;

  const mapX = (v: number) =>
    m.l + ((Math.log10(Math.max(xMin, v)) - Math.log10(xMin)) / (Math.log10(xMax) - Math.log10(xMin))) * plotW;
  const mapY = (v: number) => m.t + (1 - (v - yMin) / (yMax - yMin)) * plotH;

  return (
    <div className="min-w-0">
      <div className="flex flex-wrap items-end justify-between gap-3 pb-4">
        <div>
          <div className="text-[14px] font-semibold tracking-[-0.015em] text-ink">{config.title}</div>
          <div className="mt-0.5 text-[12.5px] text-ink-2">{config.yLabel}, higher is better</div>
        </div>
        <Segmented
          emphasis="surface"
          label="Speed benchmark"
          value={view}
          onChange={(v) => {
            setView(v);
            setHovered(null);
          }}
          options={[
            { value: 'sweep', label: 'Whole-repo audit' },
            { value: 'fresh', label: 'Unseen repo' },
          ]}
        />
      </div>

      <div ref={wrapRef} className="relative min-w-0 select-none">
        <svg width={W} height={H} viewBox={`0 0 ${W} ${H}`} className="block max-w-full overflow-visible">
          {/* Dotted horizontal gridlines */}
          {config.yTicks.map((t) => (
            <g key={t}>
              <line
                x1={m.l}
                x2={W - m.r}
                y1={mapY(t)}
                y2={mapY(t)}
                stroke={t === yMin ? 'rgba(15,17,21,0.22)' : 'rgba(15,17,21,0.11)'}
                strokeDasharray={t === yMin ? undefined : '2 3'}
                strokeWidth={1}
              />
              <text x={m.l - 10} y={mapY(t)} dy="0.32em" textAnchor="end" className="fill-ink-2 text-[12px] tabular-nums">
                {t}
              </text>
            </g>
          ))}

          {/* Time axis */}
          {config.xTicks.map((t) => {
            const px = mapX(t);
            if (px < m.l - 1 || px > W - m.r + 1) return null;
            return (
              <g key={t}>
                <text x={px} y={H - m.b + 18} textAnchor="middle" className="fill-ink-2 text-[12px] tabular-nums">
                  {config.fmtX(t)}
                </text>
              </g>
            );
          })}

          {/* Frontier / family connecting lines */}
          {config.curves.map((c) => {
            if (c.pts.length < 2) return null;
            const d = c.pts.map((p, i) => `${i ? 'L' : 'M'}${mapX(p.x).toFixed(1)},${mapY(p.y).toFixed(1)}`).join(' ');
            const dimmed = hovered && !c.pts.some((p) => p.id === hovered.id);
            return (
              <path
                key={c.id}
                d={d}
                fill="none"
                stroke={c.color}
                strokeWidth={c.id.startsWith('zg') ? 2 : 1.25}
                opacity={dimmed ? 0.25 : 0.9}
              />
            );
          })}

          {/* Crosshairs on hover */}
          {hovered ? (
            <g pointerEvents="none">
              <line
                x1={m.l}
                x2={mapX(hovered.x)}
                y1={mapY(hovered.y)}
                y2={mapY(hovered.y)}
                stroke={hovered.color}
                strokeWidth={1.25}
                strokeDasharray="3 3"
              />
              <line
                x1={mapX(hovered.x)}
                x2={mapX(hovered.x)}
                y1={mapY(hovered.y)}
                y2={H - m.b}
                stroke={hovered.color}
                strokeWidth={1.25}
                strokeDasharray="3 3"
              />
            </g>
          ) : null}

          {/* Points and labels */}
          {config.pts.map((p) => {
            const cx = mapX(p.x);
            const cy = mapY(p.y);
            const active = hovered?.id === p.id;
            const faded = hovered != null && !active;
            const isZg = p.family.startsWith('ZeroGrep');
            const showMobileLabel = isZg || p.id === 'rg_agent_long' ;
            const labelW = p.label.length * 6.1 + 8;
            const rawLx = W < 460 && cx > W * 0.58 ? cx - labelW - 10 : cx + (p.dx ?? 10);
            const lx = Math.max(m.l + 4, Math.min(W - m.r - labelW - 4, rawLx));
            const ly = Math.max(m.t + 2, Math.min(H - m.b - 20, cy + (W < 460 && !isZg ? -9 : (p.dy ?? -9))));

            return (
              <g
                key={p.id}
                className="cursor-pointer transition-opacity duration-150"
                opacity={faded ? 0.22 : 1}
                onMouseEnter={() => setHovered(p)}
                onMouseLeave={() => setHovered(null)}
                onClick={() => setHovered((h) => (h?.id === p.id ? null : p))}
              >
                <Marker cx={cx} cy={cy} r={isZg ? 5 : 4.25} fill={p.color} active={active} />
                {W >= 460 || showMobileLabel || active ? (
                  <text
                    x={lx + labelW / 2}
                    textAnchor="middle"
                    y={ly + 13}
                    fill={p.tagText}
                    stroke="#FAF9F6"
                    strokeWidth={4}
                    paintOrder="stroke"
                    className={`font-sans text-[12px] ${isZg ? 'font-semibold' : 'font-medium'}`}
                  >
                    {p.label}
                  </text>
                ) : null}
              </g>
            );
          })}
        </svg>

        {/* Hover details */}
        {hovered ? (
          <div
            className="pointer-events-none absolute top-9 right-3 z-20 rounded-[4px] border border-line-strong bg-surface px-3 py-2 text-[12px] shadow-[0_6px_18px_rgba(15,17,21,0.09)]"
          >
            <div className="font-semibold text-ink">{hovered.label}</div>
            <div className="mt-0.5 text-[12px] tabular-nums text-ink-2">
              {config.yLabel.split(' ')[0]}: <span className="font-semibold text-ink">{config.fmtY(hovered.y)}</span>
              {hovered.ci ? ` (95% CI ${fixed(hovered.ci[0], 1)}–${fixed(hovered.ci[1], 1)})` : ''}
            </div>
            <div className="text-[12px] tabular-nums text-ink-2">
              Time:{' '}
              <span className="font-semibold text-ink">{config.fmtX(hovered.x)}</span>
            </div>
            <div className="mt-1 text-[12px] text-ink-2">{hovered.meta}</div>
          </div>
        ) : null}

        <p className="text-center text-[12.5px] text-ink-2">{config.xLabel}</p>
      </div>
    </div>
  );
}
