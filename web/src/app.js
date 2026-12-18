/*
 * ZeroGrep — Standalone Product Page Interactivity (app.js)
 * Pure vanilla JS. Reads live repo benchmark & trace data from window.ZG_DATA.
 */
(function () {
  'use strict';

  const ZG = window.ZG_DATA;
  if (!ZG) return;
  const data = ZG.benchmarks;
  const traces = ZG.traces;
  const agentRuns = ZG.agentRuns;
  const leaderboard = ZG.contextbenchLeaderboard;
  const reviewbench = ZG.reviewbench;

  const REPO_URL = data.repoUrl || 'https://github.com/yigitkucuk/zerogrep';
  const GIT_SOURCE = `git+${REPO_URL}`;
  const NBSP = '\u00a0';
  const MINUS = '−';

  const reducedMQ = window.matchMedia('(prefers-reduced-motion: reduce)');
  const isReduced = () => reducedMQ.matches;

  /* -------------------------------------------------------------------------
   * Formatting & helpers (parity with web/src/lib/format.ts)
   * ---------------------------------------------------------------------- */
  const ok = (x) => typeof x === 'number' && Number.isFinite(x);
  const group = (s) => s.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  function fixed(x, d) {
    const p = 10 ** d;
    const rounded = Math.round(Math.abs(x) * p + 1e-9) / p;
    const s = rounded.toFixed(d);
    const [i, f] = s.split('.');
    const body = f ? `${group(i)}.${f}` : group(i);
    return x < 0 && Number(s) !== 0 ? `${MINUS}${body}` : body;
  }
  const pct = (x, d = 1) => (ok(x) ? `${fixed(x * 100, d)}%` : '—');
  const pctOf = (x, d = 1) => (ok(x) ? `${fixed(x, d)}%` : '—');
  const usd = (x, d = 4) => (ok(x) ? `$${fixed(x, d)}` : '—');
  const secs = (x, d = 1) => (ok(x) ? `${fixed(x, d)}${NBSP}s` : '—');
  const int = (x) => (ok(x) ? fixed(x, 0) : '—');
  const times = (x, d = 1) => (ok(x) ? `${fixed(x, d)}×` : '—');
  const hundred = (x) => Math.round(x * 1000 + 1e-9) / 10;
  const ciRange = (ci, f) => (ci && ci.length === 2 ? `${f(ci[0])}–${f(ci[1])}` : null);
  const plural = (n, one, many) => (new Intl.PluralRules('en').select(n) === 'one' ? one : many);
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const stripLeadingEmoji = (s) => String(s).replace(/^[\p{Extended_Pictographic}\uFE0F\u200D\s]+/u, '').trim();

  function renderInlineCode(str) {
    return stripLeadingEmoji(str)
      .split(/(`[^`]+`)/g)
      .map((part) => (part.startsWith('`') && part.endsWith('`')
        ? `<code class="inline-code">${esc(part.slice(1, -1))}</code>`
        : esc(part)))
      .join('');
  }

  /* -------------------------------------------------------------------------
   * Inline SVG marks (exact brand geometry)
   * ---------------------------------------------------------------------- */
  function zgMarkSvg(size = 16, contour = true, cls = '') {
    const pad = contour ? 0.9 : 0;
    const w = 20 + 2 * pad;
    const h = 24 + 2 * pad;
    const body = 'M10 0 20 5.86V18.14L10 24 0 18.14V5.86ZM10 4.7 5.99 12 10 19.3 14.01 12Z';
    const f1 = contour ? '#E9ECF1' : '#D3E6FC';
    const f2 = contour ? '#D3D8E0' : '#A8CEF8';
    return `<svg width="${((size * w) / h).toFixed(2)}" height="${size}" viewBox="${-pad} ${-pad} ${w} ${h}" aria-hidden="true" class="${cls}">`
      + `<path fill-rule="evenodd" d="${body}" fill="#FFFFFF"/>`
      + `<path d="M10 0V4.7L3.4 7.82ZM0 5.86 3.4 7.82 5.99 12 3.4 16.18ZM20 18.14 16.6 16.18 14.01 12 16.6 7.82ZM10 24V19.3L16.6 16.18Z" fill="${f1}"/>`
      + `<path d="M10 0 0 5.86 3.4 7.82ZM10 0 20 5.86 16.6 7.82ZM10 24 0 18.14 3.4 16.18ZM10 24 20 18.14 16.6 16.18Z" fill="${f2}"/>`
      + (contour ? `<path d="${body}" fill="none" stroke="#08090C" stroke-width="1.5" stroke-linejoin="round"/>` : '')
      + '</svg>';
  }

  function agentIconSvg(id, size = 15, cls = '') {
    const base = `width="${size}" height="${size}" aria-hidden="true"`;
    const colorCls = `class="agent-tab-icon ${cls}"`;
    const monoCls = `class="agent-tab-icon agent-tab-mono ${cls}"`;
    if (id === 'claude') {
      return `<svg ${base} ${colorCls} viewBox="0 0 24 24" fill="#D97757"><path d="m4.7144 15.9555 4.7174-2.6471.079-.2307-.079-.1275h-.2307l-.7893-.0486-2.6956-.0729-2.3375-.0971-2.2646-.1214-.5707-.1215-.5343-.7042.0546-.3522.4797-.3218.686.0608 1.5179.1032 2.2767.1578 1.6514.0972 2.4468.255h.3886l.0546-.1579-.1336-.0971-.1032-.0972L6.973 9.8356l-2.55-1.6879-1.3356-.9714-.7225-.4918-.3643-.4614-.1578-1.0078.6557-.7225.8803.0607.2246.0607.8925.686 1.9064 1.4754 2.4893 1.8336.3643.3035.1457-.1032.0182-.0728-.164-.2733-1.3539-2.4467-1.445-2.4893-.6435-1.032-.17-.6194c-.0607-.255-.1032-.4674-.1032-.7285L6.287.1335 6.6997 0l.9957.1336.419.3642.6192 1.4147 1.0018 2.2282 1.5543 3.0296.4553.8985.2429.8318.091.255h.1579v-.1457l.1275-1.706.2368-2.0947.2307-2.6957.0789-.7589.3764-.9107.7468-.4918.5828.2793.4797.686-.0668.4433-.2853 1.8517-.5586 2.9021-.3643 1.9429h.2125l.2429-.2429.9835-1.3053 1.6514-2.0643.7286-.8196.85-.9046.5464-.4311h1.0321l.759 1.1293-.34 1.1657-1.0625 1.3478-.8804 1.1414-1.2628 1.7-.7893 1.36.0729.1093.1882-.0183 2.8535-.607 1.5421-.2794 1.8396-.3157.8318.3886.091.3946-.3278.8075-1.967.4857-2.3072.4614-3.4364.8136-.0425.0304.0486.0607 1.5482.1457.6618.0364h1.621l3.0175.2247.7892.522.4736.6376-.079.4857-1.2142.6193-1.6393-.3886-3.825-.9107-1.3113-.3279h-.1822v.1093l1.0929 1.0686 2.0035 1.8092 2.5075 2.3314.1275.5768-.3218.4554-.34-.0486-2.2039-1.6575-.85-.7468-1.9246-1.621h-.1275v.17l.4432.6496 2.3436 3.5214.1214 1.0807-.17.3521-.6071.2125-.6679-.1214-1.3721-1.9246L14.38 17.959l-1.1414-1.9428-.1397.079-.674 7.2552-.3156.3703-.7286.2793-.6071-.4614-.3218-.7468.3218-1.4753.3886-1.9246.3157-1.53.2853-1.9004.17-.6314-.0121-.0425-.1397.0182-1.4328 1.9672-2.1796 2.9446-1.7243 1.8456-.4128.164-.7164-.3704.0667-.6618.4008-.5889 2.386-3.0357 1.4389-1.882.929-1.0868-.0062-.1579h-.0546l-6.3385 4.1164-1.1293.1457-.4857-.4554.0608-.7467.2307-.2429 1.9064-1.3114Z"/></svg>`;
    }
    if (id === 'chatgpt') {
      return `<svg ${base} ${monoCls} viewBox="0 0 24 24" fill="currentColor" fill-rule="evenodd"><path d="M9.205 8.658v-2.26c0-.19.072-.333.238-.428l4.543-2.616c.619-.357 1.356-.523 2.117-.523 2.854 0 4.662 2.212 4.662 4.566 0 .167 0 .357-.024.547l-4.71-2.759a.797.797 0 00-.856 0l-5.97 3.473zm10.609 8.8V12.06c0-.333-.143-.57-.429-.737l-5.97-3.473 1.95-1.118a.433.433 0 01.476 0l4.543 2.617c1.309.76 2.189 2.378 2.189 3.948 0 1.808-1.07 3.473-2.76 4.163zM7.802 12.703l-1.95-1.142c-.167-.095-.239-.238-.239-.428V5.899c0-2.545 1.95-4.472 4.591-4.472 1 0 1.927.333 2.712.928L8.23 5.067c-.285.166-.428.404-.428.737v6.898zM12 15.128l-2.795-1.57v-3.33L12 8.658l2.795 1.57v3.33L12 15.128zm1.796 7.23c-1 0-1.927-.332-2.712-.927l4.686-2.712c.285-.166.428-.404.428-.737v-6.898l1.974 1.142c.167.095.238.238.238.428v5.233c0 2.545-1.974 4.472-4.614 4.472zm-5.637-5.303l-4.544-2.617c-1.308-.761-2.188-2.378-2.188-3.948A4.482 4.482 0 014.21 6.327v5.423c0 .333.143.571.428.738l5.947 3.449-1.95 1.118a.432.432 0 01-.476 0zm-.262 3.9c-2.688 0-4.662-2.021-4.662-4.519 0-.19.024-.38.047-.57l4.686 2.71c.286.167.571.167.856 0l5.97-3.448v2.26c0 .19-.07.333-.237.428l-4.543 2.616c-.619.357-1.356.523-2.117.523zm5.899 2.83a5.947 5.947 0 005.827-4.756C22.287 18.339 24 15.84 24 13.296c0-1.665-.713-3.282-1.998-4.448.119-.5.19-.999.19-1.498 0-3.401-2.759-5.947-5.946-5.947-.642 0-1.26.095-1.88.31A5.962 5.962 0 0010.205 0a5.947 5.947 0 00-5.827 4.757C1.713 5.447 0 7.945 0 10.49c0 1.666.713 3.283 1.998 4.448-.119.5-.19 1-.19 1.499 0 3.401 2.759 5.946 5.946 5.946.642 0 1.26-.095 1.88-.309a5.96 5.96 0 004.162 1.713z"/></svg>`;
    }
    if (id === 'pi') {
      return `<svg ${base} ${colorCls} viewBox="165 165 470 470" fill="none"><path fill="#F09082" d="M165.29 165.29H517.36V400H400V282.65H165.29Z"/><path fill="#4D9ABF" d="M165.29 282.65H282.65V400H400V517.36H282.65V634.72H165.29Z"/><path fill="#F1BE58" d="M517.36 400H634.72V634.72H517.36Z"/></svg>`;
    }
    if (id === 'cursor') {
      return `<svg ${base} ${monoCls} viewBox="0 0 24 24" fill="currentColor"><path d="M11.503.131 1.891 5.678a.84.84 0 0 0-.42.726v11.188c0 .3.162.575.42.724l9.609 5.55a1 1 0 0 0 .998 0l9.61-5.55a.84.84 0 0 0 .42-.724V6.404a.84.84 0 0 0-.42-.726L12.497.131a1.01 1.01 0 0 0-.996 0M2.657 6.338h18.55c.263 0 .43.287.297.515L12.23 22.918c-.062.107-.229.064-.229-.06V12.335a.59.59 0 0 0-.295-.51l-9.11-5.257c-.109-.063-.064-.23.061-.23"/></svg>`;
    }
    return `<svg ${base} ${monoCls} viewBox="-30 0 300 300" fill="currentColor"><path d="M180 240H60V120H180V240Z" fill-opacity="0.35"/><path d="M180 60H60V240H180V60ZM240 300H0V0H240V300Z" fill-rule="evenodd"/></svg>`;
  }

  function vendorMark(label, size = 13, cls = 'vendor-mark') {
    return window.__zgVendors ? window.__zgVendors.svg(label, size, cls) : '';
  }

  function copyBtnHtml(text, label) {
    return `<button type="button" class="copy-btn" data-copy-text="${esc(text)}" aria-label="Copy ${esc(label)}">`
      + `<span class="copy-btn-icons" aria-hidden="true">`
      + `<svg class="icon-copy" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`
      + `<svg class="icon-check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 12.75l5 5 10-11"/></svg>`
      + `</span><span class="copy-btn-label">Copy</span></button>`;
  }

  function bindCopy(root = document) {
    root.querySelectorAll('[data-copy-text]').forEach((btn) => {
      if (btn._copyBound) return;
      btn._copyBound = true;
      btn.addEventListener('click', () => {
        const text = btn.getAttribute('data-copy-text') || '';
        const done = () => {
          btn.dataset.copied = 'true';
          const lbl = btn.querySelector('.copy-btn-label');
          if (lbl) lbl.textContent = 'Copied';
          clearTimeout(btn._copyTimer);
          btn._copyTimer = setTimeout(() => {
            delete btn.dataset.copied;
            if (lbl) lbl.textContent = 'Copy';
          }, 1700);
        };
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(done).catch(done);
        } else {
          const ta = document.createElement('textarea');
          ta.value = text;
          ta.style.position = 'fixed';
          ta.style.opacity = '0';
          document.body.appendChild(ta);
          ta.select();
          try { document.execCommand('copy'); } catch (_) {}
          ta.remove();
          done();
        }
      });
    });
  }

  /* -------------------------------------------------------------------------
   * Seamless clip-path tab strip (instant on keyboard, smooth on pointer)
   * ---------------------------------------------------------------------- */
  function initClipTabs(strip, onChange) {
    if (!strip) return null;
    const list = strip.querySelector('.tab-list');
    if (!list) return null;
    const existingOverlay = strip.querySelector('.tab-list-overlay');
    if (existingOverlay) existingOverlay.remove();

    const overlay = list.cloneNode(true);
    overlay.className = 'tab-list-overlay';
    overlay.removeAttribute('role');
    overlay.removeAttribute('aria-label');
    overlay.setAttribute('aria-hidden', 'true');
    overlay.querySelectorAll('button').forEach((b) => {
      b.tabIndex = -1;
      b.removeAttribute('id');
      b.removeAttribute('role');
      b.removeAttribute('aria-controls');
    });
    strip.appendChild(overlay);

    const btns = Array.from(list.querySelectorAll('[role="tab"]'));

    function sync(instant) {
      const active = btns.find((b) => b.getAttribute('aria-selected') === 'true') || btns[0];
      if (!active) return;
      const sr = list.getBoundingClientRect();
      const br = active.getBoundingClientRect();
      if (sr.width === 0 || br.width === 0) return;
      if (instant || isReduced()) overlay.setAttribute('data-instant', '');
      else overlay.removeAttribute('data-instant');
      const top = Math.max(0, br.top - sr.top).toFixed(2);
      const right = Math.max(0, sr.right - br.right).toFixed(2);
      const bottom = Math.max(0, sr.bottom - br.bottom).toFixed(2);
      const left = Math.max(0, br.left - sr.left).toFixed(2);
      overlay.style.clipPath = `inset(${top}px ${right}px ${bottom}px ${left}px)`;
      strip.setAttribute('data-ready', '');
    }

    function activate(idx, { instant = false, focus = false, notify = true } = {}) {
      const next = btns[idx];
      if (!next) return;
      btns.forEach((b, i) => {
        b.setAttribute('aria-selected', i === idx ? 'true' : 'false');
        b.tabIndex = i === idx ? 0 : -1;
      });
      sync(instant);
      if (focus) next.focus();
      if (notify && onChange) onChange(next.dataset.value, idx, { instant });
    }

    btns.forEach((b, i) => {
      b.addEventListener('click', () => activate(i, { instant: false }));
      b.addEventListener('keydown', (e) => {
        const n = btns.length;
        const map = { ArrowRight: (i + 1) % n, ArrowLeft: (i - 1 + n) % n, Home: 0, End: n - 1 };
        if (map[e.key] === undefined) return;
        e.preventDefault();
        // Never animate keyboard-initiated repeat actions
        activate(map[e.key], { instant: true, focus: true });
      });
    });

    const ro = 'ResizeObserver' in window ? new ResizeObserver(() => sync(true)) : null;
    if (ro) ro.observe(strip);
    requestAnimationFrame(() => sync(true));
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(() => sync(true));
    }

    return { activate, sync, destroy: () => ro && ro.disconnect() };
  }

  /* -------------------------------------------------------------------------
   * Origin-aware floating tooltip (instant skip on adjacent hovers)
   * ---------------------------------------------------------------------- */
  const tipEl = document.createElement('div');
  tipEl.className = 'float-tip';
  tipEl.setAttribute('role', 'tooltip');
  tipEl.setAttribute('aria-hidden', 'true');
  document.body.appendChild(tipEl);

  let tipOpen = false;
  let tipClosedAt = 0;
  let tipHideTimer = 0;

  function showTip(anchorEl, html, opts = {}) {
    clearTimeout(tipHideTimer);
    const instant = tipOpen || (performance.now() - tipClosedAt < 280) || isReduced();
    if (instant) tipEl.setAttribute('data-instant', '');
    else tipEl.removeAttribute('data-instant');
    if (opts.kind) tipEl.setAttribute('data-kind', opts.kind);
    else tipEl.removeAttribute('data-kind');

    tipEl.innerHTML = html;
    const ar = anchorEl.getBoundingClientRect();
    const tw = tipEl.offsetWidth || 216;
    const th = tipEl.offsetHeight || 96;
    const gap = 8;

    let left;
    let top;
    let origin;
    if (opts.placement === 'top') {
      left = Math.max(12, Math.min(window.innerWidth - tw - 12, ar.left + ar.width / 2 - tw / 2));
      top = ar.top - th - gap;
      origin = 'center bottom';
      if (top < 12) {
        top = Math.min(window.innerHeight - th - 12, ar.bottom + gap);
        origin = 'center top';
      }
    } else {
      left = ar.right + 10;
      let originX = 'left';
      if (left + tw > window.innerWidth - 12) {
        left = ar.left - tw - 10;
        originX = 'right';
      }
      if (left < 12) {
        left = Math.max(12, Math.min(window.innerWidth - tw - 12, ar.left + ar.width / 2 - tw / 2));
        originX = 'center';
      }
      top = ar.top + ar.height * 0.25 - th * 0.25;
      top = Math.max(12, Math.min(window.innerHeight - th - 12, top));
      origin = `${originX} center`;
    }

    tipEl.style.transformOrigin = origin;
    tipEl.style.left = `${Math.round(left)}px`;
    tipEl.style.top = `${Math.round(top)}px`;
    tipEl.setAttribute('data-open', 'true');
    tipEl.setAttribute('aria-hidden', 'false');
    tipOpen = true;
  }

  function hideTip() {
    clearTimeout(tipHideTimer);
    tipHideTimer = setTimeout(() => {
      tipEl.removeAttribute('data-open');
      tipEl.setAttribute('aria-hidden', 'true');
      tipOpen = false;
      tipClosedAt = performance.now();
    }, 30);
  }

  window.addEventListener('scroll', () => { if (tipOpen) hideTip(); }, { passive: true });

  /* -------------------------------------------------------------------------
   * Own-runs derivation (parity with web/src/lib/own-runs.ts)
   * ---------------------------------------------------------------------- */
  const { pillar1: p1, pillar2: p2, pillar3: p3, pillar4: p4, pillar5: p5, swebenchLite: lite, swebenchLive: live, locbench: lb, contextbench: cb, router, frontier } = data;
  const RIVAL_LABELS = {
    rg_agent: 'ripgrep agent',
    structural_agent: 'ast-grep agent',
    rag_64k: 'Keyword RAG',
    repomap_agent: 'Repo map agent',
    lsp_agent: 'LSP agent',
  };
  const makeRun = (id, label, s) => (s ? {
    id, label,
    acc1: ('value' in s ? s.value : s.acc1) ?? 0,
    acc5: s.acc5 ?? 0,
    f1: s.f1 ?? null,
    cost: s.cost ?? 0,
    latency: s.latency ?? 0,
  } : null);
  const bonusRow = (bench, arm) => (data.bonus || []).find((b) => b.id === bench)?.rows.find((r) => r.id === arm);
  function buildOwn(key, full, snap, bm25) {
    const rivals = (data.rivals && data.rivals[key]) || {};
    return {
      full: makeRun('zg', 'ZeroGrep', full || rivals.zerogrep_precise),
      snap: makeRun('zg-snap', 'Snap only', snap),
      baselines: [
        ...Object.entries(RIVAL_LABELS).map(([id, label]) => makeRun(id, label, rivals[id])),
        makeRun('bm25', 'BM25', bm25),
      ].filter(Boolean),
    };
  }
  const ownRuns = {
    live: buildOwn('live', live?.precise, live?.locate, live?.bm25),
    multilingual: buildOwn('multilingual', null, bonusRow('swe-multilingual', 'zerogrep_locate'), bonusRow('swe-multilingual', 'bm25')),
    pro: buildOwn('pro', bonusRow('swe-pro', 'zerogrep_precise'), bonusRow('swe-pro', 'zerogrep_locate'), bonusRow('swe-pro', 'bm25')),
  };
  function leadOver(b, k) {
    const ours = [b.full, b.snap].filter((r) => r && r[k] != null).sort((x, y) => y[k] - x[k])[0];
    const oursVal = ours && ours[k];
    if (oursVal == null) return null;
    const cands = b.baselines.filter((r) => r[k] != null).sort((x, y) => y[k] - x[k]);
    const best = cands[0];
    return best && best[k] != null && oursVal > best[k] ? { ours, best, oursVal, bestVal: best[k] } : null;
  }

  const litePub = (sys) => (lite?.published?.rows || []).find((r) => (r.system || '').startsWith(sys) || (r.system || '').includes(sys));
  const locPub = (method, model = '') => lb?.published.find((r) => r.method === method && r.model.includes(model));
  const bestOf = (list, fn) => [...(list || [])].sort((a, b) => (fn(b) ?? 0) - (fn(a) ?? 0))[0];

  /* -------------------------------------------------------------------------
   * 1. Hero headline ledger
   * ---------------------------------------------------------------------- */
  let selectFrontierView = null;

  function renderHeroLedger() {
    const root = document.getElementById('hero-ledger');
    if (!root) return;
    const vb = frontier?.vulnbench2;
    const cr = frontier?.codereview50;
    const pb = frontier?.patchlessbench;
    const vSvg = (k, sz) => (window.__zgVendors ? window.__zgVendors.svg(k, sz) : '');

    const cards = [
      {
        href: '#reviewbench',
        bench: 'GitHub ReviewBench',
        tip: 'ReviewBench',
        benchLogo: vSvg('github', 13),
        val: reviewbench ? `${reviewbench.zerogrep.high.f05.toFixed(1)}%` : '90.0%',
        note: reviewbench ? `High F₀.₅ · $${reviewbench.meanCostUsd.toFixed(2)}/PR` : 'High F₀.₅ · $0.25/PR',
        r2Logo: vSvg('ohmybug', 12),
        r2Name: 'OhMyBug',
        r2Val: '88.2%',
      },
      {
        href: '#frontier',
        bench: 'VulnBench 2.0',
        benchLogo: vSvg('snyk', 13),
        val: vb ? pct(vb.zerogrep.f1) : '87.4%',
        note: vb ? `Micro F1 · $${vb.zerogrep.cost.toFixed(2)}` : 'Micro F1 · $1.11',
        r2Logo: vSvg('claude', 12),
        r2Name: 'Claude Opus 5.5',
        r2Val: vb?.opus55 ? pct(vb.opus55.f1) : '84.6%',
      },
      {
        href: '#pareto-plot-root',
        bench: 'CodeReview50',
        benchLogo: vSvg('kodus', 13),
        val: cr?.kodusHaiku ? pct(cr.kodusHaiku.recall) : '59.6%',
        note: cr ? `Recall · $${cr.usdPerPr.toFixed(3)}/PR` : 'Recall · $0.059/PR',
        r2Logo: vSvg('openai', 12),
        r2Name: 'GPT-6.3 Astra',
        r2Val: cr?.kodusRef?.[0] ? `${cr.kodusRef[0].recall.toFixed(1)}%` : '58.8%',
      },
      {
        href: '#frontier-more-root',
        bench: 'PatchlessBench',
        benchLogo: '',
        val: pb ? pct(pb.precision) : '63.2%',
        note: 'Precision · 40 eps',
        r2Logo: vSvg('openai', 12),
        r2Name: 'GPT-6.2 Astra',
        r2Val: '57.6%',
      },
    ];

    const strip = [
      { href: '#benchmarks', rank: '#1', lbl: 'SWE-bench Lite', val: pct(lite?.precise?.funcEdit.acc1) },
      { href: '#benchmarks', rank: '#1', lbl: 'Loc-Bench V1', val: `${fixed((lb?.precise?.allAcc10 ?? 0.9304) * 100, 1)}%` },
      { href: '#benchmarks', rank: '#1', lbl: 'ContextBench', val: fixed((cb?.official?.line?.f1 ?? 0.4049) * 100, 1) },
      { href: '#cache', lbl: 'Prefix cache', val: pctOf(p1?.summary.tail.cache, 2) },
    ];

    if (root.querySelector('.ledger-podium-grid[data-ssr="1"]')) {
      cards.forEach((c, i) => {
        const bl = root.querySelector(`[data-ssr-blogo="${i}"]`);
        if (bl && c.benchLogo) bl.innerHTML = c.benchLogo;
        const rl = root.querySelector(`[data-ssr-rlogo="${i}"]`);
        if (rl && c.r2Logo) rl.innerHTML = c.r2Logo;
      });
      return;
    }

    root.innerHTML = `<div class="ledger-podium-grid">${cards.map((c) => `
        <a class="ledger-card" href="${c.href}">
          <div class="ledger-card-top">
            <span class="ledger-bench">${c.benchLogo ? `<span class="ledger-bench-logo">${c.benchLogo}</span>` : ''}<span data-bench-tip="${esc(c.tip || c.bench)}">${esc(c.bench)}</span></span>
            <span class="ledger-badge-num">#1</span>
          </div>
          <div class="ledger-metric-row">
            <span class="ledger-value ledger-value-accent">${esc(c.val)}</span>
            <span class="ledger-metric-note">${esc(c.note)}</span>
          </div>
          <div class="ledger-runner">
            <span class="ledger-runner-rank">#2</span>
            ${c.r2Logo ? `<span class="ledger-runner-logo">${c.r2Logo}</span>` : ''}
            <span>${esc(c.r2Name)}</span>
            <span class="ledger-runner-val">${esc(c.r2Val)}</span>
          </div>
        </a>
      `).join('')}</div>
      <div class="ledger-strip">${strip.map((s) => `
        <a class="ledger-strip-item" href="${s.href}">
          <span class="ledger-strip-left">${s.rank ? `<span class="ledger-strip-rank">${esc(s.rank)}</span>` : ''}<span class="ledger-strip-lbl" data-bench-tip="${esc(s.lbl)}">${esc(s.lbl)}</span></span>
          <span class="ledger-strip-val">${esc(s.val)}</span>
        </a>
      `).join('')}</div>`;
  }

  /* -------------------------------------------------------------------------
   * 2. Install dock (5 agent harnesses)
   * ---------------------------------------------------------------------- */
  function toBase64(s) {
    let bin = '';
    new TextEncoder().encode(s).forEach((b) => { bin += String.fromCharCode(b); });
    return btoa(bin);
  }

  function highlightBash(code) {
    return code.split('\n').map((line) => {
      let out = esc(line);
      out = out.replace(/^(\s*)(claude|codex|pi|git|cd|make)\b/, '$1<span class="syn-cmd">$2</span>');
      out = out.replace(/(\s)(--?[a-zA-Z0-9-]+)/g, '$1<span class="syn-flag">$2</span>');
      out = out.replace(/(&quot;[^&]*&quot;|&#39;[^&]*&#39;)/g, '<span class="syn-str">$1</span>');
      out = out.replace(/(\s\\)$/, '<span class="syn-punct">$1</span>');
      return out;
    }).join('\n');
  }

  function highlightJson(code) {
    return esc(code)
      .replace(/(&quot;[^&]+&quot;)(\s*:)/g, '<span class="syn-key">$1</span><span class="syn-punct">$2</span>')
      .replace(/:\s*(&quot;[^&]*&quot;)/g, ': <span class="syn-str">$1</span>')
      .replace(/(^\s*)(&quot;[^&]*&quot;)(,?$)/gm, '$1<span class="syn-str">$2</span><span class="syn-punct">$3</span>');
  }

  function renderInstallDock() {
    const root = document.getElementById('install-dock');
    if (!root) return;

    const launch = (dir) => ({
      command: 'uvx',
      args: ['--from', GIT_SOURCE, 'zerogrep', 'serve-mcp', '--root', dir],
      pre: `uvx --from ${GIT_SOURCE}`,
      rest: `zerogrep serve-mcp --root ${dir}`,
    });
    const dot = launch('.');
    const pwd = launch('"$PWD"');
    const ws = launch('${workspaceFolder}');
    const cursorCfg = { command: ws.command, args: ws.args, env: { SUBQ_API_KEY: '${env:SUBQ_API_KEY}' } };
    const cursorHref = `cursor://anysphere.cursor-deeplink/mcp/install?name=zerogrep&config=${encodeURIComponent(toBase64(JSON.stringify(cursorCfg)))}`;

    const shellCmd = (head, env, l) => [
      `${head} \\`,
      `  ${env} \\`,
      `  -- ${l.pre} \\`,
      `  ${l.rest}`,
    ].join('\n');

    const harnesses = [
      {
        id: 'claude',
        label: 'Claude Code',
        short: 'Claude',
        note: 'Run from your repository root.',
        text: shellCmd('claude mcp add zerogrep', '--env SUBQ_API_KEY=$SUBQ_API_KEY', pwd),
        lang: 'bash',
      },
      {
        id: 'chatgpt',
        label: 'OpenAI Codex',
        short: 'Codex',
        note: 'Writes to ~/.codex/config.toml.',
        text: shellCmd('codex mcp add zerogrep', '--env SUBQ_API_KEY=$SUBQ_API_KEY', dot),
        lang: 'bash',
      },
      {
        id: 'pi',
        label: 'Pi',
        short: 'Pi',
        note: 'Writes .pi/mcp.json. Drop -l for ~/.pi/agent/mcp.json.',
        text: shellCmd('pi mcp add -l zerogrep', "--env SUBQ_API_KEY='${SUBQ_API_KEY}'", dot),
        lang: 'bash',
      },
      {
        id: 'cursor',
        label: 'Cursor',
        short: 'Cursor',
        file: '.cursor/mcp.json',
        deepLink: cursorHref,
        lang: 'json',
        text: JSON.stringify({
          mcpServers: {
            zerogrep: {
              command: ws.command,
              args: ws.args,
              env: { SUBQ_API_KEY: '${env:SUBQ_API_KEY}' },
            },
          },
        }, null, 2),
      },
      {
        id: 'opencode',
        label: 'OpenCode',
        short: 'OpenCode',
        file: 'opencode.json',
        lang: 'json',
        text: JSON.stringify({
          $schema: 'https://opencode.ai/config.json',
          mcp: {
            zerogrep: {
              type: 'local',
              command: [dot.command, ...dot.args],
              environment: { SUBQ_API_KEY: '{env:SUBQ_API_KEY}' },
              enabled: true,
            },
          },
        }, null, 2),
      },
    ];

    root.innerHTML = `
      <div class="code-frame-head">
        <div class="tab-strip" id="install-tabs">
          <div class="tab-list" role="tablist" aria-label="Coding agent">
            ${harnesses.map((h, i) => `
              <button type="button" class="tab-btn tab-btn-agent" role="tab" id="agent-tab-${h.id}"
                aria-controls="agent-install-panel" aria-selected="${i === 0 ? 'true' : 'false'}"
                tabindex="${i === 0 ? '0' : '-1'}" data-value="${h.id}" aria-label="${esc(h.label)}">
                ${agentIconSvg(h.id, 14)}<span>${esc(h.short)}</span>
              </button>
            `).join('')}
          </div>
        </div>
        <span class="code-frame-label code-frame-label-hide-sm" aria-hidden="true">stdio mcp</span>
      </div>
      <div class="code-frame-body" id="agent-install-panel" role="tabpanel" aria-labelledby="agent-tab-claude"></div>
    `;

    const panel = root.querySelector('#agent-install-panel');
    let firstDraw = true;
    function draw(id, _idx, meta) {
      const h = harnesses.find((x) => x.id === id) || harnesses[0];
      panel.setAttribute('aria-labelledby', `agent-tab-${h.id}`);
      const rendered = h.lang === 'bash' ? highlightBash(h.text) : highlightJson(h.text);
      const header = h.file ? `
        <div class="code-meta-bar">
          <div class="code-meta-bar-left">
            ${h.deepLink ? `<a class="btn-solid" href="${esc(h.deepLink)}">${agentIconSvg('cursor', 13)}<span>Add to Cursor</span></a>` : ''}
            <span>${h.deepLink ? 'or add to ' : 'Add to '}<code class="inline-code">${esc(h.file)}</code></span>
          </div>
          ${copyBtnHtml(h.text, h.file)}
        </div>
      ` : '';
      const swapCls = !firstDraw && !(meta && meta.instant) && !isReduced() ? ' class="code-panel-swap"' : '';
      firstDraw = false;
      panel.innerHTML = `<div${swapCls}>
        ${header}
        <div class="code-frame-row">
          <pre class="code-pre"><code>${rendered}</code></pre>
          ${h.file ? '' : copyBtnHtml(h.text, `${h.label} install command`)}
        </div>
        ${h.note ? `<div class="code-panel-note" style="margin-block-start:0.625rem;">${esc(h.note)}</div>` : ''}
      </div>`;
      bindCopy(panel);
    }

    initClipTabs(root.querySelector('#install-tabs'), draw);
    draw('claude');
  }

  /* -------------------------------------------------------------------------
   * 3. Unified chart sections (powered by window.ZGCharts)
   * ---------------------------------------------------------------------- */
  const C = window.ZGCharts;
  const h1 = (x) => Math.round(x * 1000 + 1e-9) / 10; // 0.8739 -> 87.4

  function bindSeg(containerId, attr, onPick) {
    const el = document.getElementById(containerId);
    if (!el) return;
    const btns = el.querySelectorAll(`[data-${attr}]`);
    btns.forEach((b) => {
      b.addEventListener('click', () => {
        btns.forEach((x) => x.setAttribute('aria-pressed', x === b ? 'true' : 'false'));
        onPick(b.getAttribute(`data-${attr}`));
      });
    });
  }

  function renderCachePlot() {
    const el = document.getElementById('cache-plot-root');
    if (!el || !C || !p1?.turns) return;
    const turns = p1.turns;
    const edits = p1.edits || [];
    const descOf = (k) => (edits.find((e) => e.k === k) || {}).description || '';
    const repoOf = (k) => (edits.find((e) => e.k === k) || {}).repo || '';

    C.plot(el, {
      showTip, hideTip,
      views: [{
        id: 'cache',
        label: 'Prefix cache',
        kind: 'line',
        allowScale: false,
        xShort: 'Live edit',
        xLabel: 'Sequential working-tree edit (2.54M-token base)',
        xLinDomain: [1, 10],
        xLinTicks: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
        xTickFmt: (t) => `E${t}`,
        height: 310,
        metrics: [
          {
            id: 'hit', label: 'Cache hit', yAxisLabel: 'Cache hit (%)',
            yDomain: [0, 105], yTicks: [0, 25, 50, 75, 100],
            valFmt: (y) => `${fixed(y, 2)}%`,
            series: [
              {
                label: 'ZeroGrep (99.99%)', primary: true, labelIdx: 6, labelAnchor: 'center', labelDy: 14,
                points: turns.map((t) => ({
                  x: t.k, y: t.tail.cache, tag: `E${t.k} (${repoOf(t.k)})`,
                  meta: [['Cost', `$${t.tail.cost.toFixed(4)}`], ['TTFT', `${t.tail.ttft.toFixed(1)} s`], ['Answer', t.tail.correct ? 'Correct' : 'Wrong']],
                  note: descOf(t.k),
                })),
              },
              {
                label: 'Repacking (48.7%)', dashed: true, labelIdx: 3, labelAnchor: 'center', labelDy: -34,
                points: turns.map((t) => ({
                  x: t.k, y: t.naive.cache, tag: `E${t.k} (${repoOf(t.k)})`,
                  meta: [['Cost', `$${t.naive.cost.toFixed(4)}`], ['TTFT', `${t.naive.ttft.toFixed(1)} s`], ['Answer', t.naive.correct ? 'Correct' : 'Wrong']],
                  note: descOf(t.k),
                })),
              },
            ],
          },
          {
            id: 'ttft', label: 'TTFT', yAxisLabel: 'Time to first token (s)',
            yDomain: [0, 130], yTicks: [0, 30, 60, 90, 120],
            valFmt: (y) => `${fixed(y, 1)} s`,
            series: [
              {
                label: 'ZeroGrep (39.5 s)', primary: true, labelDy: -28,
                points: turns.map((t) => ({ x: t.k, y: t.tail.ttft, tag: `E${t.k}`, meta: [['Cache hit', `${t.tail.cache.toFixed(2)}%`]], note: descOf(t.k) })),
              },
              {
                label: 'Repacking (87.3 s)', dashed: true, labelDy: -28,
                points: turns.map((t) => ({ x: t.k, y: t.naive.ttft, tag: `E${t.k}`, meta: [['Cache hit', `${t.naive.cache.toFixed(1)}%`]], note: descOf(t.k) })),
              },
            ],
          },
        ],
      }],
    });
  }

  function renderFrontierSuite() {
    if (!C || !frontier) return;
    const vb = frontier.vulnbench2;
    const cr = frontier.codereview50;
    const pb = frontier.patchlessbench;

    // Row 1: Headline wins — always visible, no click required
    const tripEl = document.getElementById('frontier-triptych-root');
    if (tripEl) {
      C.triptych(tripEl, {
        showTip, hideTip,
        panels: [
          {
            title: 'CodeReview50', subtitle: 'Kodus recall (%) · 50 PRs', metric: 'Recall', unit: '%', yMax: 70,
            bars: [
              { label: 'ZeroGrep v2', value: h1(cr.kodusHaiku.recall), tier: 'zg1', meta: [['Cost / PR', `$${cr.usdPerPr.toFixed(3)}`], ['Precision', pct(cr.kodusHaiku.precision)], ['F2', fixed(cr.kodusHaiku.f2 * 100, 1)]], note: '81 / 136 goldens' },
              ...(cr.kodusRef || []).slice(0, 4).map((r, i) => ({
                label: r.name.split(' (')[0].replace('Flash 1214', 'Flash'),
                fullLabel: r.name,
                value: +r.recall.toFixed(1),
                tier: i === 0 ? 'strong' : 'mid',
                meta: [['Cost / PR', `$${r.usd_per_pr.toFixed(3)}`], ['Precision', `${r.precision}%`], ['F2', String(r.f2)]],
              })),
            ],
          },
          {
            title: 'VulnBench 2.0', subtitle: 'Micro F1 (%) · 20 apps', metric: 'Micro F1', unit: '%', yMax: 100,
            bars: [
              { label: 'ZeroGrep v2', value: h1(vb.zerogrep.f1), tier: 'zg1', meta: [['Found', '97 / 108'], ['Total cost', `$${vb.zerogrep.cost.toFixed(2)}`], ['Mean time', `${Math.round(vb.zerogrep.latency)} s/app`]], note: '3 parallel passes + 1 verifier' },
              { label: 'Claude Opus 5.5', value: h1(vb.opus55.f1), tier: 'strong', meta: [['Found', '93 / 108'], ['Total cost', `$${vb.opus55.cost.toFixed(2)}`], ['Mean time', `${vb.opus55.latency.toFixed(1)} s/app`]], note: 'Clean isolated CLI' },
              { label: 'Snyk Code CLI', value: 33.3, tier: 'light', note: 'Paper (89/108 R, 20.9% P)' },
              { label: 'Codex Security', value: 27.8, tier: 'light', note: 'GPT-5.6 Luna · paper' },
            ],
          },
          {
            title: 'VulnBench ≥500K', subtitle: 'Recall (%) · n = 3 (17 vulns)', metric: 'Recall', unit: '%', yMax: 100,
            bars: [
              { label: 'ZeroGrep v2', value: h1(vb.largeRepos.zerogrep.recall), tier: 'zg1', meta: [['Found', '15 / 17'], ['Precision', pct(vb.largeRepos.zerogrep.precision)]], note: '3 largest apps (541K–634K tok)' },
              { label: 'Claude Opus 5.5', value: h1(vb.largeRepos.opus55.recall), tier: 'strong', meta: [['Found', '10 / 17'], ['Precision', pct(vb.largeRepos.opus55.precision)]], note: 'Clean isolated CLI' },
            ],
          },
        ],
      });
    }

    // Row 2: Additional rubrics & PatchlessBench — separate, always visible
    const moreEl = document.getElementById('frontier-more-root');
    if (moreEl) {
      C.triptych(moreEl, {
        showTip, hideTip,
        panels: [
          {
            title: 'CodeReview50 Martian', subtitle: 'All F1 · Opus judge', metric: 'All F1', yMax: 60,
            bars: [
              { label: 'ZeroGrep v2', value: h1(cr.martianOpus.allF1), tier: 'zg1', meta: [['Strict F1', fixed(cr.martianOpus.strictF1 * 100, 1)], ['Core F1', fixed(cr.martianOpus.coreF1 * 100, 1)]] },
              { label: 'Claude Code', value: 48.7, tier: 'strong', vendor: 'claude', note: 'Published Martian reference' },
              { label: 'Sourcery', value: 48.3, tier: 'mid', vendor: 'sourcery', note: 'Published Martian reference' },
              { label: 'Kodus', value: 44.8, tier: 'light', vendor: 'kodus', note: 'Published Martian reference' },
            ],
          },
          {
            title: 'CodeReview50 F2', subtitle: 'Kodus Micro F2 · 50 PRs', metric: 'Micro F2', yMax: 72,
            bars: [
              { label: 'ZeroGrep v2', value: h1(cr.kodusHaiku.f2), tier: 'zg1', meta: [['Cost / PR', `$${cr.usdPerPr.toFixed(3)}`], ['Recall', pct(cr.kodusHaiku.recall)], ['Precision', pct(cr.kodusHaiku.precision)]] },
              ...(cr.kodusRef || []).slice(0, 4).map((r, i) => ({
                label: r.name.split(' (')[0].replace('Flash 1214', 'Flash'),
                fullLabel: r.name,
                value: +r.f2.toFixed(1),
                tier: i === 0 ? 'strong' : 'mid',
                meta: [['Cost / PR', `$${r.usd_per_pr.toFixed(3)}`], ['Recall', `${r.recall}%`], ['Precision', `${r.precision}%`]],
              })),
            ],
          },
          {
            title: 'PatchlessBench', subtitle: 'Precision & recall (%) · 40 eps', metric: 'Score', unit: '%', yMax: 76,
            bars: [
              { label: 'ZeroGrep', value: h1(pb.precision), tier: 'zg1', meta: [['Valid alerts', `${pb.fixesRaised} / ${pb.raised}`], ['Recall', pct(pb.recall)], ['Cost / ep', `$${(pb.cost / pb.tasks).toFixed(2)}`]], note: '40/40 within 300 s cap' },
              { label: 'GPT-6.2 Astra', value: 57.6, tier: 'strong', meta: [['Valid alerts', '19 / 33'], ['Recall', '54.3%']], note: 'Official public-40 score.json' },
              { label: 'ZG (recall)', value: h1(pb.recall), tier: 'zg2', meta: [['Fixes', `${pb.fixesRaised} / ${pb.fixes}`]], note: 'Same 40 episodes' },
              { label: 'Astra (recall)', value: 54.3, tier: 'mid', vendor: 'openai', meta: [['Fixes', '19 / 35']], note: 'Same 40 episodes' },
            ],
          },
        ],
      });
    }

    // Interactive Pareto scatter (with vendor logo badges)
    const paretoEl = document.getElementById('pareto-plot-root');
    if (paretoEl) {
      const crPts = (key) => [
        {
          id: 'zg', label: 'ZeroGrep v2', tier: 'zg1', x: cr.usdPerPr,
          y: key === 'recall' ? h1(cr.kodusHaiku.recall) : h1(cr.kodusHaiku.f2),
          meta: [
            key === 'recall' ? ['F2', fixed(cr.kodusHaiku.f2 * 100, 1)] : ['Recall', pct(cr.kodusHaiku.recall)],
            ['Precision', pct(cr.kodusHaiku.precision)],
          ],
          note: '72× cheaper per PR than GPT-6.3 Astra',
          logOff: [18, -10], linOff: [18, -10],
        },
        ...(cr.kodusRef || []).map((r) => {
          const short = r.name.split(' (')[0].replace('Flash 1214', 'Flash');
          return {
            id: short, label: short, fullLabel: r.name, tier: 'ref', x: r.usd_per_pr,
            y: key === 'recall' ? r.recall : r.f2,
            meta: [
              key === 'recall' ? ['F2', String(r.f2)] : ['Recall', `${r.recall}%`],
              ['Precision', `${r.precision}%`],
            ],
          };
        }),
      ];

      C.plot(paretoEl, {
        showTip, hideTip,
        initialView: 'cr50',
        views: [
          {
            id: 'cr50', label: 'CodeReview50', kind: 'scatter', allowScale: true, defaultScale: 'log', showFrontier: true,
            xShort: 'Cost ($)', xLabel: 'Avg cost (USD) per PR review',
            xLogDomain: [0.04, 6.0], xLogTicks: [0.05, 0.1, 0.5, 1, 5],
            xLinDomain: [0, 4.6], xLinTicks: [0, 1, 2, 3, 4],
            xTickFmt: (v) => `$${v}`,
            xValFmt: (v) => `$${v.toFixed(3)} / PR`,
            metrics: [
              { id: 'recall', label: 'Kodus recall', yAxisLabel: 'Recall (%)', yDomain: [25, 68], yTicks: [30, 40, 50, 60], valFmt: (y) => `${y.toFixed(1)}%`, points: crPts('recall') },
              { id: 'f2', label: 'Kodus Micro F2', yAxisLabel: 'Micro F2', yDomain: [30, 68], yTicks: [30, 40, 50, 60], valFmt: (y) => y.toFixed(1), points: crPts('f2') },
            ],
          },
          {
            id: 'vb2', label: 'VulnBench 2.0', kind: 'scatter', allowScale: true, defaultScale: 'log',
            xShort: 'Total cost ($)', xLabel: 'Total run cost (USD) across 20 apps',
            xLogDomain: [0.7, 9], xLogTicks: [1, 2, 5],
            xLinDomain: [0, 6.5], xLinTicks: [0, 1, 2, 3, 4, 5, 6],
            xTickFmt: (v) => `$${v}`,
            xValFmt: (v) => `$${v.toFixed(2)} total`,
            metrics: [
              {
                id: 'f1', label: 'Micro F1', yAxisLabel: 'Micro F1 (%)', yDomain: [78, 92], yTicks: [80, 85, 90], valFmt: (y) => `${y.toFixed(1)}%`,
                points: [
                  { id: 'zg', label: 'ZeroGrep v2', tier: 'zg1', x: vb.zerogrep.cost, y: h1(vb.zerogrep.f1), meta: [['Found', '97 / 108'], ['Latency', '406 s/app']], logOff: [18, -10], linOff: [18, -10] },
                  { id: 'op', label: 'Claude Opus 5.5', tier: 'ref', x: vb.opus55.cost, y: h1(vb.opus55.f1), meta: [['Found', '93 / 108'], ['Latency', '42.6 s/app']], logOff: [-122, -10], linOff: [-122, -10] },
                ],
              },
            ],
          },
        ],
      });
    }

    // Transposed model-column matrix (equal columns, top-aligned, per-row winner)
    const mxEl = document.getElementById('frontier-matrix-root');
    if (mxEl) {
      C.matrix(mxEl, {
        label: 'Security and PR review benchmark matrix',
        labelWidth: 25,
        columns: [
          { label: 'ZeroGrep', isZg: true },
          { label: 'Claude Opus 5.5', vendor: 'claude' },
          { label: 'GPT-6.3 Astra', vendor: 'openai' },
          { label: 'Kimi K3.1 Pro', vendor: 'kimi' },
          { label: 'Muse Ember 1.1', vendor: 'meta' },
          { label: 'DeepSeek V4.1 Flash', vendor: 'deepseek' },
          { label: 'Snyk Code CLI', vendor: 'snyk' },
        ],
        rows: [
          { label: 'VulnBench 2.0', sub: 'Micro F1 · 20 apps', bestCol: 0, values: ['87.4%', '84.6%', '—', '—', '—', '—', '33.3%'] },
          { label: 'VulnBench ≥500K', sub: 'Recall · n = 3 (17 vulns)', bestCol: 0, values: ['88.2%', '58.8%', '—', '—', '—', '—', '—'] },
          { label: 'VulnBench cost', sub: 'Total across 20 apps', bestCol: 0, values: ['$1.11', '$5.72', '—', '—', '—', '—', '—'] },
          { label: 'CodeReview50 recall', sub: 'Kodus · Haiku judge', bestCol: 0, values: ['59.6%', '—', '58.8%', '51.8%', '42.0%', '37.5%', '—'] },
          { label: 'CodeReview50 F2', sub: 'Kodus Micro F2', bestCol: 2, values: ['55.8', '—', '61.3', '55.3', '44.3', '41.1', '—'] },
          { label: 'CodeReview50 cost', sub: 'Per PR (50 PRs)', bestCol: 0, values: ['$0.059', '—', '$4.21', '$1.24', '$0.064', '$0.136', '—'] },
        ],
      });
    }
  }

  function renderReviewBench() {
    if (!reviewbench) return;
    const rb = reviewbench;
    const hiEl = document.getElementById('reviewbench-highlights-root');
    const barsEl = document.getElementById('reviewbench-bars-root');
    const paretoEl = document.getElementById('reviewbench-pareto-root');
    const zg = rb.zerogrep;
    const ranks = rb.ranksAll25 || {};
    const totalPub = rb.totalPublishedConfigs || 25;

    const byId = Object.fromEntries((rb.entries || []).map((e) => [e.id, e]));
    const copilot = byId['copilot-code-review-high'];
    const ohmybug = byId.ohmybug;

    if (hiEl) {
      const f05Lead = ohmybug ? (zg.high.f05 - ohmybug.high.f05).toFixed(1) : '1.8';
      const f1Lead = copilot ? (zg.high.f1 - copilot.high.f1).toFixed(1) : '4.0';
      const pLead = ohmybug ? (zg.high.p - ohmybug.high.p).toFixed(1) : '6.4';
      const tiles = [
        {
          lbl: 'High F₀.₅',
          tip: 'ReviewBench F0.5',
          rank: `#${ranks.high?.f05 ?? 1}`,
          isTop: (ranks.high?.f05 ?? 1) === 1,
          val: `${zg.high.f05.toFixed(1)}%`,
          sub: `+${f05Lead} pp vs. OhMyBug · $${rb.meanCostUsd.toFixed(2)}/PR`,
        },
        {
          lbl: 'High + med precision',
          tip: 'ReviewBench precision',
          rank: `#${ranks.hm?.p ?? 1}`,
          isTop: (ranks.hm?.p ?? 1) === 1,
          val: `${zg.hm.p.toFixed(1)}%`,
          sub: `${int(zg.hm.matchedTp)} / ${int(zg.hm.matched)} matched`,
        },
        {
          lbl: 'High precision',
          tip: 'ReviewBench precision',
          rank: `#${ranks.high?.p ?? 2}`,
          isTop: (ranks.high?.p ?? 2) === 1,
          val: `${zg.high.p.toFixed(1)}%`,
          sub: `+${pLead} pp vs. OhMyBug`,
        },
        {
          lbl: 'High-severity F1',
          tip: 'ReviewBench High F1',
          rank: `#${ranks.high?.f1 ?? 3}`,
          isTop: (ranks.high?.f1 ?? 3) === 1,
          val: `${zg.high.f1.toFixed(1)}%`,
          sub: `+${f1Lead} pp vs. Copilot Max`,
        },
      ];
      hiEl.innerHTML = `<div class="rb-highlights">${tiles.map((t) => `
        <div class="rb-tile">
          <div class="rb-tile-top">
            <span class="rb-tile-lbl" data-bench-tip="${esc(t.tip)}">${esc(t.lbl)}</span>
            <span class="rb-rank-pill${t.isTop ? ' is-first' : ''}">${esc(t.rank)} of ${totalPub + 1}</span>
          </div>
          <div class="rb-tile-val${t.isTop ? ' is-accent' : ''}">${esc(t.val)}</div>
          <div class="rb-tile-sub">${esc(t.sub)}</div>
        </div>
      `).join('')}</div>`;
    }

    const SEV_LABELS = { high: 'High', hm: 'High + Medium', med: 'Medium', all: 'All' };
    const SEV_BY_METRIC = {
      f05: ['high', 'all', 'hm'],
      p: ['hm', 'med', 'high'],
      f1: ['high', 'hm'],
      r: ['high', 'hm'],
    };
    const METRICS = [
      { id: 'f05', label: 'F₀.₅', full: 'Grounded F₀.₅' },
      { id: 'p', label: 'Precision', full: 'Grounded precision' },
      { id: 'f1', label: 'F1', full: 'Grounded F1' },
      { id: 'r', label: 'Recall', full: 'Grounded recall' },
    ];

    const allPlayers = [
      {
        id: 'zerogrep',
        isZg: true,
        label: 'ZeroGrep',
        short: 'ZeroGrep',
        sub: 'Savant 1.4 · Snap 1.3',
        officialName: 'ZeroGrep (Savant 1.4 + Snap 1.3)',
        vendor: '',
        durationS: rb.meanLatencyS,
        high: zg.high,
        hm: zg.hm,
        med: zg.med,
        all: zg.all,
      },
      ...(rb.entries || []).map((e) => ({
        ...e,
        isZg: false,
        short: e.label
          .replace('GitHub Copilot Code Review', 'Copilot')
          .replace('Intent Review Agent', 'Intent Review')
          .replace('DeepSeek Harness Reviewer', 'DeepSeek')
          .replace('Block Code Review', 'Block')
          .replace('Laude RevEngine', 'Laude')
          .replace('Cursor Bugbot', 'Cursor'),
      })),
    ];

    if (barsEl) {
      let curMet = 'f05';
      let curSev = SEV_BY_METRIC[curMet][0];
      let revealed = false;

      barsEl.innerHTML = `
        <div class="rb-toolbar">
          <div class="zg-seg" role="group" aria-label="Scoring metric" data-rb-group="met">
            ${METRICS.map((m) => `<button type="button" class="zg-seg-btn" data-rb-met="${m.id}" aria-pressed="${m.id === curMet}">${esc(m.label)}</button>`).join('')}
          </div>
          <div class="zg-seg" role="group" aria-label="Severity slice" data-rb-group="sev" id="rb-sev-seg"></div>
        </div>
        <div class="rb-board" data-revealed="false">
          <div class="rb-head">
            <span class="rb-h-rank">#</span>
            <span class="rb-h-name">System</span>
            <span class="rb-h-axis" aria-hidden="true">
              <span>0%</span><span>25%</span><span>50%</span><span>75%</span><span>100%</span>
            </span>
            <span class="rb-h-val" id="rb-head-metric">F₀.₅</span>
            <span class="rb-h-delta">vs. ZG</span>
          </div>
          <div class="rb-list" id="rb-list"></div>
        </div>
      `;

      const board = barsEl.querySelector('.rb-board');
      const listEl = barsEl.querySelector('#rb-list');
      const headMetEl = barsEl.querySelector('#rb-head-metric');
      const sevSegEl = barsEl.querySelector('#rb-sev-seg');

      function drawSevSeg() {
        const allowed = SEV_BY_METRIC[curMet] || ['high'];
        if (!allowed.includes(curSev)) curSev = allowed[0];
        sevSegEl.innerHTML = allowed.map((id) => (
          `<button type="button" class="zg-seg-btn" data-rb-sev="${id}" aria-pressed="${id === curSev}">${esc(SEV_LABELS[id])}</button>`
        )).join('');
        sevSegEl.querySelectorAll('[data-rb-sev]').forEach((btn) => {
          btn.addEventListener('click', () => {
            const next = btn.dataset.rbSev;
            if (next === curSev) return;
            curSev = next;
            sevSegEl.querySelectorAll('[data-rb-sev]').forEach((b) => b.setAttribute('aria-pressed', String(b === btn)));
            revealed = true;
            hideTip();
            drawBars();
          });
        });
      }

      function drawBars() {
        const metMeta = METRICS.find((m) => m.id === curMet) || METRICS[0];
        if (headMetEl) headMetEl.textContent = metMeta.label;
        const zVal = zg[curSev][curMet];
        const sorted = [...allPlayers].sort((a, b) => (b[curSev][curMet] - a[curSev][curMet]) || (b.isZg ? 1 : -1));
        const zIdx = sorted.findIndex((x) => x.isZg);

        listEl.innerHTML = `<div class="rb-rows" style="--rb-zg:${zVal.toFixed(2)}%">`
          + sorted.map((p, idx) => {
            const s = p[curSev];
            const val = s[curMet];
            const diff = zVal - val;
            let deltaTxt = '';
            let deltaCls = '';
            if (p.isZg) {
              deltaTxt = `$${rb.meanCostUsd.toFixed(2)}/PR`;
              deltaCls = 'is-zg';
            } else if (diff >= 0.05) {
              deltaTxt = `+${diff.toFixed(1)} pp`;
              deltaCls = 'is-lead';
            } else if (diff <= -0.05) {
              deltaTxt = `${MINUS}${Math.abs(diff).toFixed(1)} pp`;
              deltaCls = 'is-trail';
            } else {
              deltaTxt = '0.0 pp';
              deltaCls = 'is-trail';
            }
            const icon = p.isZg
              ? zgMarkSvg(14, true, 'rb-icon')
              : (p.vendor ? vendorMark(p.vendor, 14, 'rb-icon') : '<span class="rb-icon rb-icon-dot" aria-hidden="true"></span>');
            const barTier = p.isZg ? 'zg' : (idx < zIdx ? 'above' : 'below');
            const delay = (!revealed && !isReduced()) ? Math.min(280, idx * 18) : 0;
            const scale = (revealed || isReduced()) ? (val / 100).toFixed(4) : '0';
            return `<button type="button" class="rb-row${p.isZg ? ' is-zg' : ''}" data-rb-id="${esc(p.id)}">
              <span class="rb-rank">${idx + 1}</span>
              <span class="rb-name-cell">
                <span class="rb-icon-wrap" aria-hidden="true">${icon}</span>
                <span class="rb-name-text">
                  <span class="rb-name">${esc(p.label)}</span>
                  ${p.sub ? `<span class="rb-sub">${esc(p.sub)}</span>` : ''}
                </span>
              </span>
              <span class="rb-track" aria-hidden="true">
                <span class="rb-gridline" style="left:25%"></span>
                <span class="rb-gridline" style="left:50%"></span>
                <span class="rb-gridline" style="left:75%"></span>
                <span class="rb-refline" style="left:${zVal.toFixed(2)}%"></span>
                <span class="rb-fill is-${barTier}" data-target="${(val / 100).toFixed(4)}" style="transform:scaleX(${scale});transition-delay:${delay}ms"></span>
              </span>
              <span class="rb-val"><span class="sr-only">${esc(metMeta.full)} </span>${val.toFixed(1)}%</span>
              <span class="rb-delta ${deltaCls}">${esc(deltaTxt)}</span>
            </button>`;
          }).join('')
          + '</div>';

        const rowBtns = Array.from(listEl.querySelectorAll('.rb-row'));
        rowBtns.forEach((btn) => {
          const p = allPlayers.find((x) => x.id === btn.dataset.rbId);
          if (!p) return;
          const s = p[curSev];
          const icon = p.isZg ? zgMarkSvg(12, true) : (p.vendor ? vendorMark(p.vendor, 13, 'vendor-mark') : '');
          const rows = [
            ['Grounded F₀.₅', `${s.f05.toFixed(1)}%`],
            ['Precision', `${s.p.toFixed(1)}%`],
            ['Grounded F1', `${s.f1.toFixed(1)}%`],
            ['Recall', `${s.r.toFixed(1)}%`],
          ];
          if (p.isZg) {
            rows.push(['Matched TP', `${int(s.matchedTp)} / ${int(s.matched)}`]);
            rows.push(['Golden caught', `${int(s.covered)} / ${int(s.goldenTp)}`]);
            rows.push(['Cost / PR', `$${rb.meanCostUsd.toFixed(2)} ($${rb.totalCostUsd.toFixed(2)} total)`]);
            if (p.durationS) rows.push(['Mean time', `${Math.round(p.durationS)} s / PR`]);
          } else {
            const dF1 = zg[curSev].f1 - s.f1;
            const dP = zg[curSev].p - s.p;
            const dR = zg[curSev].r - s.r;
            if (p.durationS) rows.push(['Mean time', `${Math.round(p.durationS)} s / PR`]);
            rows.push(['ZG vs. this (F1)', `${dF1 >= 0 ? '+' : MINUS}${Math.abs(dF1).toFixed(1)} pp`]);
            rows.push(['ZG vs. this (P / R)', `${dP >= 0 ? '+' : MINUS}${Math.abs(dP).toFixed(1)} / ${dR >= 0 ? '+' : MINUS}${Math.abs(dR).toFixed(1)} pp`]);
          }
          const note = p.isZg
            ? `Single local run (${rb.wholeRepoRam}/${rb.nPrs} whole-repo RAM)`
            : `Official #${p.officialHighRank} high-severity · 3-round mean`;
          const html = `<div class="float-tip-title">${icon}${esc(p.officialName || p.label)}</div>`
            + `<dl class="float-tip-grid">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}</dl>`
            + `<div class="float-tip-note">${esc(note)}</div>`;
          const enter = () => {
            rowBtns.forEach((b) => { b.dataset.dim = (b === btn || b.classList.contains('is-zg')) ? '0' : '1'; });
            showTip(btn, html);
          };
          const leave = () => {
            rowBtns.forEach((b) => { delete b.dataset.dim; });
            hideTip();
          };
          btn.addEventListener('pointerenter', (e) => { if (e.pointerType !== 'touch') enter(); });
          btn.addEventListener('pointerleave', (e) => { if (e.pointerType !== 'touch') leave(); });
          btn.addEventListener('focus', enter);
          btn.addEventListener('blur', leave);
        });

        if (revealed && !isReduced()) {
          requestAnimationFrame(() => {
            listEl.querySelectorAll('.rb-fill').forEach((f) => {
              f.style.transform = `scaleX(${f.dataset.target})`;
            });
          });
        }
      }

      drawSevSeg();
      drawBars();

      const triggerReveal = () => {
        if (revealed) return;
        revealed = true;
        board.dataset.revealed = 'true';
        requestAnimationFrame(() => {
          listEl.querySelectorAll('.rb-fill').forEach((f) => {
            f.style.transform = `scaleX(${f.dataset.target})`;
          });
        });
      };

      if (isReduced() || !('IntersectionObserver' in window)) {
        triggerReveal();
      } else {
        const io = new IntersectionObserver((entries) => {
          if (entries.some((e) => e.isIntersecting)) {
            triggerReveal();
            io.disconnect();
          }
        }, { threshold: 0.12 });
        io.observe(board);
      }

      barsEl.querySelectorAll('[data-rb-met]').forEach((btn) => {
        btn.addEventListener('click', () => {
          const next = btn.dataset.rbMet;
          if (next === curMet) return;
          curMet = next;
          curSev = (SEV_BY_METRIC[curMet] || ['high'])[0];
          barsEl.querySelectorAll('[data-rb-met]').forEach((b) => b.setAttribute('aria-pressed', String(b === btn)));
          revealed = true;
          hideTip();
          drawSevSeg();
          drawBars();
        });
      });
    }

    if (paretoEl && C) {
      const HIGH_OFF = {
        zerogrep: [18, -10],
        ohmybug: [-72, -32],
        'intent-review-agent': [-104, 14],
        'copilot-code-review-high': [-34, -30],
        'laude-revengine-prime-anthropic-claude-opus-5-5': [16, -10],
        'codex-gpt-5-6-sol-max': [16, 2],
        'klaussy-claude-opus-5-5-1': [16, -10],
        qodo: [-54, -22],
        'block-review-sol-opus-off': [16, -10],
        'heydeer-deep-detailed': [-76, -10],
        'devin-ai': [-58, 4],
        'diffox-ultra': [-94, -4],
        'deepseek-harness-reviewer-deepseek-flash-high-2400': [-80, -22],
        cursor: [-62, -28],
        greptile: [16, -10],
      };
      const HM_OFF = {
        zerogrep: [18, -10],
        ohmybug: [-18, 16],
        'intent-review-agent': [-102, -32],
        'klaussy-claude-opus-5-5-1': [16, -10],
        'diffox-ultra': [-44, 14],
        'laude-revengine-prime-anthropic-claude-opus-5-5': [-60, -10],
        'block-review-sol-opus-off': [16, -12],
        'copilot-code-review-high': [16, -8],
        qodo: [16, -24],
        'devin-ai': [16, 2],
        'deepseek-harness-reviewer-deepseek-flash-high-2400': [-80, -22],
        'codex-gpt-5-6-sol-max': [16, -10],
        'heydeer-deep-detailed': [-32, -32],
        cursor: [16, 4],
        greptile: [16, -6],
      };
      const mkPts = (sev, offs) => allPlayers.map((p) => {
        const s = p[sev];
        return {
          id: p.id,
          label: p.short,
          fullLabel: p.officialName || p.label,
          tier: p.isZg ? 'zg1' : 'ref',
          vendor: p.isZg ? '' : (p.vendor || 'none'),
          x: s.r,
          y: s.p,
          linOff: offs[p.id],
          meta: [
            ['Grounded F1', `${s.f1.toFixed(1)}%`],
            ['Grounded F₀.₅', `${s.f05.toFixed(1)}%`],
            ...(p.durationS ? [['Mean time', `${Math.round(p.durationS)} s / PR`]] : []),
            ...(p.isZg ? [['Cost / PR', `$${rb.meanCostUsd.toFixed(2)}`]] : []),
          ],
          note: p.isZg ? 'Strictly dominates 11 of 14 listed rivals on both axes' : undefined,
        };
      });

      C.plot(paretoEl, {
        showTip, hideTip,
        initialView: 'rb-hm',
        views: [
          {
            id: 'rb-hm', label: 'ReviewBench · High + Med', kind: 'scatter', allowScale: false, defaultScale: 'linear',
            showFrontier: true, higherXBetter: true, xDiffLabel: 'recall', yDiffLabel: 'precision',
            xShort: 'Recall', xLabel: 'Grounded recall (%) · high + medium severity',
            xLinDomain: [15, 82], xLinTicks: [20, 30, 40, 50, 60, 70, 80],
            xTickFmt: (v) => `${v}%`,
            xValFmt: (v) => `${v.toFixed(1)}%`,
            metrics: [
              { id: 'prec', label: 'Grounded precision', yAxisLabel: 'Precision (%)', yDomain: [89.5, 99], yTicks: [90, 92, 94, 96, 98], valFmt: (y) => `${y.toFixed(1)}%`, points: mkPts('hm', HM_OFF) },
            ],
          },
          {
            id: 'rb-high', label: 'ReviewBench · High', kind: 'scatter', allowScale: false, defaultScale: 'linear',
            showFrontier: true, higherXBetter: true, xDiffLabel: 'recall', yDiffLabel: 'precision',
            xShort: 'Recall', xLabel: 'Grounded recall (%) · high severity',
            xLinDomain: [15, 84], xLinTicks: [20, 30, 40, 50, 60, 70, 80],
            xTickFmt: (v) => `${v}%`,
            xValFmt: (v) => `${v.toFixed(1)}%`,
            metrics: [
              { id: 'prec', label: 'Grounded precision', yAxisLabel: 'Precision (%)', yDomain: [89.5, 100.5], yTicks: [90, 92, 94, 96, 98, 100], valFmt: (y) => `${y.toFixed(1)}%`, points: mkPts('high', HIGH_OFF) },
            ],
          },
        ],
      });
    }
  }

  function renderLocalizationSuite() {
    if (!C) return;
    const tripEl = document.getElementById('loc-triptych-root');
    const cbLine = h1(cb?.official?.line?.f1 ?? 0.4049);
    const mlSnap = (data.bonus || []).find((x) => x.id === 'swe-multilingual')?.rows?.find((r) => r.id === 'zerogrep_locate');
    const proPrec = (data.bonus || []).find((x) => x.id === 'swe-pro')?.rows?.find((r) => r.id === 'zerogrep_precise');
    const proSnap = (data.bonus || []).find((x) => x.id === 'swe-pro')?.rows?.find((r) => r.id === 'zerogrep_locate');

    // Row 1: Published suites — always visible
    if (tripEl) {
      C.triptych(tripEl, {
        showTip, hideTip,
        panels: [
          {
            title: 'SWE-bench Lite', subtitle: 'Acc@1 (%) · n = 274', metric: 'Acc@1', unit: '%', yMax: 100,
            bars: [
              { label: 'ZeroGrep', value: h1(lite.precise.funcEdit.acc1), tier: 'zg1', meta: [['Acc@5', pct(lite.precise.funcEdit.acc5)], ['Cost', `$${lite.precise.funcEdit.cost.toFixed(4)}`]] },
              { label: 'FastCode', value: 86.1, tier: 'strong', note: 'HKU & Huawei Noah’s Ark Lab · arXiv 2603.01012' },
              { label: 'SweRankLLM', value: 83.2, tier: 'mid', note: 'Salesforce AI Research · arXiv 2505.07849' },
              { label: 'BM25', value: 36.5, tier: 'light' },
            ],
          },
          {
            title: 'Loc-Bench V1', subtitle: 'Acc@10 (%) · n = 560', metric: 'Acc@10', unit: '%', yMax: 105,
            bars: [
              { label: 'ZeroGrep', value: h1(lb.precise.allAcc10), tier: 'zg1', meta: [['Acc@5', pct(lb.precise.allAcc5)], ['Latency', `${lb.precise.latency.toFixed(1)} s`]] },
              { label: 'SweRankLLM', value: 89.8, tier: 'strong', note: 'Salesforce AI Research' },
              { label: 'LocAgent', value: 86.1, tier: 'mid', note: 'Yale NLP et al. · arXiv 2503.09089' },
              { label: 'CodeRankEmbed', value: 80.9, tier: 'mid', note: 'Nomic AI' },
              { label: 'OpenHands', value: 80.0, tier: 'light', note: 'All Hands AI' },
              { label: 'SWE-agent', value: 77.7, tier: 'light', note: 'Princeton NLP' },
            ],
          },
          {
            title: 'ContextBench', subtitle: 'Official Line F1 · n = 500', metric: 'Line F1', yMax: 48,
            bars: [
              { label: 'ZeroGrep', value: cbLine, tier: 'zg1', meta: [['File F1', '68.2'], ['Cost', '$0.051']] },
              { label: 'JiuwenSwarm', value: 38.9, tier: 'strong', note: 'Huawei openJiuwen · top of 16 on board (Dec 15)' },
              { label: 'Agentless', value: 37.6, tier: 'mid', vendor: 'openai' },
              { label: 'Claude Sonnet', value: 34.4, tier: 'mid', vendor: 'claude' },
              { label: 'DeepSeek V4', value: 33.8, tier: 'light', vendor: 'deepseek' },
              { label: 'Mistral Devstral', value: 33.2, tier: 'light', vendor: 'mistral' },
            ],
          },
        ],
      });
    }

    // Standalone SWE-bench Lite cost-accuracy Pareto scatter (always visible)
    const liteParEl = document.getElementById('lite-pareto-root');
    if (liteParEl) {
      const litePts = [
        { id: 'zg', label: 'ZeroGrep', tier: 'zg1', x: lite.precise.funcEdit.cost, y: h1(lite.precise.funcEdit.acc1), meta: [['Acc@5', pct(lite.precise.funcEdit.acc5)], ['Latency', `${lite.precise.funcEdit.latency.toFixed(1)} s`]], logOff: [16, -24], linOff: [16, -24] },
        { id: 'fc', label: 'FastCode', tier: 'ref', x: litePub('FastCode')?.cost || 0.0364, y: 86.1, note: 'HKU & Huawei Noah’s Ark Lab · arXiv 2603.01012', logOff: [16, -6], linOff: [18, -4] },
        { id: 'sr', label: 'SweRankLLM', tier: 'ref', x: 0.015, y: 83.2, note: 'Salesforce AI Research · arXiv 2505.07849', logOff: [16, 10], linOff: [18, 14] },
        { id: 'la', label: 'LocAgent', tier: 'ref', x: 0.66, y: 77.7, note: 'Yale NLP et al. · arXiv 2503.09089', logOff: [-78, -10], linOff: [-78, -10] },
        { id: 'oh', label: 'OpenHands', tier: 'ref', x: 0.79, y: 76.3, note: 'All Hands AI', logOff: [-84, 10], linOff: [-84, 10] },
      ];
      C.plot(liteParEl, {
        showTip, hideTip,
        views: [{
          id: 'lite', label: 'SWE-bench Lite', kind: 'scatter', allowScale: true, defaultScale: 'log', showFrontier: true,
          height: 320,
          xShort: 'Cost ($)', xLabel: 'Avg cost (USD) per issue',
          xLogDomain: [0.009, 1.2], xLogTicks: [0.01, 0.03, 0.1, 0.3, 1],
          xLinDomain: [0, 0.85], xLinTicks: [0, 0.2, 0.4, 0.6, 0.8],
          xTickFmt: (v) => `$${v}`,
          xValFmt: (v) => `$${v.toFixed(4)} / issue`,
          metrics: [
            { id: 'acc1', label: 'File Acc@1', yAxisLabel: 'Acc@1 (%)', yDomain: [72, 94], yTicks: [75, 80, 85, 90], valFmt: (y) => `${y.toFixed(1)}%`, points: litePts },
          ],
        }],
      });
    }

    // Row 2: Same-model controlled suites — separate, always visible
    const ctrlEl = document.getElementById('loc-ctrl-root');
    if (ctrlEl) {
      C.triptych(ctrlEl, {
        showTip, hideTip,
        panels: [
          {
            title: 'SWE-bench Multilingual', subtitle: 'Acc@5 (%) · 9 langs · 300', metric: 'Acc@5', unit: '%', yMax: 105,
            bars: [
              { label: 'ZeroGrep', value: h1(data.rivals.multilingual.zerogrep_precise.acc5), tier: 'zg1', meta: [['Acc@1', '91.0%']] },
              { label: 'Snap only', value: h1(mlSnap?.acc5 ?? 0.9867), tier: 'zg2', meta: [['Latency', '7.2 s'], ['Acc@1', '86.0%']] },
              { label: 'ripgrep agent', value: h1(data.rivals.multilingual.rg_agent.acc5), tier: 'strong', meta: [['Acc@1', '89.0%']] },
              { label: 'BM25', value: 38.3, tier: 'light' },
            ],
          },
          {
            title: 'SWE-bench Pro Hard', subtitle: 'File F1 · 51 tasks', metric: 'File F1', yMax: 80,
            bars: [
              { label: 'ZeroGrep', value: h1(proPrec?.f1 ?? 0.6663), tier: 'zg1', meta: [['Acc@1', '94.1%']] },
              { label: 'Snap only', value: h1(proSnap?.f1 ?? 0.6314), tier: 'zg2', meta: [['Latency', '6.5 s']] },
              { label: 'ripgrep agent', value: h1(data.rivals.pro.rg_agent.f1), tier: 'strong' },
              { label: 'BM25', value: 26.5, tier: 'light' },
            ],
          },
          {
            title: 'SWE-bench Live', subtitle: 'Acc@1 (%) · 300 issues', metric: 'Acc@1', unit: '%', yMax: 100,
            bars: [
              { label: 'ZeroGrep', value: h1(live.precise.acc1), tier: 'zg1', meta: [['Acc@5', pct(live.precise.acc5)]] },
              { label: 'Snap only', value: h1(live.locate.acc1), tier: 'zg2' },
              { label: 'ripgrep + LSP', value: h1(data.rivals.live.lsp_agent.acc1), tier: 'strong', note: 'Same Savant 1.4 model' },
              { label: 'ripgrep agent', value: h1(data.rivals.live.rg_agent.acc1), tier: 'mid' },
              { label: 'BM25', value: h1(live.bm25.acc1), tier: 'light' },
            ],
          },
        ],
      });
    }

    // Same-model FastAPI 20-PR retrieval (All vs Zero-keyword side by side)
    const retEl = document.getElementById('retrieval-triptych-root');
    if (retEl && p2?.arms) {
      const shortArm = { zerogrep: 'ZeroGrep', repomap_agent: 'Repo map', rag_64k: '64K RAG', rg_agent: 'ripgrep agent', structural_agent: 'ast-grep', lsp_agent: 'ripgrep + LSP', embed_rag: 'Embed RAG' };
      const mk = (field) => [...p2.arms].sort((a, b) => (b[field] || 0) - (a[field] || 0)).map((a, i) => ({
        label: shortArm[a.id] || a.label,
        value: h1(a[field] || 0),
        tier: a.id === 'zerogrep' ? 'zg1' : (i === 1 ? 'strong' : i < 4 ? 'mid' : 'light'),
        meta: [['Cost', `$${a.cost.toFixed(4)}`], ['Latency', `${a.latency.toFixed(1)} s`]],
      }));
      C.triptych(retEl, {
        showTip, hideTip, height: 168,
        panels: [
          { title: 'FastAPI 20 PRs · All files', subtitle: 'File recall (%) · same Savant 1.4', metric: 'Recall', unit: '%', yMax: 84, bars: mk('recall') },
          { title: 'FastAPI 20 PRs · Zero-keyword', subtitle: 'No shared token · 15 of 20 PRs', metric: 'Zero-kw recall', unit: '%', yMax: 84, bars: mk('zeroKw') },
        ],
      });
    }

    // FastAPI #16520 6/6 recovery matrix (same unified matrix component)
    const faEl = document.getElementById('fastapi-matrix-root');
    if (faEl && p2?.example?.files && p2?.example?.runs) {
      const order = ['zerogrep', 'embed_rag', 'rag_64k', 'rg_agent', 'structural_agent', 'lsp_agent', 'repomap_agent'];
      const names = { zerogrep: 'ZeroGrep', embed_rag: 'Embed RAG', rag_64k: '64K RAG', rg_agent: 'ripgrep agent', structural_agent: 'ast-grep', lsp_agent: 'ripgrep + LSP', repomap_agent: 'Repo map' };
      const runMap = new Map(p2.example.runs.map((r) => [r.arm, new Set(r.found || [])]));
      const rows = p2.example.files.map((f) => {
        const base = f.file.split('/').slice(-2).join('/');
        return {
          label: base,
          sub: f.nameHint ? 'name hint' : 'no keyword hint',
          values: order.map((id) => (runMap.get(id)?.has(f.file) ? '✓' : '—')),
        };
      });
      rows.push({
        label: 'FastAPI #16520 total',
        sub: '6 changed files',
        bestCol: 0,
        values: order.map((id) => `${runMap.get(id)?.size ?? 0} / 6`),
      });
      C.matrix(faEl, {
        label: 'FastAPI #16520 file recovery matrix',
        labelWidth: 34,
        columns: order.map((id) => ({ label: names[id], isZg: id === 'zerogrep' })),
        rows,
      });
    }

    // Compact public localization summary matrix
    const lmEl = document.getElementById('loc-matrix-root');
    if (lmEl) {
      C.matrix(lmEl, {
        label: 'Full public localization matrix',
        labelWidth: 27,
        columns: [
          { label: 'ZeroGrep', isZg: true },
          { label: 'FastCode' },
          { label: 'SweRankLLM' },
          { label: 'JiuwenSwarm' },
          { label: 'LocAgent' },
          { label: 'ripgrep agent' },
          { label: 'BM25' },
        ],
        rows: [
          { label: 'SWE-bench Lite', sub: 'Acc@1 · n = 274', bestCol: 0, values: ['89.1%', '86.1%', '83.2%', '—', '77.7%', '—', '36.5%'] },
          { label: 'Loc-Bench V1', sub: 'Acc@10 · n = 560', bestCol: 0, values: ['93.0%', '—', '89.8%', '—', '86.1%', '—', '—'] },
          { label: 'ContextBench', sub: 'Line F1 · n = 500', bestCol: 0, values: [cbLine.toFixed(1), '—', '—', '38.9', '—', '—', '—'] },
          { label: 'SWE-bench Live', sub: 'Acc@1 · n = 300', bestCol: 0, values: ['86.7%', '—', '—', '—', '—', '85.3%', '19.7%'] },
          { label: 'SWE-bench Multilingual', sub: 'Acc@1 · 9 langs', bestCol: 0, values: ['91.0%', '—', '—', '—', '—', '89.0%', '9.3%'] },
          { label: 'SWE-bench Pro Hard', sub: 'File F1 · n = 51', bestCol: 0, values: ['66.6', '—', '—', '—', '—', '61.8', '26.5'] },
        ],
      });
    }
  }

  function renderPracticeSuite() {
    if (!C) return;
    const raceEl = document.getElementById('race-root');
    if (raceEl && traces) {
      C.transcriptRace(raceEl, {
        traces,
        tasks: [
          { id: 's02', chip: '#16547 · 3 vs 25 reads', pr: 'FastAPI #16547', title: 'Preserve Pydantic Field() attributes in request parameters', cReads: 3, aReads: 25, cTurns: 14, aTurns: 30, cPass: true, aPass: false, cSummary: '4,188/4,188', aSummary: 'F2P 0/2' },
          { id: 'h01', chip: '#16105 · 9 vs 29 reads', pr: 'FastAPI #16105', title: 'Preserve background tasks & headers in app.frontend()', cReads: 9, aReads: 29, cTurns: traces.h01__C?.maxTurn || 18, aTurns: 30, cPass: true, aPass: false, cSummary: 'F2P pass', aSummary: 'turn limit' },
          { id: 'h06', chip: '#16579 · 4 vs 26 reads', pr: 'FastAPI #16579', title: 'Preserve form media types in OpenAPI schema', cReads: 4, aReads: 26, cTurns: traces.h06__C?.maxTurn || 13, aTurns: 30, cPass: true, aPass: true, cSummary: '4,486/4,486', aSummary: 'pass' },
        ],
      });
    }

    // Whole-repo audit Pareto scatter (Macro F1 vs Latency, Log/Linear)
    const spEl = document.getElementById('speed-plot-root');
    if (spEl && p5?.arms) {
      const lblMap = {
        zerogrep_sweep: 'ZeroGrep Snap',
        zerogrep_sweep_confirm: 'ZeroGrep + Savant',
        zerogrep: 'ZeroGrep (single)',
        rg_agent_long: 'ripgrep agent (4×)',
        structural_agent: 'ripgrep + ast-grep',
        repomap_agent: 'Repo map',
        rg_agent: 'ripgrep agent',
        lsp_agent: 'ripgrep + LSP',
        rag_64k: '64K RAG',
        embed_rag: 'Embed RAG',
      };
      const offMap = {
        zerogrep_sweep: [16, -10],
        zerogrep_sweep_confirm: [18, -10],
        rg_agent_long: [-132, -10],
        structural_agent: [14, -22],
        repomap_agent: [-76, -24],
        rg_agent: [-134, -4],
        lsp_agent: [30, -10],
        rag_64k: [41, 14],
        embed_rag: [-106, 12],
      };
      const pts = p5.arms.filter((a) => a.id !== 'zerogrep').map((a) => ({
        id: a.id, label: lblMap[a.id] || a.label,
        tier: a.id === 'zerogrep_sweep_confirm' ? 'zg1' : a.id === 'zerogrep_sweep' ? 'zg2' : 'ref',
        x: a.latency, y: h1(a.f1),
        off: offMap[a.id],
        meta: [['Recall', pct(a.recall)], ['Precision', pct(a.precision)], ['Cost / rule', `$${a.cost.toFixed(4)}`]],
      }));
      C.plot(spEl, {
        showTip, hideTip,
        views: [{
          id: 'audit', label: 'Whole-repo audit', kind: 'scatter', allowScale: true, defaultScale: 'log',
          height: 310,
          xShort: 'Latency (s)', xLabel: 'Median seconds per rule (19 rules × 1,073 functions)',
          xLogDomain: [8, 450], xLogTicks: [10, 30, 100, 300],
          xLinDomain: [0, 360], xLinTicks: [0, 60, 120, 180, 240, 300, 360],
          xTickFmt: (v) => `${v}s`,
          xValFmt: (v) => `${v.toFixed(1)} s / rule`,
          metrics: [{
            id: 'f1', label: 'Macro F1', yAxisLabel: 'Macro F1', yDomain: [0, 96], yTicks: [0, 20, 40, 60, 80],
            valFmt: (y) => y.toFixed(1),
            points: pts,
            trajectories: [{ ids: ['zerogrep_sweep', 'zerogrep_sweep_confirm'], primary: true }, { ids: ['rg_agent', 'rg_agent_long'] }],
          }],
        }],
      });
    }

    // Paired Claude Code (Claude Opus 5.5, effort=high) A/B strip + cohort breakdown (n=23)
    const impEl = document.getElementById('impact-strip-root');
    const abTblEl = document.getElementById('impact-table-root');
    const ab = frontier?.opus55Ab;
    const fmtTok = (n) => (n >= 1e6 ? `${(n / 1e6).toFixed(n >= 10e6 ? 1 : 2)}M` : `${Math.round(n / 1e3)}K`);
    const fmtDelta = (bVal, zVal) => {
      if (!bVal) return '—';
      const p = ((zVal / bVal) - 1) * 100;
      const sign = p < 0 ? MINUS : '+';
      return `${sign}${Math.abs(p).toFixed(1)}%`;
    };
    const fmtDur = (s) => (s >= 600 ? `${Math.round(s / 60)}m` : `${s}s`);

    if (impEl && ab?.exhaustive13) {
      const e = ab.exhaustive13;
      const a = ab.all23;
      const drawStrip = (mode) => {
        const s = mode === 'all' ? a : e;
        const cells = [
          { d: fmtDelta(s.baseline.tok, s.with_zerogrep.tok), l: 'Agent tokens', s: `${fmtTok(s.baseline.tok)} → ${fmtTok(s.with_zerogrep.tok)}` },
          { d: fmtDelta(s.baseline.cost, s.with_zerogrep.cost), l: 'Total cost', s: `$${s.baseline.cost.toFixed(2)} → $${s.with_zerogrep.cost.toFixed(2)} (incl. $${s.with_zerogrep.subq.toFixed(2)} SubQ)` },
          { d: fmtDelta(s.baseline.tools, s.with_zerogrep.tools), l: 'Tool calls', s: `${s.baseline.tools} → ${s.with_zerogrep.tools}` },
          mode === 'all'
            ? { d: `${(s.with_zerogrep.wall / s.baseline.wall).toFixed(1)}×`, l: 'Wall time', s: `${fmtDur(Math.round(s.baseline.wall))} → ${fmtDur(Math.round(s.with_zerogrep.wall))}`, muted: true }
            : { d: '16 / 17', l: 'VulnBench ≥500K', s: '0 FP vs. 15/17, 1 FP (97.0% F1)' },
        ];
        impEl.innerHTML = cells.map((x) => `<div class="zg-imp-cell"><span class="zg-imp-delta"${x.muted ? ' style="color:var(--ink-primary);"' : ''}>${x.d}</span><span class="zg-imp-lbl">${x.l}</span><span class="zg-imp-sub">${x.s}</span></div>`).join('');
      };
      drawStrip('exhaustive');

      if (abTblEl && ab.cohorts) {
        const exRows = ab.cohorts.filter((x) => x.group === 'exhaustive');
        const ctRows = ab.cohorts.filter((x) => x.group === 'control');
        const renderRow = (r) => {
          const tokCls = r.zt < r.bt ? ' style="color:var(--ink-accent);font-weight:500;"' : ' style="color:var(--ink-secondary);"';
          const costCls = r.zc < r.bc ? ' style="color:var(--ink-accent);font-weight:500;"' : ' style="color:var(--ink-secondary);"';
          const qualHtml = r.group === 'control'
            ? `<strong style="color:var(--ink-primary);font-weight:500;">${esc(r.baseQual)}</strong> → <span style="color:var(--ink-tertiary);">${esc(r.zgQual)}</span>`
            : `<span style="color:var(--ink-tertiary);">${esc(r.baseQual)}</span> → <strong style="color:var(--ink-primary);font-weight:500;">${esc(r.zgQual)}</strong>`;
          return `<tr>
            <th scope="row"><div class="cell-strong">${esc(r.label)} <span style="color:var(--ink-tertiary);font-weight:400;">(n=${r.n})</span></div><div style="font-size:0.75rem;color:var(--ink-tertiary);">${esc(r.scope)}</div></th>
            <td class="cell-num"><div${tokCls}>${fmtDelta(r.bt, r.zt)}</div><div style="font-size:0.71875rem;color:var(--ink-tertiary);">${fmtTok(r.bt)} → ${fmtTok(r.zt)}</div></td>
            <td class="cell-num"><div${costCls}>${fmtDelta(r.bc, r.zc)}</div><div style="font-size:0.71875rem;color:var(--ink-tertiary);">$${r.bc.toFixed(2)} → $${r.zc.toFixed(2)}</div></td>
            <td class="cell-num">${r.btl} → ${r.ztl}</td>
            <td style="font-size:0.8125rem;color:var(--ink-secondary);">${qualHtml}</td>
          </tr>`;
        };
        abTblEl.innerHTML = `<div class="table-scroll">
          <table class="booktabs" style="min-width:42rem;">
            <colgroup>
              <col style="width:27%" />
              <col style="width:17%" />
              <col style="width:17%" />
              <col style="width:12%" />
              <col style="width:27%" />
            </colgroup>
            <thead>
              <tr>
                <th scope="col">Cohort</th>
                <th scope="col">Agent tokens</th>
                <th scope="col">Total cost</th>
                <th scope="col">Tools</th>
                <th scope="col">Quality (base → +ZG)</th>
              </tr>
            </thead>
            <tbody>
              ${exRows.map(renderRow).join('')}
              <tr style="border-block-start:1.5px solid var(--line-strong);background:var(--bg-accent-subtle);">
                <th scope="row" class="cell-strong">Exhaustive subtotal (n=13)</th>
                <td class="cell-num cell-strong" style="color:var(--ink-accent);">${fmtDelta(e.baseline.tok, e.with_zerogrep.tok)}</td>
                <td class="cell-num cell-strong" style="color:var(--ink-accent);">${fmtDelta(e.baseline.cost, e.with_zerogrep.cost)}</td>
                <td class="cell-num cell-strong">${e.baseline.tools} → ${e.with_zerogrep.tools}</td>
                <td style="font-size:0.75rem;color:var(--ink-secondary);">${fmtDur(Math.round(e.baseline.wall))} → ${fmtDur(Math.round(e.with_zerogrep.wall))} wall</td>
              </tr>
              ${ctRows.map(renderRow).join('')}
            </tbody>
          </table>
        </div>`;
      }

      const modeToggle = document.getElementById('impact-mode-toggle');
      if (modeToggle) {
        modeToggle.querySelectorAll('button[data-mode]').forEach((btn) => {
          btn.addEventListener('click', () => {
            const m = btn.dataset.mode;
            modeToggle.querySelectorAll('button[data-mode]').forEach((b) => {
              b.setAttribute('aria-pressed', b === btn ? 'true' : 'false');
              b.classList.toggle('is-active', b === btn);
            });
            drawStrip(m);
          });
        });
      }
    }
  }

  /* -------------------------------------------------------------------------
   * 10. Click-to-play launch video (0 bytes transferred until clicked)
   * ---------------------------------------------------------------------- */
  function initVideo() {
    const shell = document.getElementById('launch-video-shell');
    const video = document.getElementById('launch-video');
    const btn = document.getElementById('launch-video-play');
    if (!shell || !video || !btn) return;
    btn.addEventListener('click', () => {
      const src = video.querySelector('source[data-src]');
      if (src && !src.getAttribute('src')) {
        src.setAttribute('src', src.getAttribute('data-src'));
        video.load();
      }
      video.controls = true;
      shell.dataset.playing = 'true';
      const p = video.play();
      if (p && p.catch) p.catch(() => {});
      video.focus({ preventScroll: true });
    });
  }

  /* -------------------------------------------------------------------------
   * 11. Interactive step-card <-> SVG architecture stage highlight
   * ---------------------------------------------------------------------- */
  function initArchLink() {
    const list = document.getElementById('arch-steps');
    const diagram = document.getElementById('arch-diagram');
    if (!list || !diagram) return;
    list.querySelectorAll('[data-stage]').forEach((card) => {
      const st = card.dataset.stage;
      const on = () => { diagram.dataset.focusStage = st; };
      const off = () => { delete diagram.dataset.focusStage; };
      card.addEventListener('pointerenter', (e) => { if (e.pointerType !== 'touch') on(); });
      card.addEventListener('pointerleave', (e) => { if (e.pointerType !== 'touch') off(); });
      card.addEventListener('focus', on);
      card.addEventListener('blur', off);
    });
  }

  /* -------------------------------------------------------------------------
   * 12. Zero-reflow IntersectionObserver scrollspy & cached indicator offsets
   * ---------------------------------------------------------------------- */
  function initScrollSpy() {
    const sideLinks = Array.from(document.querySelectorAll('.side-nav-link[href^="#"]'));
    const topLinks = Array.from(document.querySelectorAll('.topbar-link[href^="#"]'));
    const topSub = document.querySelector('.topbar-sub');
    const indicator = document.querySelector('.side-nav-indicator');
    const ids = [...new Set(sideLinks.map((a) => a.getAttribute('href').slice(1)))];
    const sections = ids.map((id) => document.getElementById(id)).filter(Boolean);
    if (!sections.length) return;

    const sideMap = new Map(sideLinks.map((a) => [a.getAttribute('href').slice(1), a]));
    const topMap = new Map(topLinks.map((a) => [a.getAttribute('href').slice(1), a]));
    const yCache = new Map();
    let currentId = '';

    function measureRail() {
      if (!indicator) return;
      const ih = indicator.offsetHeight || 15;
      sideLinks.forEach((a) => {
        yCache.set(a.getAttribute('href').slice(1), Math.round(a.offsetTop + (a.offsetHeight - ih) / 2));
      });
      if (currentId && yCache.has(currentId)) {
        indicator.style.transform = `translateY(${yCache.get(currentId)}px)`;
      }
    }

    function setActive(id) {
      if (!id || id === currentId) return;
      if (currentId) {
        sideMap.get(currentId)?.removeAttribute('aria-current');
        topMap.get(currentId)?.removeAttribute('aria-current');
      }
      currentId = id;
      sideMap.get(id)?.setAttribute('aria-current', 'true');
      const topEl = topMap.get(id);
      if (topEl) {
        topEl.setAttribute('aria-current', 'true');
        if (topSub && topSub.scrollWidth > topSub.clientWidth) {
          const left = topEl.offsetLeft;
          const right = left + topEl.offsetWidth;
          if (left < topSub.scrollLeft + 16) {
            topSub.scrollTo({ left: Math.max(0, left - 20), behavior: isReduced() ? 'auto' : 'smooth' });
          } else if (right > topSub.scrollLeft + topSub.clientWidth - 28) {
            topSub.scrollTo({ left: right - topSub.clientWidth + 32, behavior: isReduced() ? 'auto' : 'smooth' });
          }
        }
      }
      if (indicator && yCache.has(id)) {
        indicator.style.transform = `translateY(${yCache.get(id)}px)`;
        indicator.style.opacity = '1';
      }
    }

    if ('IntersectionObserver' in window) {
      const visible = new Set();
      const io = new IntersectionObserver((entries) => {
        entries.forEach((e) => {
          if (e.isIntersecting) visible.add(e.target.id);
          else visible.delete(e.target.id);
        });
        if (visible.size) {
          const first = ids.find((id) => visible.has(id));
          if (first) setActive(first);
        }
      }, { rootMargin: '-18% 0px -62% 0px', threshold: 0 });
      sections.forEach((sec) => io.observe(sec));
    }

    if (topSub) {
      const syncTopFade = () => {
        topSub.dataset.scrolledStart = topSub.scrollLeft > 4 ? 'true' : 'false';
        topSub.dataset.scrolledEnd = topSub.scrollLeft + topSub.clientWidth >= topSub.scrollWidth - 4 ? 'true' : 'false';
      };
      topSub.addEventListener('scroll', syncTopFade, { passive: true });
      window.addEventListener('resize', syncTopFade, { passive: true });
      syncTopFade();
    }

    if ('ResizeObserver' in window && indicator && indicator.parentElement) {
      new ResizeObserver(measureRail).observe(indicator.parentElement);
    }
    requestAnimationFrame(() => {
      measureRail();
      setActive(sections[0].id);
    });
  }

  /* -------------------------------------------------------------------------
   * Concise hover explanations on benchmark names
   * ---------------------------------------------------------------------- */
  const BENCH_TIPS = {
    ReviewBench: 'GitHub’s open AI code-review benchmark (review-bench.ai): 219 real-world pull requests across 187 repositories with 2,591 human-reviewed golden true-positive findings (179 high, 881 medium, 1,531 low). Candidate findings are semantically matched per file against the golden set; the default leaderboard ranks systems by high-severity grounded F1.',
    'ReviewBench High F1': 'Harmonic mean of grounded precision and grounded recall on the 179 high-severity golden true-positive findings across all 219 ReviewBench pull requests. This is the default ranking metric on review-bench.ai.',
    'ReviewBench precision': 'Share of matched candidate findings that correspond to golden true positives (unmatched findings are excluded from grounded precision).',
    'ReviewBench F0.5': 'Precision-weighted harmonic mean (β = 0.5) of grounded precision and grounded recall, weighting precision twice as heavily as recall.',
    'ReviewBench · High': 'High-severity slice of GitHub ReviewBench (219 PRs, 179 golden TPs), plotting grounded recall against grounded precision. Higher and farther right is stronger.',
    'ReviewBench · High + Med': 'Combined high- and medium-severity slice of GitHub ReviewBench (219 PRs, 1,060 golden TPs), plotting grounded recall against grounded precision.',
    'VulnBench 2.0': 'Snyk Labs security-audit benchmark covering 20 real-world applications and 108 attacker-reachable vulnerabilities (oracle and PoC files stripped). Systems audit each codebase from scratch to locate valid vulnerabilities; scored by the official TypeScript scorer using Micro F1.',
    'VulnBench ≥500K': 'The largest-repository subset of Snyk VulnBench 2.0: 3 applications above 500K tokens (iguana 634K, lastsaas 585K, saas-starter-kit 541K) containing 17 attacker-reachable vulnerabilities. Tests whether auditing keeps catching flaws as codebase size grows.',
    'VulnBench cost': 'Total API spend across a full run of all 20 Snyk VulnBench 2.0 applications (108 vulnerabilities).',
    CodeReview50: 'Pull-request review benchmark of 50 real-world PRs with 136 ground-truth defect findings on the Kodus rubric. Given a PR diff and repository context, systems report bugs and defects; findings are matched against goldens by an isolated Claude Haiku judge.',
    'CodeReview50 recall': 'Share of the 136 ground-truth defect findings caught across 50 real-world pull requests on the Kodus CodeReview50 rubric, matched by an isolated Claude Haiku judge.',
    'CodeReview50 F2': 'Recall-weighted Micro F2 across the 50 pull requests (136 golden findings) in CodeReview50 under the Kodus rubric and Claude Haiku judge. F2 weights recall twice as heavily as precision.',
    'CodeReview50 Martian': 'The same 50 real-world pull requests from CodeReview50 graded against the Martian rubric (173 golden findings). Review comments are matched against reference defects by an isolated Claude Opus judge and scored with All F1.',
    'CodeReview50 cost': 'Mean API spend per pull request averaged over all 50 real-world PRs in CodeReview50.',
    PatchlessBench: 'Commit-triage benchmark for spotting silent security fixes hidden among routine commits. The public split contains 40 episodes of 200 commits each (8,000 commits total, 35 real silent fixes, 11 negative episodes with none), graded under a strict 300-second deadline per episode.',
    'SWE-bench Lite': 'File-localization evaluation on the 274 function-edit issues (of 300) from SWE-bench Lite across 12 Python repositories (2013–2023). Given only the GitHub issue text at the base commit, the task is to rank the single edited source file first (Acc@1).',
    'Loc-Bench V1': 'Repository-level localization benchmark from the LocAgent paper (ACL 2025): 560 Python issues across 165 repositories spanning bug reports, feature requests, performance issues, and security flaws. Acc@10 requires every gold file edited by the patch to appear in the top 10.',
    ContextBench: 'Fine-grained context-retrieval benchmark (2026) with 500 verified tasks across 58 repositories in 8 languages (Python, TypeScript, JavaScript, Go, C, Rust, Java, C++). Unlike file-only ranking, systems must return the exact relevant line spans; scored by official Line F1.',
    'SWE-bench Multilingual': 'File-localization evaluation on 300 GitHub issues across 41 repositories in 9 non-Python languages (C, C++, Go, Java, JavaScript, TypeScript, PHP, Ruby, Rust). Given an issue, systems localize the files edited by the reference patch; no patch generation or tests are scored.',
    'SWE-bench Pro Hard': 'Hard multi-file localization subset of SWE-bench Pro: 51 tasks across 11 repositories in Go, Python, JavaScript, and TypeScript, averaging 5.6 gold files per task (including newly created files). Scored by File F1 using the full task prompt.',
    'SWE-bench Live': 'Contamination-resistant localization split of 300 GitHub issues created between October 2024 and March 2025 across 70 repositories (117 single-file, 183 multi-file; 3.38 gold files on average). Given only the issue text at the base commit, systems localize the edited files.',
    'FastAPI 20 PRs · All files': 'Controlled whole-stack retrieval evaluation on 20 merged FastAPI pull requests (2.54M-token repository with dependencies and history). File paths are stripped from each prompt, and systems retrieve the changed files on the same base model.',
    'FastAPI 20 PRs · Zero-keyword': 'The 15-PR slice of the 20-PR FastAPI retrieval set where a changed file shares zero tokens—neither path nor modified symbol name—with the prompt, so plain lexical search cannot match it directly.',
    'FastAPI #16520 total': 'Per-file breakdown of a single merged FastAPI pull request touching 6 files: 1 file hinted by name in the request and 5 related files with no shared keyword hints.',
    'Whole-repo audit': 'Repository-wide invariant checking: 19 plain-English audit rules evaluated against every function (1,073 total) in mcp-python-sdk v2.1.0. Compares detection quality (Macro F1) against median wall-clock seconds per rule.',
    'Prefix cache': 'Sequential editing workload applying 10 consecutive working-tree edits across FastAPI, Starlette, and Pydantic on a 2.54M-token base repository. Each step asks an edit-aware question and records KV prefix cache hit rate and time to first token (TTFT).',
  };

  function bindBenchTips() {
    document.querySelectorAll('[data-bench-tip]').forEach((el) => {
      const initKey = el.dataset.benchTip;
      if (!initKey || !BENCH_TIPS[initKey]) return;
      const isSelectWrap = el.classList.contains('zg-sel-view-wrap');
      const isInsideInteractive = Boolean(el.closest('a, button, label, select'));
      if (!isSelectWrap) el.classList.add('bench-tip');
      if (!isInsideInteractive) el.tabIndex = 0;

      const placement = el.closest('.zg-mx-rowhead') ? 'side' : 'top';
      const enter = () => {
        const key = el.dataset.benchTip;
        const desc = BENCH_TIPS[key];
        if (!desc) return;
        showTip(el, `<div class="float-tip-title">${esc(key)}</div><div class="float-tip-desc">${esc(desc)}</div>`, { placement, kind: 'bench' });
      };
      el.addEventListener('pointerenter', (e) => { if (e.pointerType !== 'touch') enter(); });
      el.addEventListener('pointerleave', (e) => { if (e.pointerType !== 'touch') hideTip(); });
      el.addEventListener('mousedown', hideTip);
      if (!isInsideInteractive || isSelectWrap) {
        el.addEventListener('focusin', enter);
        el.addEventListener('focusout', hideTip);
      }
    });
  }

  /* -------------------------------------------------------------------------
   * Boot
   * ---------------------------------------------------------------------- */
  renderHeroLedger();
  renderInstallDock();
  renderCachePlot();
  renderFrontierSuite();
  renderReviewBench();
  renderLocalizationSuite();
  renderPracticeSuite();
  bindBenchTips();
  initVideo();
  initArchLink();
  bindCopy(document);
  document.querySelectorAll('.vendor-slot[data-vendor]').forEach((el) => {
    el.innerHTML = vendorMark(el.dataset.vendor, 12, 'vendor-mark');
  });
  initScrollSpy();
})();
