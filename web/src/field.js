/*
 * ZeroGrep — Ultra-Fast Duotone Glyph-Dither Top Field (field.js)
 *
 * Recreates the seven-stage aesthetic pipeline observed on Cognition's
 * FrontierCode 2.0 hero (gradient -> mosaic source -> projection ->
 * spring-damped mouse wake -> 4x4 Bayer glyphDither -> cerulean duotone ->
 * blobTracking) with zero external dependencies.
 *
 * Performance engineering (targets < 0.8 ms/frame, zero GC churn):
 * - Pre-computed static base wash, reading-clear mask, and trig LUTs on resize.
 * - Pre-computed slab bounds, animated bar heights, and curve row once per frame.
 * - Zero Math.sin / Math.cos / Math.exp / Math.hypot inside the inner cell loop.
 * - Pointer wake uses squared-distance polynomial falloff only inside cursor AABB.
 * - All glyphs are batched into 5 flat Int16Array buckets -> 5 ctx.fill() calls total.
 * - First frame paints immediately; loop starts on requestIdleCallback.
 * - Adaptive cadence: ~48 fps during active pointer motion, ~24 fps serene idle.
 * - Automatically pauses when scrolled off-screen or tab is hidden.
 * - Renders a single crisp static frame under prefers-reduced-motion or Save-Data.
 */
(function () {
  'use strict';

  const canvas = document.getElementById('hero-field');
  if (!canvas) return;
  const ctx = canvas.getContext('2d', { alpha: true });
  if (!ctx) return;

  const reducedMQ = window.matchMedia('(prefers-reduced-motion: reduce)');
  const saveData = !!(navigator.connection && navigator.connection.saveData);
  const lowCore = typeof navigator.hardwareConcurrency === 'number' && navigator.hardwareConcurrency <= 2;
  let reduced = reducedMQ.matches || saveData || lowCore;

  const CELL = 8; // Logical CSS pixels per dither cell
  const IDLE_DT = 1000 / 24;
  const ACTIVE_DT = 1000 / 48;

  // 4x4 Bayer ordered dithering matrix (normalized -0.45..+0.45 offset baked in)
  const BAYER = new Float32Array([
     0,  8,  2, 10,
    12,  4, 14,  6,
     3, 11,  1,  9,
    15,  7, 13,  5,
  ].map((v) => (v / 16 - 0.5) * 0.88 - 0.32));

  // Five-stop cerulean-cobalt duotone ramp anchored to tokens.css
  const TONES = [
    'rgba(168, 206, 248, 0.36)', // 0: 1u pinpoint dot
    'rgba(128, 184, 246, 0.48)', // 1: 1.7u crisp dot
    'rgba(86, 158, 240, 0.58)',  // 2: micro crosshair +
    'rgba(44, 132, 228, 0.66)',  // 3: hollow micro square
    'rgba(19, 115, 216, 0.74)',  // 4: filled micro square
  ];
  const LEVELS = TONES.length;

  // Domain slabs: Repo RAM tiers, micro bar-histograms, right-edge diff pulse
  // (0 = slab, 1 = bars, 2 = tiers, 3 = delta)
  const SLABS = [
    { x: 0.63, y: 0.06, w: 0.27, h: 0.48, kind: 1, seed: 1.1, amp: 0.86, tint: 0.13, border: true },
    { x: 0.69, y: 0.49, w: 0.19, h: 0.24, kind: 0, seed: 2.7, amp: 0.62, tint: 0.10, border: false },
    { x: 0.875, y: 0.12, w: 0.075, h: 0.52, kind: 3, seed: 4.3, amp: 0.94, tint: 0.14, border: true },
    { x: 0.555, y: 0.14, w: 0.105, h: 0.27, kind: 1, seed: 5.9, amp: 0.60, tint: 0.09, border: false },
    { x: 0.135, y: 0.03, w: 0.115, h: 0.19, kind: 0, seed: 3.4, amp: 0.42, tint: 0, border: false },
    { x: 0.155, y: 0.20, w: 0.095, h: 0.16, kind: 1, seed: 6.2, amp: 0.40, tint: 0.0, border: false },
    { x: 0.305, y: 0.02, w: 0.34, h: 0.11, kind: 2, seed: 8.1, amp: 0.44, tint: 0.08, border: false },
  ];
  const TIER_CUTS = [0.22, 0.36, 0.65, 0.69, 1.0];

  // Retention curve knots across the upper-right
  const CURVE = [
    [0.53, 0.22], [0.58, 0.24], [0.63, 0.205], [0.68, 0.255],
    [0.73, 0.24], [0.785, 0.285], [0.835, 0.265], [0.885, 0.305], [0.94, 0.275],
  ];

  // Two whisper-quiet blob-tracking reticles strictly on the right flank
  const RETICLES = [
    { bx: 0.765, by: 0.245, rx: 0.026, ry: 0.048, fx: 0.21, fy: 0.17, ph: 0.4, w: 58, h: 44, tag: 'T2' },
    { bx: 0.905, by: 0.375, rx: 0.008, ry: 0.065, fx: 0.14, fy: 0.26, ph: 2.1, w: 38, h: 48, tag: 'ΔN' },
  ];

  // State & typed buffers (allocated once per resize)
  let width = 0;
  let height = 0;
  let cols = 0;
  let rows = 0;
  let dpr = 1;
  let cellPx = 8;
  let baseField = new Float32Array(0);
  let maskField = new Float32Array(0);
  let topFadeCol = new Float32Array(0);
  let sinX = new Float32Array(0);
  let cosX = new Float32Array(0);
  let sinY = new Float32Array(0);
  let cosY = new Float32Array(0);
  let curveNy = new Float32Array(0);
  let frameField = new Float32Array(0);
  const buckets = Array.from({ length: LEVELS }, () => new Int16Array(0));
  const counts = new Int32Array(LEVELS);

  // Pre-allocated slab frame cache
  const slabCache = SLABS.map((s) => ({
    s, c0: 0, c1: 0, r0: 0, r1: 0, sx: 0, sy: 0, breath: 1, pulseY: 0, scanX: 0,
    bars: new Float32Array(8),
  }));
  const knotPts = CURVE.map(() => [0, 0]);

  // Spring-damped pointer state (normalized 0..1)
  const ptr = { tx: 0.72, ty: 0.28, x: 0.72, y: 0.28, vx: 0, vy: 0, active: false, strength: 0 };

  // Frame-time telemetry ring buffer
  const samples = new Float32Array(60);
  let sampleIdx = 0;
  let sampleCount = 0;
  window.__zgFieldStats = function () {
    if (!sampleCount) return { frames: 0, avgMs: 0, maxMs: 0, cells: cols * rows, drawCalls: 5 };
    let sum = 0; let max = 0;
    for (let i = 0; i < sampleCount; i++) {
      const v = samples[i]; sum += v; if (v > max) max = v;
    }
    return {
      frames: sampleCount,
      avgMs: +(sum / sampleCount).toFixed(3),
      maxMs: +max.toFixed(3),
      cells: cols * rows,
      drawCalls: 5,
    };
  };

  function resize() {
    const rect = canvas.getBoundingClientRect();
    width = Math.max(1, Math.floor(rect.width));
    height = Math.max(1, Math.floor(rect.height));
    dpr = Math.min(2, window.devicePixelRatio || 1);
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    cellPx = Math.round(CELL * dpr);
    cols = Math.ceil(width / CELL);
    rows = Math.ceil(height / CELL);

    const n = cols * rows;
    baseField = new Float32Array(n);
    maskField = new Float32Array(n);
    frameField = new Float32Array(n);
    topFadeCol = new Float32Array(rows);
    sinX = new Float32Array(cols);
    cosX = new Float32Array(cols);
    sinY = new Float32Array(rows);
    cosY = new Float32Array(rows);
    curveNy = new Float32Array(cols);
    for (let i = 0; i < LEVELS; i++) {
      buckets[i] = new Int16Array(n * 2);
    }

    const mobileScale = width < 680 ? 0.56 : 1;
    const hideLeftNav = (window.innerWidth || width) >= 1280;

    for (let c = 0; c < cols; c++) {
      const nx = (c + 0.5) / cols;
      sinX[c] = Math.sin(nx * 7.5);
      cosX[c] = Math.cos(nx * 7.5);
    }
    for (let r = 0; r < rows; r++) {
      const ny = (r + 0.5) / rows;
      const tf = Math.max(0, 1 - ny * 1.15);
      topFadeCol[r] = tf;
      sinY[r] = Math.sin(ny * 5.2);
      cosY[r] = Math.cos(ny * 5.2);

      const clearY = Math.max(0, 1 - Math.pow((ny - 0.36) / 0.35, 2));
      const rowOff = r * cols;
      for (let c = 0; c < cols; c++) {
        const nx = (c + 0.5) / cols;
        const flank = Math.min(1, Math.abs(nx - 0.5) * 1.85);
        baseField[rowOff + c] = (0.045 + 0.115 * flank) * tf;

        const clearX = Math.max(0, 1 - Math.pow((nx - 0.44) / 0.24, 2));
        let m = (1 - 0.76 * clearX * clearY) * mobileScale;
        if (hideLeftNav && nx < 0.165) {
          m *= Math.max(0.10, nx / 0.165);
        }
        maskField[rowOff + c] = m;
      }
    }

    render(elapsed);
  }

  function stepSpring() {
    const target = ptr.active ? 1 : 0;
    ptr.strength += (target - ptr.strength) * 0.10;
    if (ptr.strength < 0.004 && !ptr.active) ptr.strength = 0;
    if (ptr.active || ptr.strength > 0.004) {
      ptr.vx = (ptr.vx + (ptr.tx - ptr.x) * 0.085) * 0.76;
      ptr.vy = (ptr.vy + (ptr.ty - ptr.y) * 0.085) * 0.76;
      ptr.x += ptr.vx;
      ptr.y += ptr.vy;
    }
  }

  function render(t) {
    if (cols === 0 || rows === 0) return;
    const t0 = performance.now();

    ctx.clearRect(0, 0, canvas.width, canvas.height);

    // 1. Pre-compute slab bounds & draw faint luminous ice-blue glass slabs + hairline edges
    ctx.save();
    ctx.scale(dpr, dpr);
    for (let i = 0; i < SLABS.length; i++) {
      const sc = slabCache[i];
      const s = sc.s;
      const sx = s.x + 0.007 * Math.sin(t * 0.26 + s.seed);
      const sy = s.y + 0.008 * Math.cos(t * 0.21 + s.seed * 1.3);
      const breath = 0.72 + 0.28 * Math.sin(t * 0.52 + s.seed);
      sc.sx = sx; sc.sy = sy; sc.breath = breath;
      sc.c0 = Math.max(0, Math.floor(sx * cols));
      sc.c1 = Math.min(cols - 1, Math.floor((sx + s.w) * cols));
      sc.r0 = Math.max(0, Math.floor(sy * rows));
      sc.r1 = Math.min(rows - 1, Math.floor((sy + s.h) * rows));
      sc.pulseY = (t * 0.10 + 0.18) % 1;
      sc.scanX = (t * 0.075 + 0.1) % 1;
      if (s.kind === 1) {
        for (let bi = 0; bi < 8; bi++) {
          sc.bars[bi] = 0.24 + 0.60 * (0.5 + 0.5 * Math.sin(bi * 1.37 + s.seed + t * (0.42 + (bi % 3) * 0.11)));
        }
      }
      if (s.tint > 0 && width >= 640) {
        const rx = sx * width;
        const ry = sy * height;
        const rw = s.w * width;
        const rh = s.h * height;
        ctx.fillStyle = `rgba(186, 220, 252, ${(s.tint * breath).toFixed(3)})`;
        ctx.fillRect(rx, ry, rw, rh);
        if (s.border) {
          ctx.strokeStyle = `rgba(19, 115, 216, ${(0.095 * breath).toFixed(3)})`;
          ctx.lineWidth = 1;
          ctx.strokeRect(Math.round(rx) + 0.5, Math.round(ry) + 0.5, Math.round(rw), Math.round(rh));
        }
      }
    }
    ctx.restore();

    // 2. Initialize frameField with base + fast angle-addition wave (zero trig in inner loop)
    const stx = Math.sin(t * 0.36);
    const ctx_ = Math.cos(t * 0.36);
    const sty = Math.sin(t * 0.25);
    const cty = Math.cos(t * 0.25);

    for (let r = 0; r < rows; r++) {
      const waveY = (cosY[r] * cty + sinY[r] * sty) * 0.036 * topFadeCol[r];
      const rowOff = r * cols;
      for (let c = 0; c < cols; c++) {
        frameField[rowOff + c] = baseField[rowOff + c] + (sinX[c] * ctx_ + cosX[c] * stx) * waveY;
      }
    }

    // 3. Stamp slabs strictly inside their own grid bounding boxes
    for (let i = 0; i < slabCache.length; i++) {
      const sc = slabCache[i];
      const s = sc.s;
      const invW = 1 / s.w;
      const invH = 1 / s.h;
      const ampB = s.amp * sc.breath;
      for (let r = sc.r0; r <= sc.r1; r++) {
        const ny = (r + 0.5) / rows;
        const w = (ny - sc.sy) * invH;
        const edgeY = w < 1 - w ? w : 1 - w;
        const rowOff = r * cols;
        for (let c = sc.c0; c <= sc.c1; c++) {
          const nx = (c + 0.5) / cols;
          const u = (nx - sc.sx) * invW;
          const edgeX = u < 1 - u ? u : 1 - u;
          const borderBoost = s.border && (edgeX < 0.04 || edgeY < 0.04) ? 0.16 : 0;
          let v = 0;
          if (s.kind === 0) {
            const arch = 1 - Math.abs(u - 0.5) * 0.8;
            v = ampB * 0.34 * (1 - w * 0.52) * arch + borderBoost;
          } else if (s.kind === 1) {
            const bi = Math.min(7, (u * 8) | 0);
            const bu = u * 8 - bi;
            if (bu > 0.22 && bu < 0.78 && 1 - w < sc.bars[bi]) {
              v = ampB * 0.68 * (0.76 + 0.24 * (1 - w));
            } else {
              v = ampB * 0.20 + borderBoost;
            }
          } else if (s.kind === 2) {
            let ti = 0;
            while (ti < 4 && u > TIER_CUTS[ti]) ti++;
            const near = Math.abs(u - TIER_CUTS[ti]) < 0.014;
            const sd = u - sc.scanX;
            const scan = sd > -0.09 && sd < 0.09 ? (1 - Math.abs(sd) / 0.09) * 0.28 : 0;
            v = near ? 0.02 : ampB * (0.20 + (ti & 1) * 0.10) + scan + borderBoost * 0.5;
          } else {
            const d = w - sc.pulseY;
            const pulse = d > -0.22 && d < 0.22 ? Math.pow(1 - Math.abs(d) / 0.22, 2) * 0.62 : 0;
            const scan = (((w * 24) | 0) & 1) === 0 && u > 0.18 && u < 0.82 ? 0.17 : 0;
            v = ampB * (0.22 + pulse + scan) + borderBoost;
          }
          if (v > frameField[rowOff + c]) frameField[rowOff + c] = v;
        }
      }
    }

    // 4. Stamp stepped retention curve strictly inside its column span
    const cStart = Math.max(0, Math.floor((CURVE[0][0] - 0.01) * cols));
    const cEnd = Math.min(cols - 1, Math.floor((CURVE[CURVE.length - 1][0] + 0.01) * cols));
    for (let i = 0; i < CURVE.length; i++) {
      knotPts[i][0] = CURVE[i][0];
      knotPts[i][1] = CURVE[i][1] + 0.011 * Math.sin(t * 0.38 + i * 0.72);
    }
    let seg = 0;
    for (let c = cStart; c <= cEnd; c++) {
      const nx = (c + 0.5) / cols;
      while (seg < CURVE.length - 2 && nx > knotPts[seg + 1][0]) seg++;
      const [x1, y1] = knotPts[seg];
      const [x2, y2] = knotPts[seg + 1];
      const frac = Math.max(0, Math.min(1, (nx - x1) / (x2 - x1)));
      const cy = y1 + (y2 - y1) * frac;
      curveNy[c] = cy;
      const rMid = (cy * rows) | 0;
      const rLo = Math.max(0, rMid - 2);
      const rHi = Math.min(rows - 1, rMid + 2);
      for (let r = rLo; r <= rHi; r++) {
        const d = Math.abs((r + 0.5) / rows - cy);
        if (d < 0.019) {
          const v = 0.66 * (1 - d / 0.019);
          const idx = r * cols + c;
          if (v > frameField[idx]) frameField[idx] = v;
        }
      }
    }

    // 5. Spring-damped pointer optical wake (AABB-bounded, polynomial falloff)
    if (ptr.strength > 0.008) {
      const aspect = width / Math.max(1, height);
      const rad = 0.34;
      const radX = rad / aspect;
      const pc0 = Math.max(0, Math.floor((ptr.x - radX) * cols));
      const pc1 = Math.min(cols - 1, Math.ceil((ptr.x + radX) * cols));
      const pr0 = Math.max(0, Math.floor((ptr.y - rad) * rows));
      const pr1 = Math.min(rows - 1, Math.ceil((ptr.y + rad) * rows));
      const invR2 = 1 / (rad * rad);
      const boost = 0.34 * ptr.strength;
      for (let r = pr0; r <= pr1; r++) {
        const dy = (r + 0.5) / rows - ptr.y;
        const dy2 = dy * dy;
        const rowOff = r * cols;
        for (let c = pc0; c <= pc1; c++) {
          const dx = ((c + 0.5) / cols - ptr.x) * aspect;
          const u2 = (dx * dx + dy2) * invR2;
          if (u2 < 1) {
            const fall = 1 - u2;
            frameField[rowOff + c] += boost * fall * fall;
          }
        }
      }
    }

    // 6. Quantize via 4x4 Bayer dither into 5 flat typed buckets
    counts.fill(0);
    for (let r = 0; r < rows; r++) {
      const by = (r & 3) << 2;
      const rowOff = r * cols;
      const dy = r * cellPx;
      for (let c = 0; c < cols; c++) {
        const idx = rowOff + c;
        const raw = frameField[idx];
        if (raw < 0.06) continue;
        let val = raw * maskField[idx];
        if (val < 0.055) continue;
        if (val > 1) val = 1;
        let lv = (val * LEVELS + BAYER[by + (c & 3)]) | 0;
        if (lv < 0) continue;
        if (lv >= LEVELS) lv = LEVELS - 1;
        const pos = counts[lv] * 2;
        buckets[lv][pos] = c * cellPx;
        buckets[lv][pos + 1] = dy;
        counts[lv]++;
      }
    }

    // 7. Batched 5-fill GPU draw pass (zero per-cell fill() or drawImage() overhead)
    const half = cellPx >> 1;
    const u = Math.max(1, Math.round(dpr));
    const s1 = Math.max(2, Math.round(1.6 * dpr));
    const s1h = s1 >> 1;
    const arm = Math.max(1, Math.round(1.5 * dpr));
    const s3 = Math.max(3, Math.round(3.6 * dpr));
    const s3h = s3 >> 1;
    const s4 = Math.max(3, Math.round(3.2 * dpr));
    const s4h = s4 >> 1;

    for (let lv = 0; lv < LEVELS; lv++) {
      const cnt = counts[lv];
      if (cnt === 0) continue;
      const arr = buckets[lv];
      ctx.fillStyle = TONES[lv];
      ctx.beginPath();
      if (lv === 0) {
        for (let i = 0; i < cnt; i++) {
          ctx.rect(arr[i * 2] + half, arr[i * 2 + 1] + half, u, u);
        }
      } else if (lv === 1) {
        for (let i = 0; i < cnt; i++) {
          ctx.rect(arr[i * 2] + half - s1h, arr[i * 2 + 1] + half - s1h, s1, s1);
        }
      } else if (lv === 2) {
        const span = arm * 2 + u;
        for (let i = 0; i < cnt; i++) {
          const cx = arr[i * 2] + half;
          const cy = arr[i * 2 + 1] + half;
          ctx.rect(cx - arm, cy, span, u);
          ctx.rect(cx, cy - arm, u, span);
        }
      } else if (lv === 3) {
        for (let i = 0; i < cnt; i++) {
          const x0 = arr[i * 2] + half - s3h;
          const y0 = arr[i * 2 + 1] + half - s3h;
          ctx.rect(x0, y0, s3, u);
          ctx.rect(x0, y0 + s3 - u, s3, u);
          ctx.rect(x0, y0, u, s3);
          ctx.rect(x0 + s3 - u, y0, u, s3);
        }
      } else {
        for (let i = 0; i < cnt; i++) {
          ctx.rect(arr[i * 2] + half - s4h, arr[i * 2 + 1] + half - s4h, s4, s4);
        }
      }
      ctx.fill();
    }

    // 8. Whisper-quiet curve nodes, blob-tracking reticles & spring pointer crosshair
    if (width >= 760) {
      ctx.save();
      ctx.scale(dpr, dpr);

      // Subtle square knot markers along the retention curve
      ctx.fillStyle = 'rgba(19, 115, 216, 0.36)';
      for (let i = 0; i < knotPts.length; i += 2) {
        ctx.fillRect(Math.round(knotPts[i][0] * width) - 2, Math.round(knotPts[i][1] * height) - 2, 4, 4);
      }

      const r0x = (RETICLES[0].bx + Math.sin(t * RETICLES[0].fx + RETICLES[0].ph) * RETICLES[0].rx) * width;
      const r0y = (RETICLES[0].by + Math.cos(t * RETICLES[0].fy + RETICLES[0].ph) * RETICLES[0].ry) * height;
      const r1x = (RETICLES[1].bx + Math.sin(t * RETICLES[1].fx + RETICLES[1].ph) * RETICLES[1].rx) * width;
      const r1y = (RETICLES[1].by + Math.cos(t * RETICLES[1].fy + RETICLES[1].ph) * RETICLES[1].ry) * height;

      ctx.strokeStyle = 'rgba(19, 115, 216, 0.16)';
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 4]);
      ctx.beginPath();
      ctx.moveTo(r0x + RETICLES[0].w * 0.5, r0y);
      ctx.lineTo(r1x - RETICLES[1].w * 0.5, r1y);
      ctx.stroke();
      ctx.setLineDash([]);

      ctx.strokeStyle = 'rgba(19, 115, 216, 0.28)';
      ctx.fillStyle = 'rgba(13, 91, 178, 0.40)';
      ctx.font = '10px "Geist Mono Variable", ui-monospace, monospace';
      const coords = [[r0x, r0y, RETICLES[0]], [r1x, r1y, RETICLES[1]]];
      for (let i = 0; i < coords.length; i++) {
        const [px, py, rt] = coords[i];
        const x0 = Math.round(px - rt.w / 2) + 0.5;
        const y0 = Math.round(py - rt.h / 2) + 0.5;
        const x1 = Math.round(px + rt.w / 2) - 0.5;
        const y1 = Math.round(py + rt.h / 2) - 0.5;
        const k = 7;
        ctx.beginPath();
        ctx.moveTo(x0, y0 + k); ctx.lineTo(x0, y0); ctx.lineTo(x0 + k, y0);
        ctx.moveTo(x1 - k, y0); ctx.lineTo(x1, y0); ctx.lineTo(x1, y0 + k);
        ctx.moveTo(x0, y1 - k); ctx.lineTo(x0, y1); ctx.lineTo(x0 + k, y1);
        ctx.moveTo(x1 - k, y1); ctx.lineTo(x1, y1); ctx.lineTo(x1, y1 - k);
        ctx.stroke();
        ctx.fillText(rt.tag, x0 + 3, y0 - 4);
      }

      // Delicate spring-damped optical pointer crosshair when hovering the hero
      if (ptr.strength > 0.04) {
        const mx = Math.round(ptr.x * width) + 0.5;
        const my = Math.round(ptr.y * height) + 0.5;
        ctx.strokeStyle = `rgba(19, 115, 216, ${(0.22 * ptr.strength).toFixed(3)})`;
        ctx.beginPath();
        ctx.moveTo(mx - 10, my); ctx.lineTo(mx - 4, my);
        ctx.moveTo(mx + 4, my); ctx.lineTo(mx + 10, my);
        ctx.moveTo(mx, my - 10); ctx.lineTo(mx, my - 4);
        ctx.moveTo(mx, my + 4); ctx.lineTo(mx, my + 10);
        ctx.stroke();
      }
      ctx.restore();
    }

    const dtMs = performance.now() - t0;
    samples[sampleIdx] = dtMs;
    sampleIdx = (sampleIdx + 1) % samples.length;
    if (sampleCount < samples.length) sampleCount++;
  }

  let raf = 0;
  let lastDraw = 0;
  let elapsed = 4.2;
  let visible = true;

  function loop(now) {
    raf = 0;
    if (reduced || !visible || document.hidden) return;
    const isMoving = ptr.active || ptr.strength > 0.01;
    const targetDt = isMoving ? ACTIVE_DT : IDLE_DT;
    if (now - lastDraw >= targetDt) {
      const dt = Math.min(0.1, lastDraw ? (now - lastDraw) / 1000 : 0.04);
      lastDraw = now;
      elapsed += dt;
      stepSpring();
      render(elapsed);
    }
    raf = requestAnimationFrame(loop);
  }

  function start() {
    if (reduced || !visible || document.hidden || raf) return;
    lastDraw = performance.now();
    raf = requestAnimationFrame(loop);
  }

  function stop() {
    if (raf) { cancelAnimationFrame(raf); raf = 0; }
  }

  if (window.matchMedia('(hover: hover) and (pointer: fine)').matches && !saveData) {
    window.addEventListener('pointermove', (e) => {
      const rect = canvas.getBoundingClientRect();
      if (e.clientY <= rect.bottom + 80 && e.clientY >= rect.top - 40) {
        ptr.tx = Math.max(0, Math.min(1, (e.clientX - rect.left) / Math.max(1, rect.width)));
        ptr.ty = Math.max(0, Math.min(1, (e.clientY - rect.top) / Math.max(1, rect.height)));
        ptr.active = true;
      } else {
        ptr.active = false;
      }
    }, { passive: true });
    document.addEventListener('pointerleave', () => { ptr.active = false; }, { passive: true });
  }

  if ('IntersectionObserver' in window) {
    new IntersectionObserver((entries) => {
      visible = entries.some((e) => e.isIntersecting);
      if (visible) start(); else stop();
    }, { threshold: 0 }).observe(canvas.parentElement);
  }

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) stop(); else start();
  });

  reducedMQ.addEventListener('change', (e) => {
    reduced = e.matches || saveData || lowCore;
    if (reduced) { stop(); render(elapsed); } else { start(); }
  });

  if ('ResizeObserver' in window) {
    new ResizeObserver(resize).observe(canvas);
  } else {
    window.addEventListener('resize', resize, { passive: true });
  }

  // Paint one crisp static frame immediately; defer continuous loop until idle
  resize();
  if (!reduced) {
    if ('requestIdleCallback' in window) {
      requestIdleCallback(start, { timeout: 140 });
    } else {
      setTimeout(start, 60);
    }
  }

  /* -------------------------------------------------------------------------
   * Secondary generative Bayer glyph-dither plates (canvas[data-dither])
   * Modes: "memory-horizon" | "sweep-radar" | "footer-horizon"
   * Shares the exact 4x4 Bayer matrix & 5-level cerulean glyph language.
   * Each plate is paused via IntersectionObserver when scrolled off-screen.
   * ---------------------------------------------------------------------- */
  function initDitherPlate(el) {
    const pCtx = el.getContext('2d', { alpha: true });
    if (!pCtx) return;
    const mode = el.getAttribute('data-dither') || 'memory-horizon';
    const isDark = false;
    const pCell = mode === 'footer-horizon' ? 8 : 7;
    const pTones = mode === 'footer-horizon'
      ? [
          'rgba(168, 206, 248, 0.34)',
          'rgba(128, 184, 246, 0.46)',
          'rgba(86, 158, 240, 0.56)',
          'rgba(44, 132, 228, 0.64)',
          'rgba(19, 115, 216, 0.72)',
        ]
      : [
          'rgba(168, 206, 248, 0.40)',
          'rgba(119, 177, 241, 0.54)',
          'rgba(62, 142, 232, 0.68)',
          'rgba(19, 115, 216, 0.80)',
          'rgba(13, 91, 178, 0.90)',
        ];

    let pw = 0; let ph = 0; let pc = 0; let pr = 0; let pdpr = 1; let pcp = pCell;
    let pBuckets = Array.from({ length: LEVELS }, () => new Int16Array(0));
    const pCounts = new Int32Array(LEVELS);
    let pElapsed = 2.8;
    let pVisible = false;
    let pRaf = 0;
    let pLast = 0;

    // Deterministic hot nodes for sweep-radar (18 candidate violations inside 1,073 fns)
    const nodes = [
      [0.44, 0.28], [0.49, 0.64], [0.55, 0.38], [0.61, 0.74], [0.66, 0.22],
      [0.71, 0.52], [0.76, 0.31], [0.80, 0.68], [0.85, 0.44], [0.89, 0.25],
      [0.93, 0.61], [0.52, 0.48], [0.63, 0.41], [0.74, 0.79], [0.83, 0.19],
    ];
    // Five frozen Repo RAM tiers + diff tail boundary
    const memCuts = [0.16, 0.33, 0.57, 0.65, 0.82, 1.0];
    const memBase = [0.64, 0.50, 0.40, 0.34, 0.27, 0.16];

    function pResize() {
      const rect = el.getBoundingClientRect();
      pw = Math.max(1, Math.floor(rect.width));
      ph = Math.max(1, Math.floor(rect.height));
      pdpr = Math.min(2, window.devicePixelRatio || 1);
      el.width = Math.floor(pw * pdpr);
      el.height = Math.floor(ph * pdpr);
      pcp = Math.round(pCell * pdpr);
      pc = Math.ceil(pw / pCell);
      pr = Math.ceil(ph / pCell);
      const n = pc * pr;
      pBuckets = Array.from({ length: LEVELS }, () => new Int16Array(n * 2));
      pRender(pElapsed);
    }

    function pRender(t) {
      if (pc === 0 || pr === 0) return;
      pCtx.clearRect(0, 0, el.width, el.height);
      pCounts.fill(0);

      const scanU = (t * 0.14) % 1;
      const pulseV = (t * 0.22) % 1;
      const sweepU = 0.40 + ((t * 0.11) % 0.58);
      const probeX = 0.08 + ((Math.sin(t * 1.9) * 0.5 + 0.5) * 0.22);
      const probeY = 0.22 + ((Math.cos(t * 2.5) * 0.5 + 0.5) * 0.56);

      for (let r = 0; r < pr; r++) {
        const ny = (r + 0.5) / pr;
        const by = (r & 3) << 2;
        const dy = r * pcp;
        for (let c = 0; c < pc; c++) {
          const nx = (c + 0.5) / pc;
          let v = 0;

          if (mode === 'memory-horizon') {
            let ti = 0;
            while (ti < 5 && nx > memCuts[ti]) ti++;
            const prev = ti === 0 ? 0 : memCuts[ti - 1];
            const seam = Math.abs(nx - prev) < 0.008;
            if (seam) {
              v = 0.02;
            } else if (ti < 5) {
              // Frozen SHA-256 stable tier: crisp architectural horizontal strata + gentle vertical breathing
              const strata = (((r + ti * 2) & 3) === 0) ? 0.08 : 0;
              const edgeFade = 1 - Math.abs(ny - 0.52) * 0.55;
              const sd = nx - scanU * 0.82;
              const scan = sd > -0.05 && sd < 0.05 ? (1 - Math.abs(sd) / 0.05) * 0.24 : 0;
              v = (memBase[ti] + strata) * edgeFade + scan;
            } else {
              // Append-only diff tail (ΔN): vibrant cascading block pulse on right edge
              const u = (nx - 0.82) / 0.18;
              const subCol = (u * 3) | 0;
              const frac = u * 3 - subCol;
              if (frac > 0.12 && frac < 0.88) {
                const dp = ny - ((pulseV + subCol * 0.27) % 1);
                const pulse = Math.abs(dp) < 0.22 ? (1 - Math.abs(dp) / 0.22) * 0.62 : 0;
                const fillH = ny > 0.18 + (2 - subCol) * 0.12 ? 0.36 + subCol * 0.16 : 0.10;
                v = fillH + pulse;
              }
            }
          } else if (mode === 'sweep-radar') {
            if (nx < 0.36) {
              // Left: scattered blind rg probes inside sparse dark-gray noise
              const dx = (nx - probeX) * (pw / Math.max(1, ph));
              const dy2 = ny - probeY;
              const d = Math.sqrt(dx * dx + dy2 * dy2);
              const hash = ((c * 37 + r * 91) ^ (c * 13)) & 31;
              v = hash < 3 ? 0.16 : 0.03;
              if (d < 0.22) v += (1 - d / 0.22) * 0.52;
            } else if (nx < 0.40) {
              v = 0.0; // clean central split seam
            } else {
              // Right: 1,073-function dense matrix swept uniformly by Snap 1.3 scanline
              const isTile = (c % 2 === 0) && (r % 2 === 0);
              const passed = nx <= sweepU ? 0.28 : 0.11;
              const beam = Math.abs(nx - sweepU) < 0.024 ? (1 - Math.abs(nx - sweepU) / 0.024) * 0.68 : 0;
              v = (isTile ? passed : passed * 0.45) + beam;
              for (let ni = 0; ni < nodes.length; ni++) {
                const gx = nodes[ni][0];
                const gy = nodes[ni][1];
                if (Math.abs(nx - gx) < 0.024 && Math.abs(ny - gy) < 0.095) {
                  const active = gx <= sweepU + 0.04 ? 0.96 : 0.34;
                  if (active > v) v = active;
                }
              }
            }
          } else {
            // footer-horizon: luminous rising cerulean dither mirroring the hero from below
            const rise = Math.pow(ny, 1.35);
            const wave = 0.5 + 0.5 * Math.sin(nx * 6.4 + t * 0.28) * Math.cos(ny * 4.2 - t * 0.19);
            const colBand = (((c >> 2) + 1) % 7 === 0) ? 0.14 : 0;
            const edgeLift = 0.55 + 0.45 * Math.abs(nx - 0.5) * 1.9;
            v = rise * (0.28 + 0.38 * wave + colBand) * edgeLift;
            if (pw < 680) v *= 0.62;
          }

          if (v < 0.055) continue;
          if (v > 1) v = 1;
          let lv = (v * LEVELS + BAYER[by + (c & 3)]) | 0;
          if (lv < 0) continue;
          if (lv >= LEVELS) lv = LEVELS - 1;
          const pos = pCounts[lv] * 2;
          pBuckets[lv][pos] = c * pcp;
          pBuckets[lv][pos + 1] = dy;
          pCounts[lv]++;
        }
      }

      const half = pcp >> 1;
      const u = Math.max(1, Math.round(pdpr));
      const s1 = Math.max(2, Math.round(1.6 * pdpr));
      const s1h = s1 >> 1;
      const arm = Math.max(1, Math.round(1.5 * pdpr));
      const s3 = Math.max(3, Math.round(3.4 * pdpr));
      const s3h = s3 >> 1;
      const s4 = Math.max(3, Math.round(3.1 * pdpr));
      const s4h = s4 >> 1;

      for (let lv = 0; lv < LEVELS; lv++) {
        const cnt = pCounts[lv];
        if (cnt === 0) continue;
        const arr = pBuckets[lv];
        pCtx.fillStyle = pTones[lv];
        pCtx.beginPath();
        if (lv === 0) {
          for (let i = 0; i < cnt; i++) pCtx.rect(arr[i * 2] + half, arr[i * 2 + 1] + half, u, u);
        } else if (lv === 1) {
          for (let i = 0; i < cnt; i++) pCtx.rect(arr[i * 2] + half - s1h, arr[i * 2 + 1] + half - s1h, s1, s1);
        } else if (lv === 2) {
          const span = arm * 2 + u;
          for (let i = 0; i < cnt; i++) {
            const cx = arr[i * 2] + half;
            const cy = arr[i * 2 + 1] + half;
            pCtx.rect(cx - arm, cy, span, u);
            pCtx.rect(cx, cy - arm, u, span);
          }
        } else if (lv === 3) {
          for (let i = 0; i < cnt; i++) {
            const x0 = arr[i * 2] + half - s3h;
            const y0 = arr[i * 2 + 1] + half - s3h;
            pCtx.rect(x0, y0, s3, u);
            pCtx.rect(x0, y0 + s3 - u, s3, u);
            pCtx.rect(x0, y0, u, s3);
            pCtx.rect(x0 + s3 - u, y0, u, s3);
          }
        } else {
          for (let i = 0; i < cnt; i++) pCtx.rect(arr[i * 2] + half - s4h, arr[i * 2 + 1] + half - s4h, s4, s4);
        }
        pCtx.fill();
      }

      // Crisp architectural hairline overlays & corner-bracket reticles
      if (mode !== 'footer-horizon' && pw >= 360) {
        pCtx.save();
        pCtx.scale(pdpr, pdpr);
        pCtx.font = '10px "Geist Mono Variable", ui-monospace, monospace';
        const lineCol = isDark ? 'rgba(119, 177, 241, 0.30)' : 'rgba(13, 91, 178, 0.30)';
        const textCol = isDark ? 'rgba(168, 206, 248, 0.84)' : 'rgba(13, 91, 178, 0.78)';
        pCtx.strokeStyle = lineCol;
        pCtx.fillStyle = textCol;
        pCtx.lineWidth = 1;

        const pLabel = (txt, lx, ly) => {
          const tw = Math.ceil(pCtx.measureText(txt).width);
          pCtx.fillStyle = 'rgba(241, 240, 238, 0.92)';
          pCtx.fillRect(lx - 4, ly - 10, tw + 8, 13);
          pCtx.fillStyle = textCol;
          pCtx.fillText(txt, lx, ly);
        };

        if (mode === 'memory-horizon') {
          const splitX = Math.round(0.82 * pw) + 0.5;
          pCtx.beginPath();
          pCtx.moveTo(splitX, 8);
          pCtx.lineTo(splitX, ph - 8);
          pCtx.stroke();
          // Reticle on the pulsing diff tail
          const rx = Math.round(0.91 * pw);
          const ry = Math.round(ph * 0.5);
          const rw = Math.min(46, Math.round(pw * 0.08));
          const rh = Math.min(46, Math.round(ph * 0.42));
          const x0 = rx - (rw >> 1) + 0.5; const y0 = ry - (rh >> 1) + 0.5;
          const x1 = rx + (rw >> 1) - 0.5; const y1 = ry + (rh >> 1) - 0.5;
          const k = 6;
          pCtx.beginPath();
          pCtx.moveTo(x0, y0 + k); pCtx.lineTo(x0, y0); pCtx.lineTo(x0 + k, y0);
          pCtx.moveTo(x1 - k, y0); pCtx.lineTo(x1, y0); pCtx.lineTo(x1, y0 + k);
          pCtx.moveTo(x0, y1 - k); pCtx.lineTo(x0, y1); pCtx.lineTo(x0 + k, y1);
          pCtx.moveTo(x1 - k, y1); pCtx.lineTo(x1, y1); pCtx.lineTo(x1, y1 - k);
          pCtx.stroke();
          pLabel('FROZEN PREFIX · 2.54M TOK (T1–T5)', 12, 18);
          if (pw >= 520) pLabel('ΔN TAIL', splitX + 8, 18);
        } else if (mode === 'sweep-radar') {
          const sx = Math.round(0.38 * pw) + 0.5;
          pCtx.beginPath();
          pCtx.moveTo(sx, 8);
          pCtx.lineTo(sx, ph - 8);
          pCtx.stroke();
          pLabel('BLIND RIPGREP PROBES', 12, 18);
          pLabel('SNAP 1.3 · 1,073 FUNCTIONS (13.8 s)', sx + 10, 18);
        }
        pCtx.restore();
      }
    }

    function pLoop(now) {
      pRaf = 0;
      if (reduced || !pVisible || document.hidden) return;
      if (now - pLast >= IDLE_DT) {
        const dt = Math.min(0.1, pLast ? (now - pLast) / 1000 : 0.04);
        pLast = now;
        pElapsed += dt;
        pRender(pElapsed);
      }
      pRaf = requestAnimationFrame(pLoop);
    }

    function pStart() {
      if (reduced || !pVisible || document.hidden || pRaf) return;
      pLast = performance.now();
      pRaf = requestAnimationFrame(pLoop);
    }

    function pStop() {
      if (pRaf) { cancelAnimationFrame(pRaf); pRaf = 0; }
    }

    let pInit = false;
    function pEnsureInit() {
      if (pInit) return;
      pInit = true;
      pResize();
    }

    if ('IntersectionObserver' in window) {
      new IntersectionObserver((entries) => {
        pVisible = entries.some((e) => e.isIntersecting);
        if (pVisible) {
          pEnsureInit();
          pStart();
        } else {
          pStop();
        }
      }, { rootMargin: '240px 0px', threshold: 0 }).observe(el.parentElement || el);
    } else {
      pVisible = true;
      pEnsureInit();
    }
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) pStop(); else pStart();
    });
    reducedMQ.addEventListener('change', () => {
      if (!pInit) return;
      if (reduced) { pStop(); pRender(pElapsed); } else { pStart(); }
    });
    if ('ResizeObserver' in window) {
      new ResizeObserver(() => { if (pInit) pResize(); }).observe(el);
    }
  }

  document.querySelectorAll('canvas[data-dither]').forEach(initDitherPlate);
})();
