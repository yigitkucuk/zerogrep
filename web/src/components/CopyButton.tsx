import { useEffect, useRef, useState } from 'react';
import { CheckIcon, CopyIcon } from './icons';

export function CopyButton({
  text,
  label = 'Copy',
  className = '',
  quiet = false,
}: {
  text: string;
  label?: string;
  className?: string;
  /** Icon only, no border. */
  quiet?: boolean;
}) {
  const [copied, setCopied] = useState(false);
  const timer = useRef<number>(0);

  useEffect(() => () => window.clearTimeout(timer.current), []);

  const onCopy = async () => {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      const legacyCopy = (document as unknown as { execCommand?: (cmd: string) => boolean }).execCommand;
      legacyCopy?.call(document, 'copy');
      ta.remove();
    }
    setCopied(true);
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setCopied(false), 1600);
  };

  return (
    <button
      type="button"
      onClick={onCopy}
      aria-label={copied ? 'Copied to clipboard' : `Copy ${label}`}
      title={quiet ? (copied ? 'Copied' : 'Copy') : undefined}
      className={`inline-flex shrink-0 items-center font-medium transition-[background-color,border-color,color,transform] duration-150 active:scale-[0.97] ${
        quiet ? 'size-8 justify-center rounded-[7px]' : 'h-7 gap-1.5 rounded-[5px] border px-2.5 text-[12px]'
      } ${
        quiet
          ? copied
            ? 'text-ok'
            : 'text-ink-2 hover:bg-subtle hover:text-ink'
          : copied
          ? 'border-ok/35 bg-ok-tint text-ok'
          : 'border-line-strong bg-surface text-ink-2 hover:border-ink/30 hover:text-ink'
      } ${className}`}
    >
      <span className="relative grid size-3.5 place-items-center" aria-hidden="true">
        <span className={`col-start-1 row-start-1 transition-opacity duration-150 ${copied ? 'opacity-0' : 'opacity-100'}`}>
          <CopyIcon size={quiet ? 15 : 13} />
        </span>
        <span className={`col-start-1 row-start-1 transition-opacity duration-150 ${copied ? 'opacity-100' : 'opacity-0'}`}>
          <CheckIcon size={quiet ? 15 : 13} />
        </span>
      </span>
      {quiet ? null : <span>{copied ? 'Copied' : 'Copy'}</span>}
    </button>
  );
}
