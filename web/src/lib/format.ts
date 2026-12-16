// Number formatting. Rounds on the exact binary value (like Python's format()), so every figure
// matches the README tables rendered from the same results/*.json.

const NBSP = ' ';
export const MINUS = '−';

function group(intPart: string): string {
  return intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
}

export function fixed(x: number, digits: number): string {
  const s = Math.abs(x).toFixed(digits);
  const [i, f] = s.split('.');
  const body = f ? `${group(i)}.${f}` : group(i);
  return x < 0 && Number(s) !== 0 ? `${MINUS}${body}` : body;
}

type Num = number | null | undefined;
const ok = (x: Num): x is number => typeof x === 'number' && Number.isFinite(x);

/** ratio (0–1) → "89.0%" */
export const pct = (x: Num, d = 1) => (ok(x) ? `${fixed(x * 100, d)}%` : '—');
/** already a percentage (0–100) → "99.99%" */
export const pctOf = (x: Num, d = 1) => (ok(x) ? `${fixed(x, d)}%` : '—');
export const dec = (x: Num, d = 3) => (ok(x) ? fixed(x, d) : '—');
export const usd = (x: Num, d = 4) => (ok(x) ? `$${fixed(x, d)}` : '—');
export const secs = (x: Num, d = 1) => (ok(x) ? `${fixed(x, d)}${NBSP}s` : '—');
export const int = (x: Num) => (ok(x) ? fixed(x, 0) : '—');
export const times = (x: Num, d = 1) => (ok(x) ? `${fixed(x, d)}×` : '—');
export const millions = (x: Num, d = 2) => (ok(x) ? `${fixed(x / 1e6, d)}M` : '—');
export const thousands = (x: Num, d = 0) => (ok(x) ? `${fixed(x / 1e3, d)}K` : '—');

export const ciRange = (ci: number[] | null | undefined, f: (x: number) => string) =>
  ci && ci.length === 2 ? `${f(ci[0])}–${f(ci[1])}` : null;

export function shortDate(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return new Intl.DateTimeFormat('en-US', { year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC' }).format(d);
}

export const pad2 = (n: number) => String(n).padStart(2, '0');
