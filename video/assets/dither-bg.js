/*
 * ZeroGrep — Unified 4x4 Bayer Glyph-Dither Engine (Warm Archival Paper)
 * Exact visual parity with redesign/field.js:
 *   5-level glyph ramp: 1u dot · crisp dot · crosshair + · hollow square · filled square
 *   5-stop cerulean duotone on #f7f6f4 warm archival paper (zero dark slabs).
 *   Deterministic, zero internal rAF (scrubbed via GSAP `t`).
 */
(function (global) {
  'use strict';

  const BAYER = new Float32Array([
     0,  8,  2, 10,
    12,  4, 14,  6,
     3, 11,  1,  9,
    15,  7, 13,  5,
  ].map((v) => (v / 16 - 0.5) * 0.88 - 0.34));

  // Calibrated to redesign/field.js TONES — delicate cerulean on #f7f6f4 paper
  const TONES = [
    'rgba(168, 206, 248, 0.34)',
    'rgba(128, 184, 246, 0.46)',
    'rgba(86, 158, 240, 0.56)',
    'rgba(44, 132, 228, 0.64)',
    'rgba(19, 115, 216, 0.72)',
  ];

  const LEVELS = TONES.length;
  const cache = new WeakMap();

  function getBuf(canvas, cell) {
    let b = cache.get(canvas);
    const w = canvas.width || 1920;
    const h = canvas.height || 1080;
    const cols = Math.ceil(w / cell);
    const rows = Math.ceil(h / cell);
    if (!b || b.w !== w || b.h !== h || b.cell !== cell) {
      const n = cols * rows;
      b = {
        w, h, cell, cols, rows,
        ctx: canvas.getContext('2d', { alpha: true }),
        buckets: Array.from({ length: LEVELS }, () => new Int16Array(n * 2)),
        counts: new Int32Array(LEVELS),
      };
      cache.set(canvas, b);
    }
    return b;
  }

  function drawReticle(ctx, cx, cy, rw, rh, tag) {
    const x0 = Math.round(cx - rw / 2) + 0.5;
    const y0 = Math.round(cy - rh / 2) + 0.5;
    const x1 = Math.round(cx + rw / 2) - 0.5;
    const y1 = Math.round(cy + rh / 2) - 0.5;
    const k = Math.max(8, Math.round(rw * 0.12));
    ctx.strokeStyle = 'rgba(19, 115, 216, 0.24)';
    ctx.lineWidth = 1.25;
    ctx.beginPath();
    ctx.moveTo(x0, y0 + k); ctx.lineTo(x0, y0); ctx.lineTo(x0 + k, y0);
    ctx.moveTo(x1 - k, y0); ctx.lineTo(x1, y0); ctx.lineTo(x1, y0 + k);
    ctx.moveTo(x0, y1 - k); ctx.lineTo(x0, y1); ctx.lineTo(x0 + k, y1);
    ctx.moveTo(x1 - k, y1); ctx.lineTo(x1, y1); ctx.lineTo(x1, y1 - k);
    ctx.stroke();
    if (tag) {
      ctx.fillStyle = 'rgba(13, 91, 178, 0.44)';
      ctx.font = '500 16px "Geist Mono", ui-monospace, monospace';
      ctx.fillText(tag, x0 + 2, y0 - 7);
    }
  }

  function draw(canvas, t, mode, _unusedDark, cell) {
    if (!canvas) return;
    const cSz = cell || 12;
    const b = getBuf(canvas, cSz);
    const { ctx, w, h, cols, rows, buckets, counts } = b;
    ctx.clearRect(0, 0, w, h);
    counts.fill(0);

    const tiers = [0.20, 0.36, 0.62, 0.70, 0.86, 1.0];
    const scanU = (t * 0.12) % 1;
    const pulseV = (t * 0.18) % 1;

    // Optional soft luminous ice-blue wash under hero telemetry slabs (matches redesign/field.js)
    if (mode === 'hero-field') {
      const breath = 0.78 + 0.22 * Math.sin(t * 0.55);
      ctx.fillStyle = `rgba(186, 220, 252, ${(0.09 * breath).toFixed(3)})`;
      ctx.fillRect(w * 0.70, h * 0.08, w * 0.225, h * 0.54);
      ctx.strokeStyle = `rgba(19, 115, 216, ${(0.08 * breath).toFixed(3)})`;
      ctx.lineWidth = 1;
      ctx.strokeRect(Math.round(w * 0.70) + 0.5, Math.round(h * 0.08) + 0.5, Math.round(w * 0.225), Math.round(h * 0.54));

      ctx.fillStyle = `rgba(186, 220, 252, ${(0.11 * breath).toFixed(3)})`;
      ctx.fillRect(w * 0.935, h * 0.12, w * 0.042, h * 0.56);
    }

    for (let r = 0; r < rows; r++) {
      const ny = (r + 0.5) / rows;
      const by = (r & 3) << 2;
      const dy = r * cSz;
      for (let c = 0; c < cols; c++) {
        const nx = (c + 0.5) / cols;
        let v = 0;

        if (mode === 'opening-field') {
          // Serene archival top-right + flank telemetry wash; bottom stays pure paper
          const topF = Math.max(0, 1 - ny * 1.18);
          const flank = Math.max(0, (nx - 0.52) / 0.48);
          const wave = 0.5 + 0.5 * Math.sin(nx * 6.8 + t * 0.45) * Math.cos(ny * 4.6 - t * 0.32);
          v = (0.05 + 0.26 * flank + 0.08 * wave) * topF;
          // Faint right-margin delta strip (mirroring website hero)
          if (nx > 0.92 && nx < 0.975 && ny > 0.10 && ny < 0.70) {
            const dp = ((ny - 0.10) / 0.60) - pulseV;
            const p = Math.abs(dp) < 0.24 ? (1 - Math.abs(dp) / 0.24) * 0.52 : 0;
            v = Math.max(v, 0.20 + p);
          }
          // Left top whisper
          if (nx < 0.16 && ny < 0.45) {
            v = Math.max(v, (1 - nx / 0.16) * (1 - ny / 0.45) * 0.26);
          }
          // Protect duel band + headline + open bottom
          const clear = Math.max(0, 1 - Math.pow((nx - 0.48) / 0.44, 2)) * Math.max(0, 1 - Math.pow((ny - 0.46) / 0.34, 2));
          v *= (1 - 0.90 * clear);
          if (ny > 0.78) v *= Math.max(0, 1 - (ny - 0.78) / 0.16);
        } else if (mode === 'grep-probes') {
          // Sparse scattered probe pings on right side of warm paper (quiet keyhole metaphor)
          const hsh = ((c * 73 + r * 41 + ((t * 5) | 0) * 19) ^ (r * 17)) & 63;
          const rightArea = Math.max(0, (nx - 0.48) / 0.52);
          v = (hsh < 4 ? 0.28 : (hsh < 8 ? 0.12 : 0)) * (0.25 + 0.75 * rightArea);
          const px = 0.74 + 0.12 * Math.sin(t * 2.4);
          const py = 0.44 + 0.16 * Math.cos(t * 2.9);
          const dx = (nx - px) * 1.77;
          const dy2 = ny - py;
          const d2 = dx * dx + dy2 * dy2;
          if (d2 < 0.045) v += (1 - d2 / 0.045) * 0.52;
          const topF = Math.max(0, 1 - ny * 2.8);
          v = Math.max(v, topF * 0.10);
          const clear = Math.max(0, 1 - Math.pow((nx - 0.36) / 0.32, 2)) * Math.max(0, 1 - Math.pow((ny - 0.50) / 0.34, 2));
          v *= (1 - 0.92 * clear);
        } else if (mode === 'hero-field') {
          // Matches redesign/index.html signature top-right + telemetry bars + delta strip
          const tf = Math.max(0, 1 - ny * 1.08);
          const flank = Math.min(1, Math.abs(nx - 0.46) * 1.85);
          const wave = 0.5 + 0.5 * Math.sin(nx * 7.0 + t * 0.48) * Math.cos(ny * 4.6 - t * 0.34);
          v = (0.06 + 0.28 * flank + 0.09 * wave) * tf;
          if (nx > 0.705 && nx < 0.92 && ny > 0.09 && ny < 0.61) {
            const u = (nx - 0.705) / 0.215;
            const wv = (ny - 0.09) / 0.52;
            const bi = Math.min(7, (u * 8) | 0);
            const bh = 0.28 + 0.58 * (0.5 + 0.5 * Math.sin(bi * 1.4 + t * 0.75));
            if (1 - wv < bh && ((u * 8 - bi) > 0.24 && (u * 8 - bi) < 0.76)) {
              v = Math.max(v, 0.70 * (1 - wv * 0.22));
            }
          }
          if (nx > 0.938 && nx < 0.974 && ny > 0.12 && ny < 0.68) {
            const dp = ((ny - 0.12) / 0.56) - pulseV;
            const p = Math.abs(dp) < 0.24 ? (1 - Math.abs(dp) / 0.24) * 0.64 : 0;
            v = Math.max(v, 0.22 + p);
          }
          const clear = Math.max(0, 1 - Math.pow((nx - 0.38) / 0.34, 2)) * Math.max(0, 1 - Math.pow((ny - 0.50) / 0.36, 2));
          v *= (1 - 0.90 * clear);
        } else if (mode === 'memory-horizon') {
          const topF = Math.max(0, 1 - ny * 3.0);
          let ti = 0;
          while (ti < 5 && nx > tiers[ti]) ti++;
          const sd = nx - scanU * 0.86;
          const scan = Math.abs(sd) < 0.045 ? (1 - Math.abs(sd) / 0.045) * 0.30 : 0;
          const base = ti < 5 ? (0.40 - ti * 0.05) : 0.54;
          v = topF * (base + scan);
          const botF = Math.max(0, (ny - 0.86) * 5.0);
          v = Math.max(v, botF * 0.24);
        } else if (mode === 'sweep-grid') {
          const sx = (t * 0.10 + 0.22) % 1;
          const topF = Math.max(0, 1 - ny * 2.5);
          const rightF = Math.max(0, (nx - 0.72) / 0.28);
          const beam = Math.abs(nx - sx) < 0.022 ? (1 - Math.abs(nx - sx) / 0.022) * 0.26 : 0;
          const grid = (c % 2 === 0 && r % 2 === 0) ? 0.22 : 0.07;
          v = (topF * 0.42 + rightF * 0.44) * (grid + 0.32) + beam * (0.35 + 0.65 * rightF);
          const clear = Math.max(0, 1 - Math.pow((nx - 0.48) / 0.42, 2)) * Math.max(0, 1 - Math.pow((ny - 0.54) / 0.34, 2));
          v *= (1 - 0.90 * clear);
        } else if (mode === 'cost-columns') {
          // Quiet archival vertical bar wash flanking top-right & bottom edges on warm paper
          const topF = Math.max(0, 1 - ny * 2.8);
          const rightF = Math.max(0, (nx - 0.76) / 0.24);
          const leftF = Math.max(0, (0.12 - nx) / 0.12);
          const bi = (nx * 28) | 0;
          const bu = nx * 28 - bi;
          const colH = 0.22 + 0.48 * (0.5 + 0.5 * Math.sin(bi * 0.95 + t * 0.5));
          const isBar = bu > 0.24 && bu < 0.76 && ny < colH;
          v = (isBar ? 0.28 : 0.06) * topF + (rightF * 0.32 + leftF * 0.18) * (0.5 + 0.5 * Math.sin(ny * 7 - t * 0.4));
          const clear = Math.max(0, 1 - Math.pow((nx - 0.49) / 0.43, 2)) * Math.max(0, 1 - Math.pow((ny - 0.52) / 0.36, 2));
          v *= (1 - 0.92 * clear);
        } else if (mode === 'matrix-field') {
          const flank = Math.max(0, Math.abs(nx - 0.5) * 2 - 0.68) / 0.32;
          const topB = Math.max(0, 1 - ny * 3.6);
          const botB = Math.max(0, (ny - 0.86) * 5.0);
          const wave = 0.5 + 0.5 * Math.sin(nx * 9.5 - t * 0.55) * Math.sin(ny * 7.5 + t * 0.42);
          v = Math.max(flank * 0.44, topB * 0.36, botB * 0.28) * (0.55 + 0.45 * wave);
        } else {
          // outro-horizon: serene top-right + bottom-left framing horizon
          const tr = Math.max(0, 1 - Math.hypot((nx - 0.96) * 1.15, ny * 1.05) * 1.48);
          const bl = Math.max(0, 1 - Math.hypot(nx * 1.15, (ny - 0.98) * 1.05) * 1.48);
          const bot = Math.pow(Math.max(0, (ny - 0.68) / 0.32), 1.6) * 0.48;
          const wave = 0.5 + 0.5 * Math.sin(nx * 6.2 + t * 0.45) * Math.cos(ny * 4.5 - t * 0.35);
          v = Math.max(tr * 0.82, bl * 0.68, bot) * (0.72 + 0.28 * wave);
          const clear = Math.max(0, 1 - Math.pow((nx - 0.5) / 0.38, 2)) * Math.max(0, 1 - Math.pow((ny - 0.48) / 0.34, 2));
          v *= (1 - 0.94 * clear);
        }

        if (v < 0.055) continue;
        if (v > 1) v = 1;
        let lv = (v * LEVELS + BAYER[by + (c & 3)]) | 0;
        if (lv < 0) continue;
        if (lv >= LEVELS) lv = LEVELS - 1;
        const pos = counts[lv] * 2;
        buckets[lv][pos] = c * cSz;
        buckets[lv][pos + 1] = dy;
        counts[lv]++;
      }
    }

    const half = cSz >> 1;
    const u = Math.max(2, Math.round(cSz * 0.17));
    const s1 = Math.max(3, Math.round(cSz * 0.25));
    const arm = Math.max(2, Math.round(cSz * 0.23));
    const s3 = Math.max(5, Math.round(cSz * 0.50));
    const s4 = Math.max(5, Math.round(cSz * 0.44));

    for (let lv = 0; lv < LEVELS; lv++) {
      const cnt = counts[lv];
      if (!cnt) continue;
      const arr = buckets[lv];
      ctx.fillStyle = TONES[lv];
      ctx.beginPath();
      if (lv === 0) {
        for (let i = 0; i < cnt; i++) ctx.rect(arr[i * 2] + half, arr[i * 2 + 1] + half, u, u);
      } else if (lv === 1) {
        const h1 = s1 >> 1;
        for (let i = 0; i < cnt; i++) ctx.rect(arr[i * 2] + half - h1, arr[i * 2 + 1] + half - h1, s1, s1);
      } else if (lv === 2) {
        const span = arm * 2 + u;
        for (let i = 0; i < cnt; i++) {
          const cx = arr[i * 2] + half;
          const cy = arr[i * 2 + 1] + half;
          ctx.rect(cx - arm, cy, span, u);
          ctx.rect(cx, cy - arm, u, span);
        }
      } else if (lv === 3) {
        const h3 = s3 >> 1;
        for (let i = 0; i < cnt; i++) {
          const x0 = arr[i * 2] + half - h3;
          const y0 = arr[i * 2 + 1] + half - h3;
          ctx.rect(x0, y0, s3, u);
          ctx.rect(x0, y0 + s3 - u, s3, u);
          ctx.rect(x0, y0, u, s3);
          ctx.rect(x0 + s3 - u, y0, u, s3);
        }
      } else {
        const h4 = s4 >> 1;
        for (let i = 0; i < cnt; i++) ctx.rect(arr[i * 2] + half - h4, arr[i * 2 + 1] + half - h4, s4, s4);
      }
      ctx.fill();
    }

    // Whisper-quiet architectural reticles matching redesign/field.js
    if (mode === 'hero-field') {
      drawReticle(ctx, w * (0.81 + 0.012 * Math.sin(t * 0.5)), h * (0.28 + 0.018 * Math.cos(t * 0.4)), 92, 68, 'T2');
      drawReticle(ctx, w * 0.955, h * (0.44 + 0.04 * Math.cos(t * 0.6)), 52, 76, 'ΔN');
    } else if (mode === 'sweep-grid') {
      drawReticle(ctx, w * (0.88 + 0.01 * Math.sin(t * 0.45)), h * (0.21 + 0.015 * Math.cos(t * 0.35)), 96, 62, '≥500K');
    } else if (mode === 'outro-horizon') {
      drawReticle(ctx, w * 0.89, h * 0.20, 88, 62, '2.54M');
    }
  }

  global.__zgDither = { draw };
})(window);
