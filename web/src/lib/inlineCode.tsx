import type { ReactNode } from 'react';

export function renderInlineCode(text: string): ReactNode {
  const cleaned = text.replace(/^\p{Extended_Pictographic}\uFE0F?\s*/u, '');
  const parts = cleaned.split(/(`[^`]+`)/g);
  if (parts.length === 1) return cleaned;

  return parts.map((part, i) => {
    if (part.startsWith('`') && part.endsWith('`') && part.length > 2) {
      return (
        <code key={i} className="font-mono text-[0.94em] text-ink">
          {part.slice(1, -1)}
        </code>
      );
    }
    return <span key={i}>{part}</span>;
  });
}
