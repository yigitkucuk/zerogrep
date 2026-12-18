# ZeroGrep Design System (`DESIGN.md`)

Unified agentic design specification for ZeroGrep’s web interfaces, figures, and technical reports. Load this file before authoring or modifying any file inside `web/src/` (or any future surface using this system).

This system synthesizes rules from:
- Emil Kowalski (`emilkowalski/skills`: `emil-design-eng`, `animate`, `choreograph`, `fix-layout-shift`, `review-animations`, `learn-taste`)
- Jakub Krehel (`jakubkrehel/skills`: `better-typography`, `better-colors`, `better-layout`, `better-motion`, `better-ui`, `better-writing`)
- Ibelick (`ibelick/ui-skills`: quiet editorial `DESIGN.md` contract)
- Dammyjay93 (`interface-design`: domain exploration, single depth strategy, deslop checks)
- `pbakaus/impeccable` (craft floor, refusal of generic SaaS scaffolds)
- Cognition’s FrontierCode 2.0 research-report layout (warm archival paper, architectural hairline rails, top viewport ticks, serif/sans/mono hierarchy, sharp rectangular tabs, glyph-dithered duotone top canvas)

---

## 1. Domain & Intent

- **Domain:** Byte-stable repository serialization, KV-cache prefix retention, append-only unified diffs, static disk/AST verification, empirical code-localization benchmarks, MCP tool calls.
- **Reader:** A systems researcher, coding-agent engineer, or benchmark reviewer evaluating whether ZeroGrep’s claims hold up and whether to attach it to an agent via `uvx`.
- **Primary task:** Verify the headline localization scores, inspect the ablations and caveats, run or copy the MCP install command.
- **Physical world & register:** A frontier developer-tools startup — sharp, quiet, and technically exact, with editorial display type on warm archival paper and zero marketing bloat. Not an academic paper (no abstract, figure/table numbering, or BibTeX), while keeping NeurIPS/ICLR prose discipline (falsifiable claims, exact sample sizes, disclosed caveats, zero hype).
- **Signature elements:**
  1. **Duotone glyph-dither top field (`field.js`):** Procedural Canvas 2D simulation of ZeroGrep’s five prefix tiers, micro-telemetry histograms, retention curve, and right-edge append-only diff pulse, passed through a 4×4 Bayer glyph-dither stage, cerulean duotone ramp, spring-damped pointer wake, and whisper-quiet `blobTracking` corner-bracket reticles. Fades into `--bg-page` with a multi-stop eased mask.
  2. **Architectural vertical rails & fixed top ticks:** Full-height `1px` `--line-rail` hairlines framing the centered reading column and outer breakout bounds, anchored by fixed `2px × 8px` `--line-tick` marks pinned to the top viewport edge.
  3. **Serif/sans/mono product triad:** Fixed 48pt display serif (`Newsreader Display`) for `h1`; crisp neo-grotesk (`Geist Variable`) for body prose, `h2`/`h3`, navigation, controls, and chart labels; monospace (`Geist Mono Variable`) strictly for metadata, dates, code, paths, identifiers, and numeric indices.
  4. **Sharp-cornered rectangular controls with `clip-path` swipe tabs:** `0px` radius tab strips whose active inverse layer transitions across tabs via `clip-path: inset(...)` rather than desynchronized per-tab color fades.
  5. **Booktabs empirical tables:** Horizontal rules only (`--line-strong` for top/header/bottom, `--line-subtle` for rows, zero vertical grid clutter), `--bg-accent-subtle` column band reserved for ZeroGrep, and `tabular-nums` alignment on every numeric column.

### Rejected Defaults
- Centered marketing headlines over 3-column icon cards -> centered `680px` editorial column with strictly left-aligned text (`text-align: start`).
- Generic purple/neon dark-mode gradients -> warm archival paper (`--bg-page`) with ZeroGrep’s refined cerulean-cobalt accent occupying ~10% of the visual field.
- Rounded `12px` drop-shadow cards on every block -> flat tinted surfaces (`--bg-tint`) and hairline rules (`--line-subtle`); `--shadow-float` is reserved exclusively for floating hover tooltips.
- Eyebrow/kicker pills above headings -> direct, outcome-led product headings paired with crisp two-sentence technical proof.

---

## 2. Surfaces & Depth

Commit to **one** depth strategy: flat tonal surfaces and hairline rules for inline structure; `--shadow-float` exclusively for floating tooltips.

| Token | Value (sRGB) | Role |
| --- | --- | --- |
| `--bg-page` | `oklch(0.972 0.0025 80)` (`#f7f6f4`) | Primary page canvas |
| `--bg-sheet` | `oklch(1 0 0)` (`#ffffff`) | Floating tooltips, video canvas |
| `--bg-tint` | `oklch(0.14 0.006 255 / 0.032)` | Code blocks, callout ledger, inactive tab track |
| `--bg-tint-hover` | `oklch(0.14 0.006 255 / 0.056)` | Hover fill on tinted surfaces |
| `--bg-inverse` | `oklch(0.14 0.006 255)` (`#08090c`) | Active rectangular tab fill, primary solid button |
| `--bg-accent-subtle` | `oklch(0.962 0.014 254)` (`#ebf3fd`) | ZeroGrep table column highlight |
| `--line-rail` | `oklch(0.14 0.006 255 / 0.065)` | Full-height vertical architectural rails |
| `--line-subtle` | `oklch(0.14 0.006 255 / 0.11)` | Standard borders, row rules, dividers |
| `--line-strong` | `oklch(0.14 0.006 255 / 0.26)` | Booktabs top/header rules, chart baselines |
| `--line-media` | `oklch(0 0 0 / 0.1)` | Pure-black `1px` inset outline on video/images (`outline-offset: -1px`) |

- **Never** mix `oklch()` with stray hex literals in component CSS. Reference semantic tokens only (never `--cerulean-500` or `--mineral-750` directly in components).
- **Always** pair `box-shadow` rings on floating elements with `border: 1px solid transparent` so Windows `forced-colors` mode preserves the edge.
- **Never** place a vertical accent stripe on one side of a boxed card.
- **Never** use nested cards or decorative `backdrop-filter` blur.
- **Always** keep radii sharp: `--radius-none` (`0px`) on containers, tabs, and tables; `--radius-xs` (`2px`) maximum on micro-controls or tooltips.

---

## 3. Color & Verified Contrast

All primitives are verified inside sRGB gamut; `--cerulean-500` and `--cerulean-600` receive a subtle Display-P3 chroma lift inside `@media (color-gamut: p3)`.

| Foreground | Background | Ratio | Standard |
| --- | --- | --- | --- |
| `--ink-primary` (`#08090c`) | `--bg-page` (`#f7f6f4`) | 18.36:1 | WCAG AAA |
| `--ink-secondary` (`#424549`) | `--bg-page` (`#f7f6f4`) | 8.85:1 | WCAG AAA |
| `--ink-tertiary` (`#606368`) | `--bg-page` (`#f7f6f4`) | 5.53:1 | WCAG AA |
| `--ink-accent` (`#0d5bb2`) | `--bg-page` (`#f7f6f4`) | 6.12:1 | WCAG AA |
| `--ink-accent` (`#0d5bb2`) | `--bg-accent-subtle` (`#ebf3fd`) | 5.95:1 | WCAG AA |
| `--ink-accent` (`#0d5bb2`) | `--bg-sheet` (`#ffffff`) | 6.46:1 | WCAG AA |
| `--ink-accent-hover` (`#084489`) | `--bg-page` (`#f7f6f4`) | 8.78:1 | WCAG AAA |
| `--ink-on-accent` (`#ffffff`) | `--bg-accent-solid` (`#1373d8`) | 4.72:1 | WCAG AA |
| `--status-pass` (`#156a3e`) | `--bg-page` (`#f7f6f4`) | 6.10:1 | WCAG AA |
| `--status-fail` (`#bf1825`) | `--bg-page` (`#f7f6f4`) | 5.75:1 | WCAG AA |

- `--ink-muted` (`#898c90`) is restricted to disabled states and non-essential glyphs (e.g., missed-cell dashes paired with `aria-label="Missed"`). Never use it for readable body copy or labels.
- One accent hue (cerulean-cobalt, 252–256°). Status hues (`--status-pass` at 155°, `--status-fail` at 25°) sit >90° away and are never the sole carrier of meaning (always paired with text or an icon).
- Never use gradient text or zero-offset colored glow halos.

---

## 4. Typography

Three self-hosted variable fonts in `web/public/fonts/` (zero external CDN dependency):
- `--font-serif`: `Newsreader Display` (fixed 48pt display optical size, weight `400` normal `22 KB` + italic `24 KB`, paired with metric-matched `Newsreader Fallback`)
- `--font-sans`: `Geist Variable` (`100..900`)
- `--font-mono`: `Geist Mono Variable` (`100..900`)

| Role | Family | Size | Weight | Line-height | Tracking |
| --- | --- | --- | --- | --- | --- |
| Display (`h1`) | `--font-serif` | `clamp(2.25rem, 1.5rem + 2.4vw, 3.25rem)` | `400` | `1.08` | `-0.03em` |
| Section (`h2`) | `--font-sans` | `clamp(1.5rem, 1.25rem + 0.75vw, 1.875rem)` | `500` | `1.2` | `-0.024em` |
| Subsection (`h3`) | `--font-sans` | `1.0625rem` | `500` | `1.28` | `-0.01em` |
| Body (`p`) | `--font-sans` | `0.96875rem` (15.5px) | `400` | `1.58` | `0` |
| UI / Nav / Table | `--font-sans` | `0.875rem` | `400` / `500` | `1.4` | `-0.005em` |
| Caption / Note | `--font-sans` | `0.8125rem` | `400` | `1.5` | `0` |
| Metadata / Code | `--font-mono` | `0.75rem` / `0.78125rem` | `400` | `1.6` | `0` (`0.04em` if uppercase) |

- Apply `-webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale;` **once** on `html`, never on individual components.
- Use CSS properties (`font-weight`, `font-variant-numeric: tabular-nums`), not raw `font-variation-settings` / `font-feature-settings`. Keep `font-optical-sizing: auto`.
- Always use unitless `line-height`, `em` tracking, and `rem` sizes for body/text.
- Never use weight below `400` on text under `18px`.
- Apply `text-wrap: balance` on `h1, h2, h3` and `text-wrap: pretty` on `p` and `figcaption`.
- Apply `font-variant-numeric: tabular-nums` to all numeric scores, table columns, counters, timers, and chart ticks. Leave prose numerals proportional.
- Store strings in natural case; apply `text-transform` in CSS only. Use typographic punctuation in prose (`’`, `“`, `”`, `–`, `−`, `×`, `…`, non-breaking space before units like `26\u00a0s`). Code keeps straight quotes.
- Never apply `user-select: none` to text containers or layout roots.

---

## 5. Layout & Spacing

- Base unit: `4px` (`0.25rem`).
- **Centered content, left-aligned text:** Every prose block is centered inside `--measure-prose` (`680px`, `~66–72ch`) with `text-align: start`. Section divider hairlines render via `.section-divider::before` strictly inside the `680px` content box. Wide figures, tables, and the side-by-side trace replay center inside `--measure-figure` (`800px`, expanding to `848px` at `>= 100rem`) and break out symmetrically from the prose column.
- **Navigation rail & top datum:** On viewports `>= 1280px` (`80rem`), outer architectural rails frame the layout and a sticky left index rail (`--rail-width: 132px`) sits on the shared `--hero-top` (`64px`) datum alongside the hero `h1` without shifting the centered column off-center. On `< 1280px`, a sticky hairline top bar (`--topbar-height: 52px` plus a `36px` / `42px` coarse-pointer section strip) aligns to `--measure-prose` (`680px`) and replaces the rail; `.hero` top padding tightens accordingly.
- Set `scroll-padding-block-start` on `html` to clear the full sticky top bar on `< 1280px` (`calc(var(--topbar-total) + env(safe-area-inset-top) + 1.25rem)`) and `2.5rem` on `>= 1280px`.
- Always use `width: 100%` (never `100vw`) and `min-height: 100dvh` (never `100vh`).
- Always use `min-width: 0` on flex children holding text, `minmax(0, 1fr)` on fluid grid tracks, and `flex-shrink: 0` on icons/SVGs.
- Never reserve less space than media/widgets occupy: the 16:9 launch film uses `aspect-ratio: 16 / 9`, copy buttons hold a fixed width so swapping `Copy` -> `Copied` causes zero layout shift, and tab strips never bold-shift neighbors.
- More space above a heading than below it (`margin-block-start: var(--space-16)` to `var(--space-20)` above `h2`; `var(--space-4)` below).

---

## 6. Motion & Interactivity

Every animation must answer: *how often is it seen, and what is its purpose?*

| Element | Frequency | Purpose | Tool | Properties | Curve | Duration |
| --- | --- | --- | --- | --- | --- | --- |
| Top glyph-dither field | Continuous (hero) | Ambient identity & domain visual | Canvas 2D (5 batched `fill()` calls) | Pre-computed LUTs + Bayer dither + spring pointer | Damped spring (`k=0.085, d=0.76`) | 24 fps idle / 48 fps pointer; pauses off-screen / hidden; deferred via `requestIdleCallback` |
| Hero initial entrance | Once per visit | Reading-order hierarchy | CSS keyframe (`both`) | `opacity`, `transform` | `--ease-out` | `420ms`, non-uniform `0 / 60 / 110ms` stagger |
| Button press (`:active`) | High | Tactile feedback | CSS transition | `transform` (`scale(0.97)`) | `--ease-out` | `150ms` (excluded when `:disabled`) |
| Tab active indicator | Medium | Spatial state change | CSS transition | `clip-path` | `--ease-out` | `200ms` (interruptible) |
| Copy / Check icon swap | Low | State confirmation | CSS transition | `opacity`, `transform`, `filter: blur(2px)` | `--ease-out` | `220ms` (both icons in DOM) |
| Hover tooltip | High (adjacent) | Data inspection | CSS transition | `opacity`, `transform` (`scale(0.96)` -> `1`) | `--ease-out` | `140ms`; `0ms` when `[data-instant]` |
| Chart bar / line reveal | Once on scroll | Data legibility | CSS transition / `stroke-dashoffset` | `transform: scaleY()`, `stroke-dashoffset`, `opacity` | `--ease-out` | `520ms` bars (`0.02` min), `520ms` line |
| Replay progress bar | Active playback | Time/turn progress | Direct rAF `style.transform` | `transform: scaleX()` | `linear` | `7.6s` per task |
| Replay trace step | Active playback | Causal turn sequence | CSS keyframe (`both`) | `opacity`, `transform` (`translateY(6px)`) | `--ease-out` | `260ms` |

### Hard Motion Rules
- **Never** write `transition: all`. Name exact properties.
- **Never** use `ease-in` on entering or interactive UI elements.
- **Never** animate from `scale(0)`. Use `scale(0.95–0.98)` + `opacity: 0`.
- **Never** exceed `300ms` on standard UI transitions (data reveals and one-shot hero entrances are the documented exceptions).
- **Never** animate keyboard-initiated repeat actions (arrow-key tab switching snaps tab indicator cleanly; focus rings snap).
- **Always** gate `:hover` styles behind `@media (hover: hover) and (pointer: fine)`.
- **Always** use `-webkit-tap-highlight-color: transparent` on custom-pressed controls.
- **Always** collapse choreography under `@media (prefers-reduced-motion: reduce)`: drop transforms and stagger delays, retain gentle opacity fades (`180ms ease`), and render the hero canvas and replay in a crisp settled static frame.
- **Never** drive child transforms via a CSS custom property updated per frame on a parent; write `element.style.transform` directly on the target element.

---

## 7. Copy & Voice (NeurIPS / ICLR Standard)

Write as a serious frontier AI product team — combining product clarity with NeurIPS/ICLR rigor:
- **Direct, measured, falsifiable.** State the claim, the dataset/sample size, the baseline, and the exact scope in one sentence.
- **Disclose caveats alongside results.** Separate localization from patch generation. Distinguish published paper numbers (not rerun) from controlled same-model runs. Flag single-run measurements (`n = 1`) and ties transparently.
- **Banned vocabulary & AI tells:** Never write *delve, unleash, supercharge, revolutionize, game-changer, seamless, effortless, unlock, empower, cutting-edge, next-generation, paradigm shift, blazingly fast, effortlessly, harness, leverage (as filler), robust (as filler), holistic, elevate, transform (as hype)*. Zero exclamation marks. Zero emojis in UI labels or task headings (strip leading emoji glyphs from upstream PR titles before display).
- **Punctuation discipline:** Avoid gratuitous em-dashes in prose. Prefer periods, commas, colons, and parentheses.
- **Terminology inventory (one term per concept):**
  - *repository* (use `repo` only inside code, paths, or compact axis labels where width forces it)
  - *prefix cache* / *diff tail* / *Repo RAM*
  - *Acc@1*, *Acc@5*, *Acc@10*, *Line F1*, *File F1*, *Macro F1*, *TTFT*
  - *standard tools* (never swap randomly with "baseline agent" or "vanilla")
  - *with ZeroGrep* (never swap randomly with "ZeroGrep-enabled")
- **Controls & links:** Verb-first button labels (`Copy`, `Play`, `Pause`, `Replay`, `Skip to end`, `Add to Cursor`). Links name their destination (`Full benchmark tables`, `Methodology notes`, `Download MP4`), never `Click here` or bare `Learn more`. Sentence case across all headings, tabs, buttons, and table headers.

---

## 8. File Map & Data Sync

```text
web/
  src/
    DESIGN.md       # This specification
    tokens.css      # Primitives + semantic tokens (oklch, P3 lift, motion)
    system.css      # Fonts, layout, architectural rails, components
    field.js        # Duotone glyph-dither + blob-tracking top canvas
    vendors.js      # Official vendor & benchmark brand marks
    charts.js       # Unified chart & Pareto scatter primitives
    app.js          # Vanilla JS interactivity (tabs, charts, replay, copy, scrollspy)
    index.html      # Primary product & benchmark landing page (with SSR placeholders)
    system.html     # Live design-system specimen & token check
    data/           # Synced benchmarks.json & traces.json
  data/             # Reference leaderboards (ReviewBench, ContextBench, agent runs)
  public/
    fonts/          # Self-hosted Newsreader, Geist, Geist Mono variable woff2
    assets/         # Standalone favicon, responsive posters, launch MP4, og.png
    robots.txt      # AI-crawler-friendly crawl policy
    sitemap.xml     # XML sitemap
    llms.txt        # Concise LLM-readable summary (auto-generated)
    llms-full.txt   # Full LLM-readable reference (auto-generated)
  scripts/
    sync-results.mjs # Syncs ../results/*.json -> src/data/ + public/llms*.txt
    build.mjs       # Zero-dep Node build -> web/dist/ (inline CSS, hashed JS, SSR HTML)
```

Run `cd web && npm run build` (or `make web-build`) to sync live JSON, pre-render SSR fallbacks, minify/bundle assets, and emit `web/dist/`. Zero npm dependencies required.
