import { useEffect, useRef, useState } from 'react';
import { Segmented } from '../components/Segmented';
import { PauseIcon, PlayIcon, RestartIcon, ZeroGrepMark } from '../components/icons';
import type { Pillar3, Trace, TraceEvent, Traces } from '../data';
import { pctOf } from '../lib/format';
import { renderInlineCode } from '../lib/inlineCode';
import { useInView, useReducedMotion } from '../lib/motion';

const TASKS = [
  { id: 's02', label: 'Pydantic fields' },
  { id: 'h01', label: 'Background tasks' },
  { id: 'h06', label: 'OpenAPI' },
];

const DURATION_MS = 7600;
const HOLD_BEFORE_NEXT_MS = 2400;

/**
 * Parses a raw recorded tool call string (e.g. `edit_file(path='fastapi/routing.py')`)
 * into clean syntax-colored diff/CLI tokens without inventing any data.
 */
function formatCall(ev: TraceEvent): { verb: string; primary: string; secondary?: string } {
  const pathMatch = ev.call.match(/path='([^']+)'/);
  const patMatch = ev.call.match(/pattern='([^']+)'/);
  const targetMatch = ev.call.match(/target='([^']+)'/);
  const globMatch = ev.call.match(/glob='([^']+)'/);
  const taskMatch = ev.call.match(/task='([^']+)/);

  if (ev.tool === 'zerogrep_surgical_brief') {
    return {
      verb: 'zerogrep.surgical_brief',
      primary: taskMatch ? `"${taskMatch[1].replace(/'$/, '')}"` : ev.call,
    };
  }
  if (ev.tool === 'edit_file') {
    return { verb: 'edit_file', primary: pathMatch ? pathMatch[1] : ev.call };
  }
  if (ev.tool === 'run_pytest') {
    return { verb: 'pytest', primary: targetMatch ? targetMatch[1] : '(full suite)' };
  }
  if (ev.tool === 'read_file') {
    return { verb: 'read_file', primary: pathMatch ? pathMatch[1] : ev.call };
  }
  if (ev.tool === 'rg') {
    return {
      verb: 'rg',
      primary: patMatch ? `/${patMatch[1]}/` : ev.call,
      secondary: pathMatch ? pathMatch[1] : undefined,
    };
  }
  if (ev.tool === 'find_files') {
    return { verb: 'glob', primary: globMatch ? globMatch[1] : ev.call };
  }
  return { verb: ev.tool, primary: ev.call };
}

function TracePane({
  title,
  trace,
  turn,
  playing,
  isZeroGrep,
  barRef,
  resetKey,
}: {
  title: string;
  trace: Trace;
  turn: number;
  playing: boolean;
  isZeroGrep: boolean;
  barRef: React.RefObject<HTMLSpanElement | null>;
  resetKey: string;
}) {
  const feedRef = useRef<HTMLDivElement | null>(null);
  const userScrolledRef = useRef(false);
  const [scrolled, setScrolled] = useState(false);

  const clampedTurn = Math.min(trace.maxTurn, turn);
  const visible: TraceEvent[] = trace.events.filter((e) => e.turn <= clampedTurn);
  const reads = visible.filter((e) => e.cat === 'BOOKKEEPING').length;
  const done = turn >= trace.maxTurn;
  const activeRunning = playing && !done && visible.length > 0;

  const tests = trace.final.pytest ?? '';
  const target = tests.match(/F2P (\S+?)(?:,|$)/)?.[1];
  const existing = tests.match(/P2P (\S+?)(?:,|$)/)?.[1];

  useEffect(() => {
    userScrolledRef.current = false;
    setScrolled(false);
    if (feedRef.current) feedRef.current.scrollTop = 0;
  }, [resetKey]);

  useEffect(() => {
    const el = feedRef.current;
    if (!el || userScrolledRef.current) return;
    if (visible.length === 0) {
      el.scrollTop = 0;
      setScrolled(false);
      return;
    }
    const target = el.scrollHeight - el.clientHeight;
    if (target > 2) {
      el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
      setScrolled(true);
    }
  }, [visible.length]);

  return (
    <div className="flex min-w-0 flex-col">
      <div className="flex items-center justify-between gap-3 pb-2">
        <span className={`flex items-center gap-2 text-[14px] font-semibold ${isZeroGrep ? 'text-accent-ink' : 'text-ink'}`}>
          {isZeroGrep ? <ZeroGrepMark size={17} /> : null}
          {title}
        </span>
        <span className={`text-[14px] font-semibold tabular-nums ${isZeroGrep ? 'text-accent-ink' : 'text-ink'}`}>
          {reads} {reads === 1 ? 'read' : 'reads'}
        </span>
      </div>

      {/* Progress */}
      <div className="h-[2px] w-full overflow-hidden bg-line">
        <span
          ref={barRef}
          className={`block h-full w-full origin-left ${isZeroGrep ? 'bg-accent' : 'bg-ink-3'}`}
        />
      </div>

      {/* Tool calls */}
      <div
        ref={feedRef}
        onWheel={(e) => {
          if (e.deltaY < 0) userScrolledRef.current = true;
        }}
        onTouchStart={() => {
          userScrolledRef.current = true;
        }}
        className={`no-scrollbar relative h-[284px] overflow-y-auto font-mono text-[12.5px] leading-[1.55] ${
          scrolled ? 'zg-feed-mask' : ''
        }`}
      >
        {visible.length === 0 ? (
          <div className="flex h-full items-center justify-center text-ink-3">Starting agent session…</div>
        ) : (
          <ol className="py-1.5">
            {visible.map((ev, idx) => {
              const isRet = ev.cat === 'RETRIEVAL';
              const isExec = ev.cat === 'EXECUTION';
              const isLatest = idx === visible.length - 1 && activeRunning;
              const parsed = formatCall(ev);

              return (
                <li key={`${resetKey}-${ev.turn}`} className="animate-call-in flex min-w-0 items-start gap-3 py-1">
                  <span className="w-5 shrink-0 select-none text-right text-[12px] leading-[1.6] text-ink-3 tabular-nums">{ev.turn}</span>
                    <div className="min-w-0 flex-1">
                      <div title={[parsed.verb, parsed.primary, parsed.secondary].filter(Boolean).join(' ')} className="flex min-w-0 items-baseline gap-x-2 whitespace-nowrap">
                        <span className={`shrink-0 ${isRet ? 'font-semibold text-accent-ink' : isExec ? 'font-semibold text-ink' : 'text-ink-2'}`}>
                          {parsed.verb}
                        </span>
                        <span className="min-w-0 truncate text-ink">{parsed.primary}</span>
                        {parsed.secondary ? <span className="max-w-[45%] min-w-0 truncate text-ink-3">{parsed.secondary}</span> : null}
                        {isLatest ? (
                          <span
                            aria-hidden="true"
                            className="inline-block h-3 w-[5px] translate-y-[2px] animate-pulse-dot bg-ink/55"
                          />
                        ) : null}
                      </div>

                      {isRet && typeof ev.cache === 'number' ? (
                        <div className="mt-0.5 font-sans text-[12.5px] text-accent-ink">
                          {pctOf(ev.cache, 1)} cached, files and lines checked on disk
                        </div>
                      ) : null}
                    </div>
                </li>
              );
            })}
          </ol>
        )}
      </div>

      <div className="flex h-10 items-center border-t border-line text-[13px] tabular-nums">
        {done ? (
          <span className={`animate-fade font-semibold ${trace.final.passed ? 'text-ok' : 'text-err'}`}>
            {trace.final.passed ? '✓ Passed' : '✕ Failed'}
            {target ? <span className="font-normal text-ink-2"> {target} tests for the fix</span> : null}
            {existing ? <span className="hidden font-normal text-ink-2 sm:inline">, {existing} existing</span> : null}
          </span>
        ) : (
          <span className="text-ink-2">
            Turn {clampedTurn} of {trace.maxTurn}
          </span>
        )}
      </div>
    </div>
  );
}

export function Replay({ p3 }: { p3: Pillar3 }) {
  const [traces, setTraces] = useState<Traces | null>(null);
  const [taskIdx, setTaskIdx] = useState(0);
  const [turn, setTurn] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [autoAdvance, setAutoAdvance] = useState(true);
  const [runNonce, setRunNonce] = useState(0);

  const reduced = useReducedMotion();
  const [wrapRef, inView] = useInView<HTMLDivElement>({ threshold: 0.2 });

  const startedOnce = useRef(false);
  const progressRef = useRef(0);
  const barARef = useRef<HTMLSpanElement | null>(null);
  const barCRef = useRef<HTMLSpanElement | null>(null);

  useEffect(() => {
    let alive = true;
    import('../data/traces.json')
      .then((m) => alive && setTraces(m.default as unknown as Traces))
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, []);

  const taskId = TASKS[taskIdx].id;
  const A = traces?.[`${taskId}__A`];
  const C = traces?.[`${taskId}__C`];
  const maxTurn = Math.max(A?.maxTurn ?? 30, C?.maxTurn ?? 30);
  const maxTurnA = A?.maxTurn ?? 30;
  const maxTurnC = C?.maxTurn ?? 14;

  const setBars = (p: number) => {
    if (barARef.current) {
      barARef.current.style.transform = `scaleX(${Math.min(1, p / maxTurnA).toFixed(4)})`;
    }
    if (barCRef.current) {
      barCRef.current.style.transform = `scaleX(${Math.min(1, p / maxTurnC).toFixed(4)})`;
    }
  };

  // Start once on first scroll into view
  useEffect(() => {
    if (!inView || !traces || startedOnce.current) return;
    startedOnce.current = true;
    if (reduced) {
      progressRef.current = maxTurn;
      setTurn(maxTurn);
      setBars(maxTurn);
      setPlaying(false);
    } else {
      progressRef.current = 0;
      setTurn(0);
      setBars(0);
      setPlaying(true);
    }
  }, [inView, traces, reduced, maxTurn]);

  // Smooth 60fps progress loop
  useEffect(() => {
    if (!playing || !traces) return;
    let raf = 0;
    let last = performance.now();
    const rate = maxTurn / DURATION_MS;

    const tick = (now: number) => {
      const dt = Math.min(400, now - last);
      last = now;
      const next = Math.min(maxTurn, progressRef.current + dt * rate);
      progressRef.current = next;
      setBars(next);

      const nextTurn = Math.min(maxTurn, Math.floor(next + 0.0001));
      setTurn((prev) => (prev === nextTurn ? prev : nextTurn));

      if (next < maxTurn) {
        raf = requestAnimationFrame(tick);
      } else {
        setPlaying(false);
      }
    };

    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [playing, traces, maxTurn, maxTurnA, maxTurnC]);

  const done = turn >= maxTurn;

  // Auto-advance to the next recorded FastAPI task after holding on the settled PASS/FAIL result
  useEffect(() => {
    if (!done || !autoAdvance || reduced || !traces || !inView) return;
    const timer = window.setTimeout(() => {
      setTaskIdx((idx) => (idx + 1) % TASKS.length);
      setRunNonce((n) => n + 1);
      progressRef.current = 0;
      setTurn(0);
      setPlaying(true);
    }, HOLD_BEFORE_NEXT_MS);
    return () => window.clearTimeout(timer);
  }, [done, autoAdvance, reduced, traces, inView]);

  useEffect(() => {
    setBars(progressRef.current);
  }, [taskId, traces, done, runNonce]);

  const task = p3.tasks.find((t) => t.id === taskId);

  const selectTask = (idx: number) => {
    setTaskIdx(idx);
    setRunNonce((n) => n + 1);
    const id = TASKS[idx].id;
    const nextMax = Math.max(traces?.[`${id}__A`]?.maxTurn ?? 30, traces?.[`${id}__C`]?.maxTurn ?? 30);
    if (reduced) {
      progressRef.current = nextMax;
      setTurn(nextMax);
      setPlaying(false);
    } else {
      progressRef.current = 0;
      setTurn(0);
      setAutoAdvance(true);
      setPlaying(true);
    }
  };

  const onReplayOrToggle = () => {
    if (done) {
      setRunNonce((n) => n + 1);
      progressRef.current = 0;
      setTurn(0);
      setBars(0);
      setAutoAdvance(true);
      setPlaying(true);
    } else if (playing) {
      setAutoAdvance(false);
      setPlaying(false);
    } else {
      setAutoAdvance(true);
      setPlaying(true);
    }
  };

  const resetKey = `${taskId}-${runNonce}`;

  return (
    <div ref={wrapRef} className="min-w-0">
      <div className="flex">
        <Segmented
          emphasis="surface"
          label="Recorded FastAPI fixes"
          value={taskId}
          onChange={(id) => selectTask(TASKS.findIndex((t) => t.id === id))}
          options={TASKS.map((t) => ({ value: t.id, label: t.label }))}
        />
      </div>
      <div className="mt-4 flex items-start justify-between gap-4">
        <p className="min-h-[1.6em] text-[13.5px] leading-[1.6] text-ink-2">{task ? renderInlineCode(task.title) : null}</p>
        <button
          type="button"
          disabled={!traces}
          onClick={onReplayOrToggle}
          className="-my-1 -mr-2 inline-flex h-8 shrink-0 items-center gap-1.5 rounded-[7px] px-2 text-[13px] font-medium text-ink-2 transition-colors hover:bg-subtle hover:text-ink"
        >
          {playing ? <PauseIcon size={10} /> : done ? <RestartIcon size={11} /> : <PlayIcon size={10} className="translate-x-[0.5px]" />}
          <span>{playing ? 'Pause' : done ? 'Replay' : 'Play'}</span>
        </button>
      </div>

      <div className="mt-6 grid gap-10 md:grid-cols-2 md:gap-12">
        {!traces || !A || !C ? (
          <>
            <div className="h-[352px]" />
            <div className="h-[352px]" />
          </>
        ) : (
          <>
            <TracePane title="Standard tools" trace={A} turn={turn} playing={playing} isZeroGrep={false} barRef={barARef} resetKey={resetKey} />
            <TracePane title="With ZeroGrep" trace={C} turn={turn} playing={playing} isZeroGrep barRef={barCRef} resetKey={resetKey} />
          </>
        )}
      </div>
    </div>
  );
}
