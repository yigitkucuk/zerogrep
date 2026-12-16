import { createHighlighter, type Highlighter } from 'shiki';

let cached: Promise<Highlighter> | null = null;

function getHighlighter() {
  if (!cached) {
    cached = createHighlighter({
      themes: ['github-light'],
      langs: ['bash', 'json', 'toml'],
    });
  }
  return cached;
}

export async function highlightCode(code: string, lang: 'bash' | 'json' | 'toml'): Promise<string> {
  const hl = await getHighlighter();
  return hl.codeToHtml(code, {
    lang,
    theme: 'github-light',
  });
}
