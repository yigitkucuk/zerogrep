/*
 * ZeroGrep — Unified Editorial Chart Suite (charts.js)
 * Inspired by Cognition FrontierCode 2.0 & Artificial Analysis.
 * Three core chart primitives + live transcript race on warm archival paper:
 *   1. triptych(el, opts)       — Side-by-side column charts with bar-base vendor marks
 *   2. plot(el, opts)           — Dotted-grid Pareto scatter & line curves (Log/Linear + inline chips)
 *   3. matrix(el, opts)         — Transposed model-column hairline table with vendor headers
 *   4. transcriptRace(el, opts) — Live side-by-side white-sheet execution race
 */
(function (global) {
  'use strict';

  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const isReduced = () => window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const vMark = (idOrLabel, size, cls, opts) => (window.__zgVendors ? window.__zgVendors.svg(idOrLabel, size, cls, opts) : '');
  const vKeyOf = (idOrLabel) => {
    const V = window.__zgVendors;
    if (!V || !idOrLabel) return '';
    return V.PATHS[idOrLabel] ? idOrLabel : V.detect(idOrLabel);
  };

  function zgDiamond(size = 16, contour = true, cls = '') {
    const pad = contour ? 0.9 : 0;
    const w = 20 + 2 * pad;
    const h = 24 + 2 * pad;
    const body = 'M10 0 20 5.86V18.14L10 24 0 18.14V5.86ZM10 4.7 5.99 12 10 19.3 14.01 12Z';
    const f1 = contour ? '#E9ECF1' : '#D3E6FC';
    const f2 = contour ? '#D3D8E0' : '#A8CEF8';
    return `<svg width="${((size * w) / h).toFixed(2)}" height="${size}" viewBox="${-pad} ${-pad} ${w} ${h}" aria-hidden="true"${cls ? ` class="${cls}"` : ''}>`
      + `<path fill-rule="evenodd" d="${body}" fill="#FFFFFF"/>`
      + `<path d="M10 0V4.7L3.4 7.82ZM0 5.86 3.4 7.82 5.99 12 3.4 16.18ZM20 18.14 16.6 16.18 14.01 12 16.6 7.82ZM10 24V19.3L16.6 16.18Z" fill="${f1}"/>`
      + `<path d="M10 0 0 5.86 3.4 7.82ZM10 0 20 5.86 16.6 7.82ZM10 24 0 18.14 3.4 16.18ZM10 24 20 18.14 16.6 16.18Z" fill="${f2}"/>`
      + (contour ? `<path d="${body}" fill="none" stroke="#08090C" stroke-width="1.5" stroke-linejoin="round"/>` : '')
      + '</svg>';
  }

  function revealOnce(el) {
    if (isReduced() || !('IntersectionObserver' in window)) {
      el.dataset.revealed = 'true';
      return;
    }
    const io = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) {
        requestAnimationFrame(() => { el.dataset.revealed = 'true'; });
        io.disconnect();
      }
    }, { threshold: 0.12 });
    io.observe(el);
  }

  /* -------------------------------------------------------------------------
   * 1. Triptych: N side-by-side column charts (Cognition Image 1)
   * ---------------------------------------------------------------------- */
  function triptych(el, { panels, height = 196, showTip, hideTip }) {
    if (!el || !panels?.length) return;
    el.innerHTML = `<div class="zg-triptych" style="--trip-cols:${panels.length}" data-revealed="false">`
      + panels.map((p, pi) => {
        const yMax = p.yMax || Math.max(...p.bars.map((b) => b.value)) * 1.16;
        const n = p.bars.length;
        return `
          <div class="zg-trip-col">
            <div class="zg-trip-title"><span data-bench-tip="${esc(p.title)}">${esc(p.title)}</span></div>
            ${p.subtitle ? `<div class="zg-trip-sub">${esc(p.subtitle)}</div>` : ''}
            <div class="zg-trip-plot" style="--trip-bars:${n};height:${height + 30}px;">
              ${p.bars.map((b, bi) => {
                const isZg = b.tier === 'zg1' || b.tier === 'zg2';
                const vKey = isZg ? '' : vKeyOf(b.vendor || b.fullLabel || b.label);
                const isNeutral = Boolean(vKey && window.__zgVendors?.isNeutralBar?.(vKey));
                const bh = Math.max(4, Math.round((b.value / yMax) * height));
                const d = isReduced() ? 0 : Math.min(340, pi * 70 + bi * 34);
                const vSz = vKey === 'hku' ? 19 : (vKey === 'openhands' ? 15 : 14);
                const mark = isZg
                  ? (bh >= 26 ? zgDiamond(14, false, 'zg-bar-mark') : '')
                  : (vKey && bh >= 28 ? vMark(vKey, vSz, 'zg-bar-vmark', { onDark: isNeutral ? b.tier === 'strong' : true }) : '');
                const fmt = p.fmt ? p.fmt(b.value) : b.value.toFixed(1);
                return `
                  <button type="button" class="zg-bar-slot" data-pi="${pi}" data-bi="${bi}"
                    aria-label="${esc(`${p.title} — ${b.label}: ${fmt}${p.unit || ''}`)}">
                    <span class="zg-bar-val${isZg ? ' is-zg' : ''}" style="transition-delay:${d + 90}ms">${esc(fmt)}</span>
                    <span class="zg-bar" data-tier="${esc(b.tier)}"${vKey && !isNeutral ? ` data-vendor="${esc(vKey)}"` : ''} style="height:${bh}px;transition-delay:${d}ms">${mark}</span>
                  </button>
                `;
              }).join('')}
            </div>
            <div class="zg-trip-labels" style="--trip-bars:${n};">
              ${p.bars.map((b) => {
                const isZg = b.tier === 'zg1' || b.tier === 'zg2';
                return `<span class="zg-trip-lbl${isZg ? ' is-zg' : ''}"><span>${esc(b.label)}</span></span>`;
              }).join('')}
            </div>
          </div>
        `;
      }).join('')
      + '</div>';

    const root = el.querySelector('.zg-triptych');
    if (showTip && hideTip) {
      root.querySelectorAll('.zg-bar-slot').forEach((btn) => {
        const pi = Number(btn.dataset.pi);
        const bi = Number(btn.dataset.bi);
        const p = panels[pi];
        const b = p.bars[bi];
        const isZg = b.tier === 'zg1' || b.tier === 'zg2';
        const fmt = p.fmt ? p.fmt(b.value) : b.value.toFixed(1);
        const icon = isZg ? zgDiamond(12, true) : vMark(b.vendor || b.label, 13, 'vendor-mark');
        const rows = [
          `<dt>${esc(p.metric || 'Score')}</dt><dd>${esc(fmt)}${esc(p.unit || '')}</dd>`,
          ...(b.meta || []).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`),
        ].join('');
        const html = `<div class="float-tip-title">${icon}${esc(b.fullLabel || b.label)}</div><dl class="float-tip-grid">${rows}</dl>${b.note ? `<div class="float-tip-note">${esc(b.note)}</div>` : ''}`;
        const siblings = btn.closest('.zg-trip-col').querySelectorAll('.zg-bar-slot');
        const enter = () => {
          siblings.forEach((s) => { s.dataset.dim = s === btn ? '0' : '1'; });
          showTip(btn, html);
        };
        const leave = () => {
          siblings.forEach((s) => { delete s.dataset.dim; });
          hideTip();
        };
        btn.addEventListener('pointerenter', (e) => { if (e.pointerType !== 'touch') enter(); });
        btn.addEventListener('pointerleave', (e) => { if (e.pointerType !== 'touch') leave(); });
        btn.addEventListener('focus', enter);
        btn.addEventListener('blur', leave);
      });
    }
    revealOnce(root);
  }

  /* -------------------------------------------------------------------------
   * 2. Plot: Dotted-grid Pareto scatter & line curves (Cognition Images 2–4)
   * ---------------------------------------------------------------------- */
  function plot(el, { views, initialView, showTip, hideTip }) {
    if (!el || !views?.length) return;
    let curView = views.find((v) => v.id === initialView) || views[0];
    let curMetric = curView.metrics[0];
    let curScale = curView.defaultScale || 'log';

    el.innerHTML = `<div class="zg-plot">
      <div class="zg-plot-head">
        <span class="zg-axis-chip zg-plot-ychip"></span>
        <div class="zg-plot-titlebar">
          ${views.length > 1
            ? `<label class="zg-chip-select zg-sel-view-wrap" data-bench-tip="${esc(curView.label)}"><span class="sr-only">Benchmark</span><select class="zg-sel-view">${views.map((v) => `<option value="${esc(v.id)}">${esc(v.label)}</option>`).join('')}</select><svg class="zg-chev" width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><path d="M2 3.5L5 6.5L8 3.5" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg></label>`
            : `<span class="zg-plot-static" data-bench-tip="${esc(curView.label)}">${esc(curView.label)}</span>`
          }
          <span class="zg-metric-wrap"></span>
          <span class="zg-plot-vs">vs</span>
          <span class="zg-chip-pill zg-plot-xname"></span>
        </div>
        <div class="zg-scale-wrap"></div>
      </div>
      <div class="zg-plot-svgwrap"></div>
      <div class="zg-plot-foot">
        <span class="zg-plot-note"></span>
        <span class="zg-axis-chip zg-plot-xchip"></span>
      </div>
    </div>`;

    const selView = el.querySelector('.zg-sel-view');
    const selViewWrap = el.querySelector('.zg-sel-view-wrap');
    const metricWrap = el.querySelector('.zg-metric-wrap');
    const yChip = el.querySelector('.zg-plot-ychip');
    const xChip = el.querySelector('.zg-plot-xchip');
    const xName = el.querySelector('.zg-plot-xname');
    const scaleWrap = el.querySelector('.zg-scale-wrap');
    const svgWrap = el.querySelector('.zg-plot-svgwrap');
    const noteEl = el.querySelector('.zg-plot-note');

    function rebuildMetricSelect() {
      if (curView.metrics.length > 1) {
        metricWrap.innerHTML = `<label class="zg-chip-select"><span class="sr-only">Metric</span><select class="zg-sel-metric">${curView.metrics.map((m) => `<option value="${esc(m.id)}">${esc(m.label)}</option>`).join('')}</select><svg class="zg-chev" width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><path d="M2 3.5L5 6.5L8 3.5" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg></label>`;
        const sm = metricWrap.querySelector('.zg-sel-metric');
        sm.value = curMetric.id;
        sm.addEventListener('change', () => {
          curMetric = curView.metrics.find((m) => m.id === sm.value) || curView.metrics[0];
          render();
        });
      } else {
        metricWrap.innerHTML = `<span class="zg-chip-pill">${esc(curMetric.label)}</span>`;
      }
    }

    function rebuildScale() {
      if (!curView.allowScale) {
        scaleWrap.innerHTML = '';
        return;
      }
      scaleWrap.innerHTML = `<div class="zg-scale-ctrl" role="group" aria-label="Horizontal axis scale">
        <span class="zg-scale-lbl">SCALE</span>
        <button type="button" class="zg-scale-btn" data-sc="log" aria-pressed="${curScale === 'log'}">Log</button>
        <button type="button" class="zg-scale-btn" data-sc="linear" aria-pressed="${curScale === 'linear'}">Linear</button>
      </div>`;
      scaleWrap.querySelectorAll('.zg-scale-btn').forEach((b) => {
        b.addEventListener('click', () => {
          curScale = b.dataset.sc;
          rebuildScale();
          render();
        });
      });
    }

    function render() {
      const m = curMetric;
      yChip.textContent = m.yAxisLabel || `${m.label} (%)`;
      xName.textContent = curView.xShort || curView.xLabel;
      xChip.textContent = curView.xLabel;
      const noteTxt = m.note || curView.note || '';
      noteEl.textContent = noteTxt;
      noteEl.hidden = !noteTxt;

      const W = 860;
      const H = curView.height || 380;
      const pad = { l: 54, r: 34, t: 22, b: 36 };
      const pw = W - pad.l - pad.r;
      const ph = H - pad.t - pad.b;

      const isLog = curView.allowScale && curScale === 'log';
      const [xMin, xMax] = isLog ? curView.xLogDomain : curView.xLinDomain;
      const [yMin, yMax] = m.yDomain || [0, 100];

      const sx = (x) => {
        if (isLog) {
          const u = (Math.log10(Math.max(xMin, x)) - Math.log10(xMin)) / (Math.log10(xMax) - Math.log10(xMin));
          return pad.l + u * pw;
        }
        return pad.l + ((x - xMin) / (xMax - xMin)) * pw;
      };
      const sy = (y) => pad.t + ph - ((y - yMin) / (yMax - yMin)) * ph;

      const xTicks = isLog ? curView.xLogTicks : curView.xLinTicks;
      const yTicks = m.yTicks || [0, 20, 40, 60, 80, 100];

      const gridY = yTicks.map((t) => {
        const y = sy(t);
        const base = t === yMin;
        return `<line x1="${pad.l}" y1="${y.toFixed(1)}" x2="${W - pad.r}" y2="${y.toFixed(1)}" class="${base ? 'zg-grid-base' : 'zg-grid-line'}"/>`
          + `<text x="${pad.l - 12}" y="${(y + 4).toFixed(1)}" text-anchor="end" class="zg-tick-txt">${esc(m.yTickFmt ? m.yTickFmt(t) : String(t))}</text>`;
      }).join('');

      const gridX = xTicks.map((t) => {
        const x = sx(t);
        return `<line x1="${x.toFixed(1)}" y1="${pad.t}" x2="${x.toFixed(1)}" y2="${H - pad.b}" class="zg-grid-line"/>`
          + `<text x="${x.toFixed(1)}" y="${H - pad.b + 22}" text-anchor="middle" class="zg-tick-txt">${esc(curView.xTickFmt ? curView.xTickFmt(t) : String(t))}</text>`;
      }).join('');

      let bodySvg = '';
      let boxes = [];
      if (curView.kind === 'line') {
        // Multi-series line chart (Cognition Image 2)
        bodySvg = (m.series || []).map((s, si) => {
          const pts = s.points.map((pt) => `${sx(pt.x).toFixed(1)},${sy(pt.y).toFixed(1)}`).join(' ');
          const anchor = s.points[s.labelIdx !== undefined ? s.labelIdx : s.points.length - 1];
          const lx = sx(anchor.x);
          const ly = sy(anchor.y);
          const tagW = Math.round(s.label.length * 6.0 + 18);
          const rawX = s.labelAnchor === 'center' ? lx - tagW / 2 : (s.labelAnchor === 'start' ? lx : lx - tagW);
          const tx = Math.max(pad.l + 4, Math.min(W - pad.r - tagW, rawX + (s.labelDx || 0)));
          const ty = Math.max(pad.t + 2, Math.min(H - pad.b - 24, ly + (s.labelDy || -28)));
          return `<g class="zg-series ${s.primary ? 'is-zg' : 'is-ref'}" data-si="${si}">
            <polyline points="${pts}" fill="none" class="zg-line-path${s.dashed ? ' is-dashed' : ''}"/>
            ${s.points.map((pt, pi) => `<circle cx="${sx(pt.x).toFixed(1)}" cy="${sy(pt.y).toFixed(1)}" r="${s.primary ? 3.5 : 3}" class="zg-pt-dot zg-hit" data-si="${si}" data-pi="${pi}" tabindex="0"/>`).join('')}
            <rect x="${tx.toFixed(1)}" y="${ty.toFixed(1)}" width="${tagW}" height="22" class="zg-tag-bg"/>
            <text x="${(tx + tagW / 2).toFixed(1)}" y="${(ty + 15).toFixed(1)}" text-anchor="middle" class="zg-tag-txt">${esc(s.label)}</text>
          </g>`;
        }).join('');
      } else {
        // Pareto scatter chart (Cognition Images 3–4 / Artificial Analysis)
        const pts = (m.points || []).map((pt, i) => {
          const isZg = pt.tier === 'zg1' || pt.tier === 'zg2';
          const vKey = (isZg || pt.vendor === 'none') ? '' : vKeyOf(pt.vendor || pt.fullLabel || pt.label);
          return { ...pt, _i: i, cx: sx(pt.x), cy: sy(pt.y), vKey, hasBadge: isZg || Boolean(vKey) };
        });
        // Optional subtle shaded direction hint (top-left = better)
        const trajSvg = (m.trajectories || []).map((tr) => {
          const d = tr.ids.map((id) => pts.find((p) => p.id === id)).filter(Boolean);
          if (d.length < 2) return '';
          return `<polyline points="${d.map((p) => `${p.cx.toFixed(1)},${p.cy.toFixed(1)}`).join(' ')}" fill="none" class="zg-traj${tr.primary ? ' is-zg' : ''}"/>`;
        }).join('');

        // Subtle dashed Pareto frontier envelope (non-dominated top-left, or top-right when higherXBetter)
        let frontierSvg = '';
        if (curView.showFrontier && pts.length >= 3) {
          const sorted = [...pts].sort(curView.higherXBetter
            ? (a, b) => b.x - a.x || b.y - a.y
            : (a, b) => a.x - b.x || b.y - a.y);
          const env = [];
          let bestY = -Infinity;
          for (const p of sorted) {
            if (p.y > bestY) { env.push(p); bestY = p.y; }
          }
          if (env.length >= 2) {
            frontierSvg = `<polyline points="${env.map((p) => `${p.cx.toFixed(1)},${p.cy.toFixed(1)}`).join(' ')}" fill="none" class="zg-frontier-line"/>`;
          }
        }

        // Direct label placement with gentle greedy vertical collision avoidance
        const placed = [];
        boxes = pts.map((p) => {
          const lbl = p.label;
          const bw = Math.round(lbl.length * 5.8 + 16);
          const bh = 21;
          const off = (isLog ? p.logOff : p.linOff) || p.off || null;
          const gap = p.hasBadge ? 17 : 11;
          let bx = off ? p.cx + off[0] : (p.cx + gap + bw > W - pad.r ? p.cx - gap - bw : p.cx + gap);
          let by = off ? p.cy + off[1] : p.cy - bh / 2;
          bx = Math.max(pad.l + 2, Math.min(W - pad.r - bw - 2, bx));
          by = Math.max(pad.t + 2, Math.min(H - pad.b - bh - 2, by));
          if (!off) {
            for (let tries = 0; tries < 8; tries++) {
              const hit = placed.find((q) => !(bx + bw + 4 < q.bx || bx > q.bx + q.bw + 4 || by + bh + 3 < q.by || by > q.by + q.bh + 3));
              if (!hit) break;
              by = (tries % 2 === 0 ? hit.by - bh - 4 : hit.by + hit.bh + 4);
              by = Math.max(pad.t + 2, Math.min(H - pad.b - bh - 2, by));
            }
          }
          const b = { bx, by, bw, bh };
          placed.push(b);
          return b;
        });

        // Sort so primary (ZeroGrep) renders last (on top)
        const order = [...pts].sort((a, b) => (a.tier === 'zg1' ? 2 : a.tier === 'zg2' ? 1 : 0) - (b.tier === 'zg1' ? 2 : b.tier === 'zg2' ? 1 : 0));
        const nodesSvg = order.map((p) => {
          const b = boxes[p._i];
          const cls = p.tier === 'zg1' ? 'is-zg1' : p.tier === 'zg2' ? 'is-zg2' : 'is-ref';
          const zgPath = 'M10 0 20 5.86V18.14L10 24 0 18.14V5.86ZM10 4.7 5.99 12 10 19.3 14.01 12Z';
          let shape = '';
          if (p.tier === 'zg1') {
            shape = `<circle cx="${p.cx.toFixed(1)}" cy="${p.cy.toFixed(1)}" r="15" class="zg-node-halo"/>`
              + `<g transform="translate(${(p.cx - 8.2).toFixed(1)},${(p.cy - 9.8).toFixed(1)}) scale(0.82)"><path fill-rule="evenodd" d="${zgPath}" class="zg-node-zgmark"/></g>`
              + `<circle cx="${p.cx.toFixed(1)}" cy="${p.cy.toFixed(1)}" r="14" fill="transparent"/>`;
          } else if (p.tier === 'zg2') {
            shape = `<g transform="translate(${(p.cx - 7.0).toFixed(1)},${(p.cy - 8.4).toFixed(1)}) scale(0.70)"><path fill-rule="evenodd" d="${zgPath}" class="zg-node-zgmark"/></g>`
              + `<circle cx="${p.cx.toFixed(1)}" cy="${p.cy.toFixed(1)}" r="13" fill="transparent"/>`;
          } else if (p.vKey && window.__zgVendors?.innerMarkup) {
            const rule = /^(openai|deepseek|gemini|kimi|minimax|mistral|qwen|zhipu)$/.test(p.vKey) ? ' fill-rule="evenodd"' : '';
            const inner = window.__zgVendors.innerMarkup(p.vKey, { onDark: false });
            shape = `<g transform="translate(${(p.cx - 8.5).toFixed(1)},${(p.cy - 8.5).toFixed(1)}) scale(0.708)" class="zg-node-vglyph"${rule}>${inner}</g>`
              + `<circle cx="${p.cx.toFixed(1)}" cy="${p.cy.toFixed(1)}" r="13" fill="transparent"/>`;
          } else {
            shape = `<circle cx="${p.cx.toFixed(1)}" cy="${p.cy.toFixed(1)}" r="4.2" class="zg-node-mark"/>`;
          }
          const nearX = Math.max(b.bx, Math.min(p.cx, b.bx + b.bw));
          const nearY = Math.max(b.by, Math.min(p.cy, b.by + b.bh));
          const leaderMin = p.hasBadge ? 18 : 14;
          const leader = Math.hypot(nearX - p.cx, nearY - p.cy) > leaderMin
            ? `<line x1="${p.cx.toFixed(1)}" y1="${p.cy.toFixed(1)}" x2="${nearX.toFixed(1)}" y2="${nearY.toFixed(1)}" class="zg-leader"/>`
            : '';
          return `<g class="zg-node ${cls} zg-hit" data-ni="${p._i}" tabindex="0">
            ${leader}
            ${shape}
            <rect x="${b.bx.toFixed(1)}" y="${b.by.toFixed(1)}" width="${b.bw}" height="${b.bh}" class="zg-tag-bg"/>
            <text x="${(b.bx + b.bw / 2).toFixed(1)}" y="${(b.by + 14.5).toFixed(1)}" text-anchor="middle" class="zg-tag-txt">${esc(p.label)}</text>
          </g>`;
        }).join('');

        bodySvg = frontierSvg + trajSvg + '<g class="zg-vs-lines" aria-hidden="true"></g>' + nodesSvg + '<g class="zg-vs-layer" aria-hidden="true"></g>';
      }

      svgWrap.innerHTML = `<svg viewBox="0 0 ${W} ${H}" class="zg-plot-svg" role="img" aria-label="${esc(`${curView.label}: ${m.label} vs ${curView.xLabel}`)}">${gridY}${gridX}${bodySvg}</svg>`;

      if (showTip && hideTip) {
        if (curView.kind === 'line') {
          svgWrap.querySelectorAll('.zg-hit').forEach((dot) => {
            const s = m.series[Number(dot.dataset.si)];
            const pt = s.points[Number(dot.dataset.pi)];
            const html = `<div class="float-tip-title">${s.primary ? zgDiamond(12, true) : ''}${esc(s.label)} · ${esc(pt.tag || `E${pt.x}`)}</div>`
              + `<dl class="float-tip-grid"><dt>${esc(m.label)}</dt><dd>${esc(m.valFmt ? m.valFmt(pt.y) : pt.y.toFixed(1))}</dd>${(pt.meta || []).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}</dl>`
              + (pt.note ? `<div class="float-tip-note">${esc(pt.note)}</div>` : '');
            dot.addEventListener('pointerenter', () => showTip(dot, html));
            dot.addEventListener('pointerleave', hideTip);
            dot.addEventListener('focus', () => showTip(dot, html));
            dot.addEventListener('blur', hideTip);
          });
        } else {
          const allNodes = svgWrap.querySelectorAll('.zg-node');
          const vsLines = svgWrap.querySelector('.zg-vs-lines');
          const vsLayer = svgWrap.querySelector('.zg-vs-layer');
          const zgAnchors = m.points.map((q, idx) => ({ q, idx })).filter(({ q }) => q.tier === 'zg1' || q.tier === 'zg2')
            .sort((a, b) => (a.q.tier === 'zg1' ? 0 : 1) - (b.q.tier === 'zg1' ? 0 : 1));
          const xWord = /latency|time|sec/i.test(curView.xKind || curView.xShort || curView.xLabel || '') ? 'faster' : 'cheaper';
          const yUnit = (m.yAxisLabel || '').includes('%') ? 'pp' : 'pts';
          const fmtXDiff = (zVal, pVal) => {
            if (curView.higherXBetter) {
              const dx = zVal - pVal;
              if (dx < 0.05) return '';
              const xLbl = curView.xDiffLabel ? ` ${curView.xDiffLabel}` : '';
              return `+${dx.toFixed(1)} pp${xLbl}`;
            }
            if (!(zVal > 0 && pVal > zVal)) return '';
            const r = pVal / zVal;
            if (r >= 10) return `${Math.round(r)}× ${xWord}`;
            if (r >= 1.15) return `${r.toFixed(1).replace(/\.0$/, '')}× ${xWord}`;
            if (r >= 1.05) return `${Math.round((1 - zVal / pVal) * 100)}% ${xWord}`;
            return '';
          };
          const fmtYDiff = (zVal, pVal, hasX) => {
            const dy = zVal - pVal;
            if (dy < 0.05) return '';
            if (curView.higherXBetter && curView.yDiffLabel) return `+${dy.toFixed(1)} ${yUnit} ${curView.yDiffLabel}`;
            return `+${dy.toFixed(1)} ${yUnit}${hasX ? '' : ' higher'}`;
          };
          const rectOverlaps = (a, b, gap = 3) => !(a.x + a.w + gap < b.bx || a.x > b.bx + b.bw + gap || a.y + a.h + gap < b.by || a.y > b.by + b.bh + gap);
          const renderVsOnZg = (pIdx) => {
            if (!vsLayer) return new Set();
            const p = m.points[pIdx];
            const px = sx(p.x);
            const py = sy(p.y);
            const pb = boxes[pIdx];
            const entries = [];
            const primary = zgAnchors[0];
            if (primary) {
              const xp = fmtXDiff(primary.q.x, p.x);
              const yp = fmtYDiff(primary.q.y, p.y, Boolean(xp));
              const parts = [xp, yp].filter(Boolean);
              if (parts.length) entries.push({ idx: primary.idx, q: primary.q, text: parts.join(' · ') });
            }
            for (const alt of zgAnchors.slice(1)) {
              const xp = fmtXDiff(alt.q.x, p.x);
              const yp = fmtYDiff(alt.q.y, p.y, Boolean(xp));
              if (xp && yp) {
                entries.push({ idx: alt.idx, q: alt.q, text: `${xp} · ${yp}` });
              }
            }
            const keep = new Set();
            const placedVs = [];
            const lineParts = [];
            const badgeParts = [];
            for (const e of entries) {
              keep.add(e.idx);
              const zx = sx(e.q.x);
              const zy = sy(e.q.y);
              const zb = boxes[e.idx];
              const vw = Math.round(e.text.length * 6.05 + 14);
              const vh = 19;
              let vx = Math.max(pad.l + 2, Math.min(W - pad.r - vw - 2, zb.bx));
              let vy = zb.by + zb.bh + 4;
              const candBelow = { x: vx, y: vy, w: vw, h: vh };
              const nearRivalBelow = pb.by > zb.by
                && (pb.by - (vy + vh)) < 56
                && Math.abs((pb.bx + pb.bw / 2) - (vx + vw / 2)) < 200;
              const hitsBelow = vy + vh > H - pad.b - 2
                || nearRivalBelow
                || rectOverlaps(candBelow, pb)
                || placedVs.some((u) => !(vx + vw + 3 < u.x || vx > u.x + u.w + 3 || vy + vh + 3 < u.y || vy > u.y + u.h + 3));
              if (hitsBelow) {
                vy = Math.max(pad.t + 2, zb.by - vh - 4);
              }
              placedVs.push({ x: vx, y: vy, w: vw, h: vh });
              lineParts.push(`<line x1="${zx.toFixed(1)}" y1="${zy.toFixed(1)}" x2="${px.toFixed(1)}" y2="${py.toFixed(1)}" class="zg-vs-line"/>`);
              badgeParts.push(`<g class="zg-vs-badge${e.q.tier === 'zg2' ? ' is-alt' : ''}"><rect x="${vx.toFixed(1)}" y="${vy.toFixed(1)}" width="${vw}" height="${vh}"/><text x="${(vx + vw / 2).toFixed(1)}" y="${(vy + 13).toFixed(1)}" text-anchor="middle">${esc(e.text)}</text></g>`);
            }
            if (vsLines) vsLines.innerHTML = lineParts.join('');
            vsLayer.innerHTML = badgeParts.join('');
            return keep;
          };
          allNodes.forEach((g) => {
            const ni = Number(g.dataset.ni);
            const p = m.points[ni];
            const isZg = p.tier === 'zg1' || p.tier === 'zg2';
            const icon = isZg ? zgDiamond(12, true) : (p.vendor === 'none' ? '' : vMark(p.vendor || p.label, 13, 'vendor-mark'));
            const html = `<div class="float-tip-title">${icon}${esc(p.fullLabel || p.label)}</div>`
              + `<dl class="float-tip-grid"><dt>${esc(m.label)}</dt><dd>${esc(m.valFmt ? m.valFmt(p.y) : p.y.toFixed(1))}</dd><dt>${esc(curView.xShort || 'Cost')}</dt><dd>${esc(curView.xValFmt ? curView.xValFmt(p.x) : p.x)}</dd>${(p.meta || []).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}</dl>`
              + (p.note ? `<div class="float-tip-note">${esc(p.note)}</div>` : '');
            const enter = () => {
              const keep = isZg ? new Set() : renderVsOnZg(ni);
              if (isZg) {
                if (vsLines) vsLines.innerHTML = '';
                if (vsLayer) vsLayer.innerHTML = '';
              }
              allNodes.forEach((n) => {
                const nIdx = Number(n.dataset.ni);
                n.dataset.dim = (n === g || keep.has(nIdx)) ? '0' : '1';
              });
              showTip(g, html);
            };
            const leave = () => {
              allNodes.forEach((n) => { delete n.dataset.dim; });
              if (vsLines) vsLines.innerHTML = '';
              if (vsLayer) vsLayer.innerHTML = '';
              hideTip();
            };
            g.addEventListener('pointerenter', enter);
            g.addEventListener('pointerleave', leave);
            g.addEventListener('focus', enter);
            g.addEventListener('blur', leave);
          });
        }
      }
    }

    if (selView) {
      selView.value = curView.id;
      selView.addEventListener('change', () => {
        curView = views.find((v) => v.id === selView.value) || views[0];
        curMetric = curView.metrics[0];
        curScale = curView.defaultScale || 'log';
        if (selViewWrap) selViewWrap.dataset.benchTip = curView.label;
        if (hideTip) hideTip();
        rebuildMetricSelect();
        rebuildScale();
        render();
      });
    }
    rebuildMetricSelect();
    rebuildScale();
    render();
  }

  /* -------------------------------------------------------------------------
   * 3. Matrix: Transposed model-column table (Cognition Image 1)
   * ---------------------------------------------------------------------- */
  function matrix(el, { columns, rows, highlightCol = 0, labelWidth = 26, label = 'Benchmark comparison matrix' }) {
    if (!el || !columns?.length || !rows?.length) return;
    const colW = ((100 - labelWidth) / columns.length).toFixed(4);
    const icons = columns.map((c) => {
      if (c.isZg) return zgDiamond(14, true);
      const k = vKeyOf(c.vendor || c.label);
      return k ? vMark(k, k === 'hku' ? 20 : (k === 'openhands' ? 15 : 14), 'zg-mx-icon') : '';
    });
    const allHaveIcons = icons.every(Boolean);
    el.innerHTML = `<p class="table-scroll-hint" aria-hidden="true">Scroll table horizontally →</p>
      <div class="table-scroll" role="region" aria-label="${esc(label)}" tabindex="0">
        <table class="zg-matrix${allHaveIcons ? '' : ' is-mixed-icons'}">
          <colgroup>
            <col style="width:${labelWidth}%" />
            ${columns.map(() => `<col style="width:${colW}%" />`).join('')}
          </colgroup>
          <thead>
            <tr>
              <th scope="col" class="zg-mx-corner"></th>
              ${columns.map((c, ci) => {
                const hi = ci === highlightCol;
                const icon = icons[ci];
                const showSlot = allHaveIcons || Boolean(icon);
                return `<th scope="col" class="zg-mx-colhead${hi ? ' is-hi' : ''}">
                  <span class="zg-mx-stack">${showSlot ? `<span class="zg-mx-icwrap" aria-hidden="true">${icon || ''}</span>` : ''}<span class="zg-mx-cname">${esc(c.label)}</span></span>
                </th>`;
              }).join('')}
            </tr>
          </thead>
          <tbody>
            ${rows.map((r, ri) => {
              const last = ri === rows.length - 1;
              const hasBest = r.bestCol !== undefined && r.bestCol !== null;
              return `<tr>
                <th scope="row" class="zg-mx-rowhead"><span class="zg-mx-rname" data-bench-tip="${esc(r.label)}">${esc(r.label)}</span>${r.sub ? `<span class="zg-mx-sub">${esc(r.sub)}</span>` : ''}</th>
                ${r.values.map((val, ci) => {
                  const hi = ci === highlightCol;
                  const isRowBest = hasBest && ci === r.bestCol;
                  const notBestZg = hi && hasBest && !isRowBest;
                  const empty = val === null || val === undefined || val === '—';
                  const cls = [
                    'zg-mx-cell',
                    hi ? 'is-hi' : '',
                    isRowBest && !hi ? 'is-row-best' : '',
                    notBestZg ? 'is-not-best' : '',
                    last ? 'is-last' : '',
                    empty ? 'is-empty' : '',
                  ].filter(Boolean).join(' ');
                  return `<td class="${cls}">${empty ? '—' : esc(val)}</td>`;
                }).join('')}
              </tr>`;
            }).join('')}
          </tbody>
        </table>
      </div>`;
  }

  /* -------------------------------------------------------------------------
   * 4. Transcript Race: Side-by-side live white sheets (Cognition Image 5)
   * ---------------------------------------------------------------------- */
  function transcriptRace(el, { tasks, traces }) {
    if (!el || !tasks?.length) return;
    let curTask = tasks[0];
    let playing = false;
    let progress = isReduced() ? 1 : 0;
    let raf = 0;
    let lastTs = 0;
    const DURATION = 6.8;

    el.innerHTML = `<div class="zg-race">
      <div class="zg-race-bar">
        <div class="zg-race-tabs" role="tablist" aria-label="FastAPI task">
          ${tasks.map((t, i) => `<button type="button" class="zg-race-tab" role="tab" data-ti="${i}" aria-selected="${i === 0}">${esc(t.chip)}</button>`).join('')}
        </div>
        <button type="button" class="btn-outline zg-race-play">Play</button>
      </div>
      <div class="zg-race-grid">
        <div class="zg-sheet is-zg">
          <div class="zg-sheet-head">
            <span class="zg-sheet-title is-zg">${zgDiamond(13, true)}With ZeroGrep</span>
            <span class="zg-sheet-rate" id="zr-rc"></span>
          </div>
          <div class="zg-sheet-body" id="zr-bc"></div>
          <div class="zg-sheet-fade" aria-hidden="true"></div>
          <div class="zg-sheet-foot">
            <span class="zg-sheet-st" id="zr-sc"></span>
            <span class="zg-sheet-tm is-zg" id="zr-tc"></span>
          </div>
        </div>
        <div class="zg-sheet">
          <div class="zg-sheet-head">
            <span class="zg-sheet-title">Standard tools</span>
            <span class="zg-sheet-rate" id="zr-ra"></span>
          </div>
          <div class="zg-sheet-body" id="zr-ba"></div>
          <div class="zg-sheet-fade" aria-hidden="true"></div>
          <div class="zg-sheet-foot">
            <span class="zg-sheet-st" id="zr-sa"></span>
            <span class="zg-sheet-tm" id="zr-ta"></span>
          </div>
        </div>
      </div>
      <div class="zg-race-meta" id="zr-meta"></div>
    </div>`;

    const playBtn = el.querySelector('.zg-race-play');
    const tabs = el.querySelectorAll('.zg-race-tab');
    const bc = el.querySelector('#zr-bc');
    const ba = el.querySelector('#zr-ba');
    const rc = el.querySelector('#zr-rc');
    const ra = el.querySelector('#zr-ra');
    const sc = el.querySelector('#zr-sc');
    const sa = el.querySelector('#zr-sa');
    const tc = el.querySelector('#zr-tc');
    const ta = el.querySelector('#zr-ta');
    const metaEl = el.querySelector('#zr-meta');

    const isRead = (ev) => ev.tool === 'read_file' || ev.tool === 'rg' || ev.tool === 'find_files' || ev.tool === 'glob';

    function fmtEv(ev, isActive) {
      const cmd = String(ev.call || ev.tool || '').replace(/\s+/g, ' ');
      const short = cmd.length > 68 ? cmd.slice(0, 65) + '…' : cmd;
      const isEdit = ev.cat === 'EXECUTION';
      const isBrief = ev.tool && ev.tool.startsWith('zerogrep_');
      const cur = isActive ? '<span class="zg-cursor" aria-hidden="true"></span>' : '';
      return `<div class="zg-ev${isBrief ? ' is-brief' : ''}${isEdit ? ' is-edit' : ''}"><span class="zg-ev-t">${String(ev.turn).padStart(2, '0')}</span><span class="zg-ev-c">${esc(short)}${ev.cache >= 99 ? ' <span class="zg-ev-note">cached</span>' : ''}${cur}</span></div>`;
    }

    function draw() {
      const tC = traces[`${curTask.id}__C`];
      const tA = traces[`${curTask.id}__A`];
      const maxTurns = Math.max(tC?.maxTurn || 14, tA?.maxTurn || 30);
      const curTurn = Math.max(1, Math.min(maxTurns, progress * maxTurns));

      const evsC = (tC?.events || []).filter((e) => e.turn <= curTurn);
      const evsA = (tA?.events || []).filter((e) => e.turn <= curTurn);
      const doneC = curTurn >= (tC?.maxTurn || 14);
      const doneA = curTurn >= (tA?.maxTurn || 30);

      const shownC = evsC.slice(-9);
      const shownA = evsA.slice(-9);

      bc.innerHTML = shownC.map((e, i) => fmtEv(e, !doneC && i === shownC.length - 1)).join('')
        + (doneC ? `<div class="zg-ev-done">Done in ${curTask.cTurns} turns. Waiting on standard tools…</div>` : '');
      ba.innerHTML = shownA.map((e, i) => fmtEv(e, !doneA && i === shownA.length - 1)).join('');

      const readsC = doneC ? curTask.cReads : evsC.filter(isRead).length;
      const readsA = doneA ? curTask.aReads : evsA.filter(isRead).length;
      rc.textContent = `${readsC} reads`;
      ra.textContent = `${readsA} reads`;

      tc.textContent = `${Math.min(curTask.cTurns, Math.ceil(curTurn))} / ${curTask.cTurns} turns`;
      ta.textContent = `${Math.min(curTask.aTurns, Math.ceil(curTurn))} / ${curTask.aTurns} turns`;

      sc.innerHTML = doneC ? `<span class="${curTask.cPass ? 'is-pass' : 'is-fail'}">${curTask.cPass ? 'Passed' : 'Failed'} · ${esc(curTask.cSummary)}</span>` : 'Running…';
      sa.innerHTML = doneA ? `<span class="${curTask.aPass ? 'is-pass' : 'is-fail'}">${curTask.aPass ? 'Passed' : 'Failed'} · ${esc(curTask.aSummary)}</span>` : 'Running…';
      metaEl.textContent = `${curTask.pr}: ${curTask.title}`;
      playBtn.textContent = playing ? 'Pause' : (progress >= 1 ? 'Replay' : 'Play');
    }

    function tick(ts) {
      raf = 0;
      if (!playing) return;
      const dt = Math.min(0.1, lastTs ? (ts - lastTs) / 1000 : 0.016);
      lastTs = ts;
      progress = Math.min(1, progress + dt / DURATION);
      draw();
      if (progress < 1) {
        raf = requestAnimationFrame(tick);
      } else {
        playing = false;
        playBtn.textContent = 'Replay';
      }
    }

    function start(reset) {
      if (reset) progress = 0;
      if (isReduced()) { progress = 1; draw(); return; }
      playing = true;
      lastTs = 0;
      if (!raf) raf = requestAnimationFrame(tick);
      draw();
    }
    function stop() {
      playing = false;
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      draw();
    }

    playBtn.addEventListener('click', () => {
      if (playing) stop();
      else start(progress >= 1);
    });
    tabs.forEach((btn) => {
      btn.addEventListener('click', () => {
        curTask = tasks[Number(btn.dataset.ti)];
        tabs.forEach((b) => b.setAttribute('aria-selected', b === btn ? 'true' : 'false'));
        progress = isReduced() ? 1 : 0;
        start(true);
      });
    });

    draw();
    if (!isReduced() && 'IntersectionObserver' in window) {
      let autoRan = false;
      const io = new IntersectionObserver((entries) => {
        if (entries.some((e) => e.isIntersecting) && !autoRan) {
          autoRan = true;
          start(true);
          io.disconnect();
        }
      }, { threshold: 0.25 });
      io.observe(el);
    }
  }

  global.ZGCharts = { triptych, plot, matrix, transcriptRace, zgDiamond };
})(window);
