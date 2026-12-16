import { useRef, useState, type KeyboardEvent } from 'react';
import { CopyButton } from '../components/CopyButton';
import { AgentIcon, SubQMark } from '../components/icons';
import type { AgentId } from '../lib/mcp';

export type PrebuiltHarness = {
  id: AgentId;
  name: string;
  /** What the Copy button copies: a shell command, or a config file for agents without one. */
  text: string;
  html: string;
  /** Set when the text belongs in a file. */
  file?: string;
  deepLink?: { label: string; href: string };
};

export function InstallDock({ harnesses }: { harnesses: PrebuiltHarness[] }) {
  const [active, setActive] = useState<AgentId>(harnesses[0].id);
  const tabs = useRef<Record<string, HTMLButtonElement | null>>({});
  const harness = harnesses.find((h) => h.id === active) ?? harnesses[0];

  const onKeyDown = (e: KeyboardEvent<HTMLButtonElement>) => {
    const i = harnesses.findIndex((h) => h.id === active);
    const n = harnesses.length;
    const next = { ArrowRight: (i + 1) % n, ArrowLeft: (i - 1 + n) % n, Home: 0, End: n - 1 }[e.key];
    if (next === undefined) return;
    e.preventDefault();
    setActive(harnesses[next].id);
    tabs.current[harnesses[next].id]?.focus();
  };

  return (
    <div className="min-w-0">
      <div className="overflow-hidden rounded-[12px] border border-line bg-surface shadow-[0_1px_2px_rgba(15,17,21,0.03),0_8px_24px_-12px_rgba(15,17,21,0.08)]">
        <div role="tablist" aria-label="Coding agent" className="grid grid-cols-5 gap-1 border-b border-line p-1.5">
          {harnesses.map((h) => {
            const on = h.id === active;
            return (
              <button
                key={h.id}
                ref={(el) => {
                  tabs.current[h.id] = el;
                }}
                id={`agent-tab-${h.id}`}
                type="button"
                role="tab"
                title={h.name}
                aria-label={h.name}
                aria-selected={on}
                aria-controls="agent-install-panel"
                tabIndex={on ? 0 : -1}
                onClick={() => setActive(h.id)}
                onKeyDown={onKeyDown}
                className={`flex h-10 items-center justify-center rounded-[7px] transition-colors duration-150 ${
                  on ? 'bg-subtle' : 'hover:bg-subtle/60'
                }`}
              >
                <AgentIcon id={h.id} size={19} />
              </button>
            );
          })}
        </div>

        <div
          id="agent-install-panel"
          role="tabpanel"
          aria-labelledby={`agent-tab-${harness.id}`}
          className="min-h-[125px] min-w-0 py-[22px] pr-4 pl-5 text-left sm:pr-5 sm:pl-6"
        >
          {harness.file ? (
            <div className="-mt-1.5 mb-3 flex items-center gap-3">
              {harness.deepLink ? (
                <a
                  href={harness.deepLink.href}
                  className="inline-flex h-8 shrink-0 items-center gap-2 rounded-[7px] bg-ink ps-2.5 pe-3 text-[13px] font-medium text-canvas transition-colors duration-150 hover:bg-ink/85"
                >
                  <AgentIcon id={harness.id} size={14} className="fill-canvas" />
                  {harness.deepLink.label}
                </a>
              ) : null}
              <p className="min-w-0 flex-1 text-[13px] text-ink-2">
                {harness.deepLink ? 'or add this to ' : 'Add this to '}
                <code className="text-[12.5px] whitespace-nowrap text-ink">{harness.file}</code>
              </p>
              <CopyButton quiet text={harness.text} label={harness.file} />
            </div>
          ) : null}
          <div className="flex items-start gap-3">
            <div className="shiki-wrap min-w-0 flex-1 max-sm:[mask-image:linear-gradient(to_right,#000_calc(100%-28px),transparent)] max-sm:[&_code]:pr-7 [&_pre]:no-scrollbar" dangerouslySetInnerHTML={{ __html: harness.html }} />
            {harness.file ? null : <CopyButton quiet text={harness.text} label={`${harness.name} command`} className="-mt-1.5" />}
          </div>
        </div>
      </div>

      <p className="mt-3.5 text-center text-[13px] text-ink-2">
        Needs a{' '}
        <a
          href="https://console.subq.ai"
          target="_blank"
          rel="noreferrer"
          className="whitespace-nowrap underline decoration-line-strong underline-offset-3 hover:text-ink"
        >
          <SubQMark className="mr-[0.32em] ml-[0.08em] inline-block size-[0.86em] align-[-0.08em]" />
          SubQ API key
        </a>{' '}
        in <code className="text-[12.5px]">SUBQ_API_KEY</code>.
      </p>
    </div>
  );
}
