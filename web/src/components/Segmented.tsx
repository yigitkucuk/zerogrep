export type SegOption<T extends string> = {
  value: T;
  label: string;
  title?: string;
};

/**
 * Crisp Cognition-style segmented toggle ([Log | Linear], metric switches).
 */
export function Segmented<T extends string>({
  options,
  value,
  onChange,
  label,
  emphasis = 'ink',
}: {
  options: SegOption<T>[];
  value: T;
  onChange: (v: T) => void;
  label: string;
  emphasis?: 'ink' | 'surface';
}) {
  return (
    <div
      role="group"
      aria-label={label}
      className="inline-flex no-scrollbar max-w-full items-center overflow-x-auto rounded-[7px] border border-line bg-subtle p-[2px]"
    >
      {options.map((opt) => {
        const active = opt.value === value;
        const activeCls =
          emphasis === 'ink'
            ? 'bg-ink text-canvas'
            : 'bg-surface text-ink shadow-[0_1px_2px_rgba(15,17,21,0.06)]';
        return (
          <button
            key={opt.value}
            type="button"
            title={opt.title}
            aria-pressed={active}
            onClick={() => onChange(opt.value)}
            className={`h-[27px] shrink-0 whitespace-nowrap rounded-[5px] px-2.5 text-[12.5px] font-medium transition-colors duration-150 active:scale-[0.98] ${
              active ? activeCls : 'text-ink-2 hover:text-ink'
            }`}
          >
            {opt.label}
          </button>
        );
      })}
    </div>
  );
}
