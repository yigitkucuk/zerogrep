/*
 * ZeroGrep — Generative 4x4 Bayer Glyph-Dither Art Engine (v4 Film)
 * 6 distinct, deterministic, museum-grade light-mode artworks on #f7f6f4 paper:
 *   1. keyhole-flood   — darting grep aperture -> luminous radial cerulean ocean
 *   2. topo-horizon    — concentric topographic contour waves radiating from top-left
 *   3. strata-columns  — sculptural vertical halftone pillars & moire drift
 *   4. diagonal-ribbon — sweeping organic diagonal halftone silk waves
 *   5. shatter-vs-lock — upper naive-repack field shattering into noise vs. lower
 *                        5 frozen cerulean strata staying completely still
 *   6. hex-bloom       — concentric hexagonal interference rings (ZeroGrep mark echo)
 *   +  constellation   — calm stippled codebase field for 25-vs-3 ray comparison
 *
 * Uses ZeroGrep's signature 5-level glyph ramp:
 *   dot · crisp dot · crosshair + · hollow square · filled square
 * Zero internal rAF; scrubbed deterministically via GSAP `t`.
 */
(function (global) {
  'use strict';

  const BAYER = new Float32Array([
     0,  8,  2, 10,
    12,  4, 14,  6,
     3, 11,  1,  9,
    15,  7, 13,  5,
  ].map((v) => v / 16 - 0.5));

  const BLUE = [
    'rgba(168, 206, 248, 0.36)',
    'rgba(119, 177, 241, 0.50)',
    'rgba(60, 142, 230, 0.64)',
    'rgba(19, 115, 216, 0.78)',
    'rgba(13, 91, 178, 0.90)',
  ];

  const SLATE = [
    'rgba(148, 163, 184, 0.22)',
    'rgba(100, 116, 139, 0.34)',
    'rgba(71, 85, 105, 0.46)',
    'rgba(51, 65, 85, 0.58)',
    'rgba(30, 41, 59, 0.70)',
  ];

  const CORAL = [
    'rgba(217, 119, 87, 0.24)',
    'rgba(217, 119, 87, 0.38)',
    'rgba(196, 99, 68, 0.54)',
    'rgba(196, 99, 68, 0.70)',
    'rgba(176, 82, 52, 0.84)',
  ];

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
        // 3 palettes x 5 levels = 15 buckets
        buckets: Array.from({ length: 15 }, () => new Int16Array(n * 2)),
        counts: new Int32Array(15),
      };
      cache.set(canvas, b);
    }
    return b;
  }

  function hash2(x, y, s) {
    let n = Math.imul(x, 374761393) + Math.imul(y, 668265263) + Math.imul(s | 0, 1442695041);
    n = (n ^ (n >>> 13)) >>> 0;
    n = Math.imul(n, 1274126177) >>> 0;
    return ((n ^ (n >>> 16)) >>> 0) / 4294967296;
  }

  function clamp01(v) { return v < 0 ? 0 : v > 1 ? 1 : v; }
  function smooth(a, b, x) { const u = clamp01((x - a) / (b - a)); return u * u * (3 - 2 * u); }

  function push(b, pal, lvl, x, y) {
    if (lvl < 0 || lvl > 4) return;
    const idx = pal * 5 + lvl;
    const k = b.counts[idx];
    const arr = b.buckets[idx];
    arr[k * 2] = x;
    arr[k * 2 + 1] = y;
    b.counts[idx] = k + 1;
  }

  function flush(b) {
    const { ctx, cell, buckets, counts } = b;
    const pals = [BLUE, SLATE, CORAL];
    const half = cell * 0.5;
    const arm = Math.max(2.2, cell * 0.28);
    const sq = Math.max(3.6, cell * 0.44);
    const fsq = Math.max(4.4, cell * 0.54);

    for (let p = 0; p < 3; p++) {
      for (let lvl = 0; lvl < 5; lvl++) {
        const cnt = counts[p * 5 + lvl];
        if (!cnt) continue;
        const arr = buckets[p * 5 + lvl];
        ctx.fillStyle = pals[p][lvl];
        ctx.strokeStyle = pals[p][lvl];

        if (lvl === 0) {
          const d = Math.max(1.5, cell * 0.13);
          const off = half - d * 0.5;
          for (let i = 0; i < cnt; i++) ctx.fillRect(arr[i * 2] + off, arr[i * 2 + 1] + off, d, d);
        } else if (lvl === 1) {
          const d = Math.max(2.4, cell * 0.21);
          const off = half - d * 0.5;
          for (let i = 0; i < cnt; i++) ctx.fillRect(arr[i * 2] + off, arr[i * 2 + 1] + off, d, d);
        } else if (lvl === 2) {
          ctx.lineWidth = 1.35;
          ctx.beginPath();
          for (let i = 0; i < cnt; i++) {
            const cx = arr[i * 2] + half;
            const cy = arr[i * 2 + 1] + half;
            ctx.moveTo(cx - arm, cy); ctx.lineTo(cx + arm, cy);
            ctx.moveTo(cx, cy - arm); ctx.lineTo(cx, cy + arm);
          }
          ctx.stroke();
        } else if (lvl === 3) {
          ctx.lineWidth = 1.25;
          const off = half - sq * 0.5;
          ctx.beginPath();
          for (let i = 0; i < cnt; i++) ctx.rect(arr[i * 2] + off, arr[i * 2 + 1] + off, sq, sq);
          ctx.stroke();
        } else {
          const off = half - fsq * 0.5;
          for (let i = 0; i < cnt; i++) ctx.fillRect(arr[i * 2] + off, arr[i * 2 + 1] + off, fsq, fsq);
        }
      }
    }
  }

  function drawReticle(ctx, cx, cy, rw, rh, alpha, color) {
    if (alpha <= 0.01) return;
    const x0 = Math.round(cx - rw / 2) + 0.5;
    const y0 = Math.round(cy - rh / 2) + 0.5;
    const x1 = Math.round(cx + rw / 2) - 0.5;
    const y1 = Math.round(cy + rh / 2) - 0.5;
    const k = Math.max(10, Math.round(Math.min(rw, rh) * 0.22));
    ctx.strokeStyle = color || `rgba(13, 91, 178, ${alpha.toFixed(3)})`;
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(x0, y0 + k); ctx.lineTo(x0, y0); ctx.lineTo(x0 + k, y0);
    ctx.moveTo(x1 - k, y0); ctx.lineTo(x1, y0); ctx.lineTo(x1, y0 + k);
    ctx.moveTo(x0, y1 - k); ctx.lineTo(x0, y1); ctx.lineTo(x0 + k, y1);
    ctx.moveTo(x1 - k, y1); ctx.lineTo(x1, y1); ctx.lineTo(x1, y1 - k);
    ctx.stroke();
  }

  function draw(canvas, t, mode, opts) {
    if (!canvas) return;
    const o = opts || {};
    const cell = o.cell || 15;
    const b = getBuf(canvas, cell);
    const { ctx, w, h, cols, rows, counts } = b;
    ctx.clearRect(0, 0, w, h);
    counts.fill(0);

    const aspect = w / h;

    if (mode === 'keyhole-flood') {
      // Phase 1 (0..3.4s): darting grep keyhole over faint sleeping slate strata
      // Phase 2 (3.4..9.8s): luminous radial cerulean Bayer ocean floods outward
      const hops = [
        [0.18, 0.26], [0.79, 0.22], [0.27, 0.74], [0.82, 0.70],
        [0.14, 0.56], [0.68, 0.80], [0.34, 0.19], [0.74, 0.34], [0.50, 0.50],
      ];
      const flood = smooth(3.35, 5.15, t);
      const settle = smooth(4.55, 6.20, t);
      const floodR = flood * 1.18;
      const hopF = Math.min(hops.length - 1, Math.floor(t / 0.38));
      const kx = t < 3.4 ? hops[hopF][0] : 0.5;
      const ky = t < 3.4 ? hops[hopF][1] : 0.5;

      for (let r = 0; r < rows; r++) {
        const ny = (r + 0.5) / rows;
        const by = (r & 3) << 2;
        const dy = r * cell;
        for (let c = 0; c < cols; c++) {
          const nx = (c + 0.5) / cols;
          const thr = BAYER[by | (c & 3)];
          // Soft center paper clearing so display type breathes cleanly (widens once settled)
          const cdx = (nx - 0.5) / (0.38 + 0.08 * settle);
          const cdy = (ny - 0.5) / (0.27 + 0.09 * settle);
          const centerClear = 1 - Math.exp(-(cdx * cdx + cdy * cdy) * 1.15);

          const dx = (nx - 0.5) * aspect;
          const dy0 = ny - 0.5;
          const dist = Math.hypot(dx, dy0);

          // Underlying calm horizontal code-strata wave
          const strata = 0.5 + 0.5 * Math.sin(ny * 22 + Math.sin(nx * 5 + t * 0.6) * 1.4);
          const flow = 0.5 + 0.5 * Math.sin(nx * 7.2 - t * 0.9 + Math.cos(ny * 4.8 + t * 0.55) * 1.6);
          const edgeBoost = smooth(0.28, 0.96, dist);

          // Keyhole proximity
          const adx = Math.abs(nx - kx) * aspect;
          const ady = Math.abs(ny - ky);
          const inKey = t < 3.9 && adx < 0.085 && ady < 0.085;

          const waveFront = Math.exp(-Math.pow((dist - floodR) / 0.11, 2)) * (flood > 0.01 && flood < 0.99 ? 1 : 0);
          const flooded = dist < floodR;

          let v = 0;
          let pal = 1; // slate by default
          if (flooded) {
            pal = 0; // cerulean ocean -> settles into a pure, delicate Bayer dither border
            const body = (0.14 + 0.28 * flow + 0.16 * strata + 0.18 * edgeBoost) * (1 - 0.34 * settle);
            v = body * (0.10 + 0.90 * centerClear) + waveFront * 0.55;
          } else {
            v = (0.08 + 0.20 * strata + 0.10 * edgeBoost) * (0.18 + 0.82 * centerClear);
          }
          if (inKey && !flooded) {
            pal = 0;
            v = 0.62 + 0.26 * strata;
          }
          const lvl = Math.floor((v + thr * 0.55 - 0.16) * 6.0);
          const cap = flooded && settle > 0.65 && waveFront < 0.15 ? 3 : 4;
          push(b, pal, Math.min(cap, lvl), c * cell, dy);
        }
      }
      flush(b);

      // Ghost reticles for recent hops + active crisp keyhole reticle
      if (t < 4.2) {
        const fadeOut = 1 - smooth(3.45, 4.15, t);
        for (let i = Math.max(0, hopF - 3); i < hopF; i++) {
          drawReticle(ctx, hops[i][0] * w, hops[i][1] * h, 146, 146, 0.14 * fadeOut * ((i - (hopF - 4)) / 3));
        }
        drawReticle(ctx, kx * w, ky * h, 162, 162, 0.65 * fadeOut);
      }
      return;
    }

    if (mode === 'topo-horizon') {
      // Concentric topographic contour waves radiating from ZeroGrep (left-top)
      const ox = 0.16, oy = 0.48;
      const land = smooth(1.6, 2.6, t);
      for (let r = 0; r < rows; r++) {
        const ny = (r + 0.5) / rows;
        const by = (r & 3) << 2;
        const dy = r * cell;
        for (let c = 0; c < cols; c++) {
          const nx = (c + 0.5) / cols;
          const thr = BAYER[by | (c & 3)];
          const d = Math.hypot((nx - ox) * aspect, ny - oy);
          const ring = 0.5 + 0.5 * Math.sin(d * 26 - t * 1.65);
          const contour = Math.pow(ring, 5);
          const falloff = Math.exp(-d * 1.15);
          const rightMist = smooth(0.68, 1.05, nx) * (0.5 + 0.5 * Math.sin(ny * 10 + t * 0.5)) * 0.22;

          // Clear reading band across center
          const bandClear = 1 - Math.exp(-Math.pow((ny - 0.52) / 0.22, 2)) * 0.52;
          const v = (contour * 0.64 * falloff * (0.45 + 0.55 * land) + 0.16 * falloff * land) * bandClear + rightMist;
          const lvl = Math.floor((v + thr * 0.50 - 0.12) * 6.0);
          push(b, nx > 0.72 && falloff < 0.28 ? 1 : 0, Math.min(4, lvl), c * cell, dy);
        }
      }
      flush(b);
      return;
    }

    if (mode === 'strata-columns') {
      // Sculptural vertical halftone pillars flanking the frame + gentle moire drift
      const split = smooth(4.3, 5.2, t);
      for (let r = 0; r < rows; r++) {
        const ny = (r + 0.5) / rows;
        const by = (r & 3) << 2;
        const dy = r * cell;
        for (let c = 0; c < cols; c++) {
          const nx = (c + 0.5) / cols;
          const thr = BAYER[by | (c & 3)];
          const edgeX = Math.max(smooth(0.24, 0.0, nx), smooth(0.76, 1.0, nx));
          const pillar = 0.5 + 0.5 * Math.sin(nx * 44 + Math.sin(ny * 3 - t * 0.5) * 1.2);
          const rise = smooth(0.95, 0.05, ny + Math.sin(nx * 9 + t * 0.6) * 0.08);
          const horiz = (0.5 + 0.5 * Math.sin(ny * 30 - t * 1.1)) * Math.max(smooth(0.22, 0.0, ny), smooth(0.78, 1.0, ny));
          const v = (1 - split) * (edgeX * (0.40 + 0.56 * pillar * rise)) + split * (horiz * 0.56 + edgeX * 0.28 * pillar);
          const lvl = Math.floor((v + thr * 0.48 - 0.12) * 6.0);
          push(b, 0, Math.min(4, lvl), c * cell, dy);
        }
      }
      flush(b);
      return;
    }

    if (mode === 'diagonal-ribbon') {
      // Sweeping diagonal halftone silk wave gliding from bottom-left to top-right
      for (let r = 0; r < rows; r++) {
        const ny = (r + 0.5) / rows;
        const by = (r & 3) << 2;
        const dy = r * cell;
        for (let c = 0; c < cols; c++) {
          const nx = (c + 0.5) / cols;
          const thr = BAYER[by | (c & 3)];
          const u = nx * 0.78 + ny * 0.52;
          const wave = Math.sin(u * 12 - t * 1.15) * 0.5 + 0.5;
          const rib = Math.exp(-Math.pow((ny - (0.86 - nx * 0.72 + Math.sin(nx * 4 + t * 0.6) * 0.09)) / 0.24, 2));
          // Keep soft & ethereal so big gallery rows own the foreground
          const corner = Math.max(smooth(0.22, 0.0, ny), smooth(0.78, 1.0, ny), smooth(0.14, 0.0, nx), smooth(0.86, 1.0, nx));
          const v = rib * (0.18 + 0.30 * wave) + corner * 0.34 * wave;
          const lvl = Math.floor((v + thr * 0.48 - 0.13) * 5.8);
          push(b, 0, Math.min(4, lvl), c * cell, dy);
        }
      }
      flush(b);
      return;
    }

    if (mode === 'shatter-vs-lock') {
      // WORDLESS CINEMA:
      // Upper band (ny 0.19..0.41): naive repacking shatters into chaotic noisy static on edit pulses (t=0.95, 2.35)
      // Lower band (ny 0.55..0.81): 5 frozen cerulean strata stay completely still & calm; delta slivers click on right
      const p1 = Math.max(0, t - 0.95);
      const p2 = Math.max(0, t - 2.35);
      const shock1 = p1 > 0 && p1 < 1.3 ? Math.exp(-p1 * 2.2) : 0;
      const shock2 = p2 > 0 && p2 < 1.4 ? Math.exp(-p2 * 2.0) : 0;
      const chaos = clamp01(smooth(0.95, 1.35, t) * 0.55 + shock1 * 0.65 + smooth(2.35, 2.75, t) * 0.40 + shock2 * 0.65);
      const tiers = [0.08, 0.23, 0.33, 0.52, 0.59, 0.78]; // 5 frozen tiers, nx in [0.08..0.78]
      const tierTones = [0.84, 0.72, 0.62, 0.52, 0.44];
      const scanX = (p1 > 0 && p1 < 0.75) ? 0.08 + (p1 / 0.75) * 0.70 : (p2 > 0 && p2 < 0.75) ? 0.08 + (p2 / 0.75) * 0.70 : -1;

      for (let r = 0; r < rows; r++) {
        const ny = (r + 0.5) / rows;
        const by = (r & 3) << 2;
        const dy = r * cell;
        const inTop = ny >= 0.20 && ny <= 0.42;
        const inBot = ny >= 0.56 && ny <= 0.78;
        if (!inTop && !inBot) continue;

        for (let c = 0; c < cols; c++) {
          const nx = (c + 0.5) / cols;
          const thr = BAYER[by | (c & 3)];

          if (inTop && nx >= 0.08 && nx <= 0.78) {
            // Find tier
            let ti = 0;
            for (let k = 0; k < 5; k++) if (nx >= tiers[k] && nx < tiers[k + 1]) { ti = k; break; }
            const base = tierTones[ti];
            const distEdit = Math.hypot((nx - 0.38) * aspect, ny - 0.31);
            const ring1 = p1 > 0 ? Math.exp(-Math.pow((distEdit - p1 * 0.85) / 0.07, 2)) * shock1 : 0;
            const ring2 = p2 > 0 ? Math.exp(-Math.pow((distEdit - p2 * 0.85) / 0.07, 2)) * shock2 : 0;
            const n = hash2(c, r, Math.floor(t * 14));
            const drop = n < chaos * 0.56 ? 0 : 1;
            const jitter = (hash2(c + 17, r - 9, Math.floor(t * 12)) - 0.5) * chaos * 0.85;
            const v = drop * (base * (1 - chaos * 0.32) + jitter) + (ring1 + ring2) * 0.65;
            const isCoral = (ring1 + ring2) > 0.24 || (chaos > 0.35 && n > 0.86);
            const lvl = Math.floor((v + thr * 0.48 - 0.14) * 5.8);
            push(b, isCoral ? 2 : 1, Math.min(4, lvl), c * cell, dy);
          }

          if (inBot && nx >= 0.08 && nx <= 0.78) {
            // Crisp 1-cell architectural seam between frozen tiers
            let onSeam = false;
            let ti = 0;
            for (let k = 0; k < 5; k++) {
              if (Math.abs(nx - tiers[k]) < 0.0045 && k > 0) onSeam = true;
              if (nx >= tiers[k] && nx < tiers[k + 1]) ti = k;
            }
            if (onSeam) continue;
            const calm = tierTones[ti] + 0.05 * Math.sin(ny * 14 - ti * 0.8); // totally still horizontally!
            const beam = scanX > 0 ? Math.exp(-Math.pow((nx - scanX) / 0.04, 2)) * 0.42 : 0;
            const v = calm + beam;
            const lvl = Math.floor((v + thr * 0.40 - 0.14) * 5.8);
            push(b, 0, Math.min(4, lvl), c * cell, dy);
          }
        }
      }
      flush(b);
      return;
    }

    if (mode === 'constellation') {
      // Calm, very faint Bayer dot field for the 25-vs-3 ray comparison
      for (let r = 0; r < rows; r++) {
        const ny = (r + 0.5) / rows;
        const by = (r & 3) << 2;
        const dy = r * cell;
        for (let c = 0; c < cols; c++) {
          const nx = (c + 0.5) / cols;
          const thr = BAYER[by | (c & 3)];
          const leftField = nx > 0.08 && nx < 0.46 && ny > 0.24 && ny < 0.76;
          const rightField = nx > 0.54 && nx < 0.92 && ny > 0.24 && ny < 0.76;
          if (!leftField && !rightField) continue;
          const wave = 0.5 + 0.5 * Math.sin(nx * 14 + t * 0.6) * Math.cos(ny * 10 - t * 0.4);
          const v = 0.24 + 0.16 * wave;
          const lvl = Math.floor((v + thr * 0.44 - 0.10) * 5.2);
          push(b, leftField ? 1 : 0, Math.min(3, lvl), c * cell, dy);
        }
      }
      flush(b);
      return;
    }

    if (mode === 'hex-bloom') {
      // Concentric hexagonal Bayer interference rings breathing outward around ZeroGrep
      for (let r = 0; r < rows; r++) {
        const ny = (r + 0.5) / rows;
        const by = (r & 3) << 2;
        const dy = r * cell;
        for (let c = 0; c < cols; c++) {
          const nx = (c + 0.5) / cols;
          const thr = BAYER[by | (c & 3)];
          const px = Math.abs(nx - 0.5) * aspect;
          const py = Math.abs(ny - 0.5);
          // Pointy-top hexagon SDF (matching ZeroGrep's faceted mark!)
          const hexD = Math.max(px * 0.866025 + py * 0.5, py);
          const rings = Math.pow(0.5 + 0.5 * Math.sin(hexD * 30 - t * 1.35), 4);
          const outer = smooth(0.24, 0.72, hexD);
          const v = outer * (0.14 + 0.52 * rings);
          const lvl = Math.floor((v + thr * 0.50 - 0.14) * 5.8);
          push(b, 0, Math.min(4, lvl), c * cell, dy);
        }
      }
      flush(b);
    }
  }

  global.__zgArt = { draw, drawReticle };
})(window);
