#!/usr/bin/env node
// Renders ZeroGrep's Open Graph (1200x630) and GitHub Social Preview (1280x640)
// PNGs matching docs/assets/hero-light.png (with official vendor marks from
// web/src/vendors.js, self-hosted fonts, and DESIGN.md tokens), sized for
// X's 2:1 mobile crop + bottom-left overlay pill and GitHub's 80px safe border.
// Zero external dependencies. Usage: node web/scripts/render-og.mjs [--preview path] [--dark]

import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';

const execFileAsync = promisify(execFile);
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const WEB = path.resolve(__dirname, '..');
const FONTS_DIR = path.join(WEB, 'public', 'fonts');
const ASSETS_DIR = path.join(WEB, 'public', 'assets');
const VENDORS_JS = path.join(WEB, 'src', 'vendors.js');

const CHROME_CANDIDATES = [
  process.env.CHROME_BIN,
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  '/Applications/Chromium.app/Contents/MacOS/Chromium',
  '/usr/bin/google-chrome',
  '/usr/bin/chromium',
  '/usr/bin/chromium-browser',
].filter(Boolean);

const CHROME = CHROME_CANDIDATES.find((p) => fs.existsSync(p));
if (!CHROME) {
  console.error('Could not find Chrome/Chromium. Set CHROME_BIN to its path.');
  process.exit(1);
}

const PREVIEW_PATH = process.argv.includes('--preview')
  ? process.argv[process.argv.indexOf('--preview') + 1]
  : null;
const DARK_MODE = process.argv.includes('--dark');

function zgMark(dark) {
  return dark
    ? `<svg viewBox="-0.9 -0.9 21.8 25.8" width="26" height="31" aria-hidden="true">
        <path fill="#F3F5F8" fill-rule="evenodd" d="M10 0 20 5.86V18.14L10 24 0 18.14V5.86ZM10 4.7 5.99 12 10 19.3 14.01 12Z" />
        <path fill="#D4DAE3" d="M10 0V4.7L3.4 7.82ZM0 5.86 3.4 7.82 5.99 12 3.4 16.18ZM20 18.14 16.6 16.18 14.01 12 16.6 7.82ZM10 24V19.3L16.6 16.18Z" />
        <path fill="#B2BCC9" d="M10 0 0 5.86 3.4 7.82ZM10 0 20 5.86 16.6 7.82ZM10 24 0 18.14 3.4 16.18ZM10 24 20 18.14 16.6 16.18Z" />
        <path fill="none" stroke="#FFFFFF" stroke-width="1.2" stroke-linejoin="round" d="M10 0 20 5.86V18.14L10 24 0 18.14V5.86ZM10 4.7 5.99 12 10 19.3 14.01 12Z" />
      </svg>`
    : `<svg viewBox="-0.9 -0.9 21.8 25.8" width="26" height="31" aria-hidden="true">
        <path fill="#FFFFFF" fill-rule="evenodd" d="M10 0 20 5.86V18.14L10 24 0 18.14V5.86ZM10 4.7 5.99 12 10 19.3 14.01 12Z" />
        <path fill="#E9ECF1" d="M10 0V4.7L3.4 7.82ZM0 5.86 3.4 7.82 5.99 12 3.4 16.18ZM20 18.14 16.6 16.18 14.01 12 16.6 7.82ZM10 24V19.3L16.6 16.18Z" />
        <path fill="#D3D8E0" d="M10 0 0 5.86 3.4 7.82ZM10 0 20 5.86 16.6 7.82ZM10 24 0 18.14 3.4 16.18ZM10 24 20 18.14 16.6 16.18Z" />
        <path fill="none" stroke="#08090C" stroke-width="1.5" stroke-linejoin="round" d="M10 0 20 5.86V18.14L10 24 0 18.14V5.86ZM10 4.7 5.99 12 10 19.3 14.01 12Z" />
      </svg>`;
}

const SUBQ_MARK = `<svg viewBox="0 0 48 48" width="15" height="15" aria-hidden="true">
  <rect width="16" height="16" fill="#FFE237"/>
  <rect x="16" y="16" width="16" height="16" fill="#999489"/>
  <rect x="32" width="16" height="16" fill="#EB521E"/>
  <rect y="32" width="16" height="16" fill="#3F7D31"/>
  <rect x="32" y="32" width="16" height="16" fill="#0834BC"/>
</svg>`;

const VARIANTS = [
  {
    name: 'og',
    out: path.join(ASSETS_DIR, 'og.png'),
    width: 1200,
    height: 630,
    padX: 64, // inner width 1072px (~268px/col)
    padTop: 40, // clears X 2:1 15px top crop with 25px visible margin
    railInset: 38,
    headlineSize: 74,
    subSize: 21,
    valSize: 44,
    gapTopToHero: 22,
    gapLedeToPodium: 22,
  },
  {
    name: 'github',
    out: path.join(ASSETS_DIR, 'github-social-preview.png'),
    width: 1280,
    height: 640,
    padX: 88, // strictly inside GitHub's 40pt (~80px) safe border; inner width 1104px
    padTop: 84, // strictly inside GitHub's 80px top border
    railInset: 62,
    headlineSize: 72,
    subSize: 21,
    valSize: 42,
    gapTopToHero: 18,
    gapLedeToPodium: 18,
  },
];

const CARDS = [
  {
    bench: 'VulnBench 2.0',
    benchIcon: 'snyk',
    rank: '#1',
    val: '87.4%',
    note: 'Micro F1 · $1.11 total',
    r2Icon: 'claude',
    r2Name: 'Claude Opus 5.5',
    r2Val: '84.6%',
  },
  {
    bench: 'ReviewBench',
    benchIcon: 'github',
    rank: '#1',
    val: '97.0%',
    note: 'H+M prec · $0.25/PR',
    r2Icon: 'githubcopilot',
    r2Name: 'Copilot Lite',
    r2Val: '95.9%',
  },
  {
    bench: 'CodeReview50',
    benchIcon: 'kodus',
    rank: '#1',
    val: '59.6%',
    note: 'Recall · $0.059/PR',
    r2Icon: 'openai',
    r2Name: 'GPT-6.3 Astra',
    r2Val: '58.8%',
  },
  {
    bench: 'SWE-bench Lite',
    benchIcon: 'princeton',
    rank: '#1',
    val: '89.1%',
    note: 'Acc@1 · 274 issues',
    r2Icon: 'hku',
    r2Name: 'FastCode',
    r2Val: '86.1%',
  },
];

function cardHtml(v, dark = false) {
  const palette = dark
    ? {
        bg: '#0b0e14',
        subqBg: 'rgba(11, 14, 20, 0.85)',
        inkPrimary: '#f3f5f8',
        inkSecondary: '#b4bac4',
        inkTertiary: '#8b929e',
        inkAccent: '#6cb0f7',
        lineRail: 'rgba(255, 255, 255, 0.065)',
        lineSubtle: 'rgba(255, 255, 255, 0.12)',
        lineStrong: 'rgba(255, 255, 255, 0.24)',
        lineTick: 'rgba(255, 255, 255, 0.34)',
        lineMedia: 'rgba(255, 255, 255, 0.10)',
        sep: 'rgba(255, 255, 255, 0.30)',
      }
    : {
        bg: '#f7f6f4',
        subqBg: 'rgba(247, 246, 244, 0.88)',
        inkPrimary: '#08090c',
        inkSecondary: '#424549',
        inkTertiary: '#5d6167',
        inkAccent: '#0d5bb2',
        lineRail: 'rgba(8, 9, 12, 0.065)',
        lineSubtle: 'rgba(8, 9, 12, 0.11)',
        lineStrong: 'rgba(8, 9, 12, 0.26)',
        lineTick: 'rgba(8, 9, 12, 0.36)',
        lineMedia: 'rgba(0, 0, 0, 0.10)',
        sep: 'rgba(8, 9, 12, 0.30)',
      };

  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<script src="/vendors.js"></script>
<style>
  @font-face {
    font-family: 'Newsreader Display';
    font-style: normal;
    font-weight: 400;
    src: url('/fonts/newsreader-display-latin.woff2') format('woff2');
  }
  @font-face {
    font-family: 'Geist Variable';
    font-style: normal;
    font-weight: 100 900;
    src: url('/fonts/geist-latin.woff2') format('woff2');
  }
  @font-face {
    font-family: 'Geist Mono Variable';
    font-style: normal;
    font-weight: 100 900;
    src: url('/fonts/geist-mono-latin.woff2') format('woff2');
  }

  * { box-sizing: border-box; margin: 0; padding: 0; }
  html {
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
    font-optical-sizing: auto;
  }
  body {
    width: ${v.width}px;
    height: ${v.height}px;
    overflow: hidden;
    background: ${palette.bg};
    color: ${palette.inkPrimary};
    font-family: 'Geist Variable', -apple-system, sans-serif;
    position: relative;
  }

  canvas#dither {
    position: absolute;
    inset: 0;
    width: ${v.width}px;
    height: ${v.height}px;
    display: block;
    pointer-events: none;
  }

  .rail {
    position: absolute;
    top: 0;
    bottom: 0;
    width: 1px;
    background: ${palette.lineRail};
  }
  .rail-l { left: ${v.railInset}px; }
  .rail-r { right: ${v.railInset}px; }

  .tick {
    position: absolute;
    top: ${v.padTop + 11}px;
    width: 2px;
    height: 9px;
    background: ${palette.lineTick};
  }
  .tick-l { left: ${v.railInset}px; }
  .tick-r { right: ${v.railInset}px; }

  .frame {
    position: absolute;
    inset: 0;
    border: 1px solid ${palette.lineMedia};
    pointer-events: none;
    z-index: 5;
  }

  .safe {
    position: relative;
    z-index: 2;
    width: 100%;
    padding: ${v.padTop}px ${v.padX}px 0;
    display: flex;
    flex-direction: column;
  }

  .top {
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .brand {
    display: inline-flex;
    align-items: center;
    gap: 11px;
    font-size: 25px;
    font-weight: 500;
    letter-spacing: -0.024em;
    line-height: 1;
    color: ${palette.inkPrimary};
  }
  .subq {
    display: inline-flex;
    align-items: center;
    gap: 9px;
    padding: 7px 13px;
    background: ${palette.subqBg};
    border: 1px solid ${palette.lineSubtle};
    font-family: 'Geist Mono Variable', ui-monospace, monospace;
    font-size: 14px;
    letter-spacing: -0.005em;
    color: ${palette.inkSecondary};
    line-height: 1;
  }
  .subq strong {
    font-weight: 500;
    color: ${palette.inkPrimary};
  }

  .hero {
    margin-top: ${v.gapTopToHero}px;
  }
  h1 {
    font-family: 'Newsreader Display', Georgia, serif;
    font-weight: 400;
    font-size: ${v.headlineSize}px;
    line-height: 0.99;
    letter-spacing: -0.032em;
    color: ${palette.inkPrimary};
    font-kerning: normal;
  }
  .lede {
    margin-top: 15px;
    font-size: ${v.subSize}px;
    font-weight: 400;
    line-height: 1.25;
    letter-spacing: -0.01em;
    color: ${palette.inkSecondary};
    white-space: nowrap;
  }
  .lede strong {
    font-weight: 500;
    color: ${palette.inkPrimary};
  }
  .lede .sep {
    color: ${palette.sep};
    margin: 0 7px;
  }

  /* 4-column podium matching docs/assets/hero-light.png */
  .podium {
    margin-top: ${v.gapLedeToPodium}px;
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    border-top: 1.25px solid ${palette.lineStrong};
    border-bottom: 1px solid ${palette.lineSubtle};
  }
  .card {
    min-width: 0;
    padding: 15px 18px 13px;
    display: flex;
    flex-direction: column;
    border-left: 1px solid ${palette.lineSubtle};
  }
  .card:first-child {
    border-left: none;
    padding-left: 0;
  }
  .card:last-child {
    padding-right: 0;
  }
  .card-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .card-title {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    font-size: 16.5px;
    font-weight: 500;
    letter-spacing: -0.015em;
    color: ${palette.inkPrimary};
    line-height: 1.1;
    white-space: nowrap;
  }
  .rank {
    font-family: 'Geist Mono Variable', monospace;
    font-size: 13px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    color: ${palette.inkAccent};
  }
  .val {
    margin-top: 10px;
    font-size: ${v.valSize}px;
    font-weight: 500;
    line-height: 1.0;
    letter-spacing: -0.035em;
    font-variant-numeric: tabular-nums;
    color: ${palette.inkAccent};
  }
  .note {
    margin-top: 6px;
    font-family: 'Geist Mono Variable', monospace;
    font-size: 12.5px;
    letter-spacing: -0.01em;
    font-variant-numeric: tabular-nums;
    color: ${palette.inkTertiary};
    white-space: nowrap;
  }
  .runner {
    margin-top: 12px;
    padding-top: 9px;
    border-top: 1px solid ${palette.lineRail};
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    font-size: 13px;
    line-height: 1.1;
    color: ${palette.inkSecondary};
  }
  .runner-left {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    min-width: 0;
    white-space: nowrap;
  }
  .r2-tag {
    font-family: 'Geist Mono Variable', monospace;
    font-size: 12px;
    color: ${palette.inkTertiary};
    font-variant-numeric: tabular-nums;
  }
  .r2-val {
    font-family: 'Geist Mono Variable', monospace;
    font-size: 12.5px;
    font-variant-numeric: tabular-nums;
    color: ${palette.inkSecondary};
    flex-shrink: 0;
  }
  .v-ico {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
    line-height: 0;
  }

  /* ALSO #1 strip */
  .also {
    margin-top: 12px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    font-size: 13.5px;
    line-height: 1.2;
    color: ${palette.inkSecondary};
    white-space: nowrap;
  }
  .also-left {
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
  .also-tag {
    font-family: 'Geist Mono Variable', monospace;
    font-size: 12px;
    font-weight: 600;
    letter-spacing: 0.03em;
    color: ${palette.inkAccent};
    margin-right: 4px;
  }
  .also strong {
    font-weight: 600;
    color: ${palette.inkPrimary};
  }
  .also-muted {
    color: ${palette.inkTertiary};
  }
  .also-sep {
    color: ${palette.sep};
    margin: 0 5px;
  }
  .also-right {
    font-family: 'Geist Mono Variable', monospace;
    font-size: 12.5px;
    color: ${palette.inkTertiary};
  }
  .also-num {
    font-variant-numeric: tabular-nums;
    color: ${palette.inkPrimary};
  }
</style>
</head>
<body>
  <canvas id="dither" width="${v.width}" height="${v.height}"></canvas>
  <span class="rail rail-l"></span>
  <span class="rail rail-r"></span>
  <span class="tick tick-l"></span>
  <span class="tick tick-r"></span>

  <div class="safe">
    <div class="top">
      <div class="brand">${zgMark(dark)}<span>ZeroGrep</span></div>
      <div class="subq">${SUBQ_MARK}<span><strong>SubQ Savant 1.4</strong> &amp; <strong>Snap 1.3</strong></span></div>
    </div>

    <div class="hero">
      <h1>Grep was a workaround<br />for small windows.</h1>
      <p class="lede">Open-source Repo RAM for coding agents<span class="sep">·</span><strong>99.99%</strong> cached prefix<span class="sep">·</span>16 MCP tools, MIT</p>
    </div>

    <div class="podium">
      ${CARDS.map(
        (c) => `<div class="card">
        <div class="card-head">
          <span class="card-title"><span class="v-ico" data-v="${c.benchIcon}" data-sz="17"></span><span>${c.bench}</span></span>
          <span class="rank">${c.rank}</span>
        </div>
        <div class="val">${c.val}</div>
        <div class="note">${c.note}</div>
        <div class="runner">
          <span class="runner-left"><span class="r2-tag">#2</span><span class="v-ico" data-v="${c.r2Icon}" data-sz="14"></span><span>${c.r2Name}</span></span>
          <span class="r2-val">${c.r2Val}</span>
        </div>
      </div>`
      ).join('\n      ')}
    </div>

    <div class="also">
      <span class="also-left">
        <span class="also-tag">ALSO #1</span>
        <strong>Loc-Bench V1</strong> <span class="also-num">93.4%</span>
        <span class="also-muted">(#2</span><span class="v-ico" data-v="salesforce" data-sz="14"></span><span class="also-muted">SweRank 89.8%)</span>
        <span class="also-sep">·</span>
        <strong>ContextBench</strong> <span class="also-num">40.5</span>
        <span class="also-muted">(#2</span><span class="v-ico" data-v="huawei" data-sz="14"></span><span class="also-muted">JiuwenSwarm 38.9)</span>
      </span>
      <span class="also-right">0 unverified citations</span>
    </div>
  </div>

  <div class="frame"></div>

  <script>
    (function () {
      const dark = ${dark ? 'true' : 'false'};
      const V = window.__zgVendors;
      document.querySelectorAll('.v-ico[data-v]').forEach((el) => {
        const key = el.getAttribute('data-v');
        const sz = Number(el.getAttribute('data-sz') || 14);
        const neutralMono = ['hku', 'huawei', 'salesforce', 'princeton', 'github', 'githubcopilot', 'openai'].includes(key);
        const markup = V.svg(key, sz, '', {
          mono: false,
          onDark: dark && neutralMono,
        });
        el.innerHTML = markup;
      });

      const W = ${v.width};
      const H = ${v.height};
      const canvas = document.getElementById('dither');
      const dpr = window.devicePixelRatio || 1;
      canvas.width = W * dpr;
      canvas.height = H * dpr;
      const ctx = canvas.getContext('2d');
      ctx.scale(dpr, dpr);

      const bayer = [
        [0, 8, 2, 10],
        [12, 4, 14, 6],
        [3, 11, 1, 9],
        [15, 7, 13, 5],
      ];
      const step = 11;
      const ramp = dark
        ? ['rgba(108, 176, 247, 0.22)', 'rgba(108, 176, 247, 0.30)', 'rgba(168, 206, 248, 0.38)']
        : ['rgba(119, 177, 241, 0.38)', 'rgba(19, 115, 216, 0.32)', 'rgba(13, 91, 178, 0.40)'];

      function smooth(e0, e1, x) {
        const t = Math.max(0, Math.min(1, (x - e0) / (e1 - e0)));
        return t * t * (3 - 2 * t);
      }

      for (let gy = 0; gy * step < H; gy++) {
        const y = gy * step + 5.5;
        const ny = y / H;
        const topWave = (1 - smooth(0.0, 0.16, ny)) * 0.40;
        const tierMod = 0.85 + 0.15 * Math.sin(ny * Math.PI * 10 + 0.4);
        for (let gx = 0; gx * step < W; gx++) {
          const x = gx * step + 5.5;
          const nx = x / W;
          const rightWave = smooth(0.78, 0.995, nx) * (0.76 + 0.24 * Math.sin(ny * Math.PI * 2.2 - 0.6));
          const leftWhisper = (1 - smooth(0.0, 0.05, nx)) * (1 - smooth(0.0, 0.32, ny)) * 0.30;
          const wave = 0.5 + 0.5 * Math.sin(nx * 14 + ny * 9) * Math.cos(ny * 7 - nx * 4);
          const quietX = smooth(0.035, 0.08, nx) * (1 - smooth(0.86, 0.96, nx));
          const quietY = smooth(0.06, 0.18, ny) * (1 - smooth(0.84, 0.95, ny));
          let intensity = (topWave * (0.45 + 0.55 * nx) + rightWave * tierMod + leftWhisper) * (0.65 + 0.35 * wave);
          intensity *= 1 - quietX * quietY * 0.93;
          const blClear = (1 - smooth(0.0, 0.48, nx)) * smooth(0.80, 0.94, ny);
          intensity *= 1 - blClear;

          const threshold = (bayer[gy & 3][gx & 3] + 0.5) / 16;
          if (intensity <= threshold * 0.72) continue;
          if (intensity > 0.64) {
            ctx.fillStyle = ramp[2];
            ctx.fillRect(x - 2.2, y - 0.5, 4.4, 1);
            ctx.fillRect(x - 0.5, y - 2.2, 1, 4.4);
          } else if (intensity > 0.35) {
            ctx.fillStyle = ramp[1];
            ctx.fillRect(x - 0.9, y - 0.9, 1.8, 1.8);
          } else {
            ctx.fillStyle = ramp[0];
            ctx.fillRect(x - 0.7, y - 0.7, 1.4, 1.4);
          }
        }
      }
    })();
  </script>
</body>
</html>`;
}

function previewHtml() {
  return `<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    width: 1200px;
    height: 860px;
    background: #141619;
    font-family: -apple-system, BlinkMacSystemFont, sans-serif;
    padding: 36px;
    display: grid;
    grid-template-columns: 380px 380px 1fr;
    gap: 28px;
    color: #fff;
  }
  .col { display: flex; flex-direction: column; gap: 20px; }
  .lbl { font-size: 12px; font-weight: 600; letter-spacing: 0.04em; text-transform: uppercase; color: #9aa0a6; margin-bottom: 8px; }
  .phone-dark { background: #000000; padding: 16px; border-radius: 18px; border: 1px solid #222; }
  .phone-light { background: #ffffff; padding: 16px; border-radius: 18px; border: 1px solid #e5e7eb; }
  .x-card {
    position: relative;
    width: 344px;
    height: 172px;
    border-radius: 14px;
    overflow: hidden;
    border: 1px solid rgba(128,128,128,0.28);
  }
  .x-card img { width: 100%; height: 100%; object-fit: cover; object-position: center; display: block; }
  .x-pill {
    position: absolute;
    left: 12px;
    bottom: 12px;
    background: rgba(15, 20, 25, 0.78);
    color: #fff;
    font-size: 12px;
    font-weight: 500;
    padding: 3px 7px;
    border-radius: 4px;
    max-width: 75%;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .x-domain { font-size: 12px; margin-top: 6px; color: #71767b; }
  .gh-wrap {
    position: relative;
    width: 344px;
    height: 172px;
    border-radius: 8px;
    overflow: hidden;
  }
  .gh-wrap img { width: 100%; height: 100%; display: block; }
  .gh-safe {
    position: absolute;
    left: 6.25%; right: 6.25%; top: 12.5%; bottom: 12.5%;
    border: 1px dashed rgba(220, 38, 38, 0.85);
    pointer-events: none;
  }
  .desktop-card {
    position: relative;
    width: 504px;
    height: 252px;
    border-radius: 16px;
    overflow: hidden;
    border: 1px solid #2f3336;
  }
  .desktop-card img { width: 100%; height: 100%; object-fit: cover; display: block; }
</style>
</head>
<body>
  <div class="col">
    <div>
      <div class="lbl">X Mobile Dark (344px, 2:1 crop + pill)</div>
      <div class="phone-dark">
        <div class="x-card">
          <img src="/out/og.png" />
          <div class="x-pill">ZeroGrep — Grep was a workaround...</div>
        </div>
        <div class="x-domain">From yigitkucuk.com</div>
      </div>
    </div>
    <div>
      <div class="lbl">X Mobile Light (344px, 2:1 crop + pill)</div>
      <div class="phone-light">
        <div class="x-card">
          <img src="/out/og.png" />
          <div class="x-pill">yigitkucuk.com</div>
        </div>
        <div class="x-domain">From yigitkucuk.com</div>
      </div>
    </div>
    <div>
      <div class="lbl">GitHub 1280×640 w/ 80px safe border</div>
      <div class="phone-dark">
        <div class="gh-wrap">
          <img src="/out/github-social-preview.png" />
          <div class="gh-safe"></div>
        </div>
      </div>
    </div>
  </div>
  <div class="col" style="grid-column: span 2;">
    <div>
      <div class="lbl">X Desktop Dark (504px, 2:1 crop + pill)</div>
      <div class="phone-dark" style="width: fit-content;">
        <div class="desktop-card">
          <img src="/out/og.png" />
          <div class="x-pill" style="font-size:13px;padding:4px 8px;">ZeroGrep — Grep was a workaround for small windows</div>
        </div>
        <div class="x-domain">From yigitkucuk.com</div>
      </div>
    </div>
    <div>
      <div class="lbl">X Desktop Light (504px, 1.91:1 LinkedIn/Slack)</div>
      <div class="phone-light" style="width: fit-content;">
        <div class="desktop-card" style="height:265px;border-color:#d0d7de;">
          <img src="/out/og.png" style="object-fit:contain;" />
        </div>
      </div>
    </div>
  </div>
</body>
</html>`;
}

function startServer() {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const url = (req.url || '/').split('?')[0];
      const variant = VARIANTS.find((v) => url === `/render/${v.name}`);
      if (variant) {
        res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', Connection: 'close' });
        res.end(cardHtml(variant, DARK_MODE));
        return;
      }
      if (url === '/render/og-dark') {
        res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', Connection: 'close' });
        res.end(cardHtml(VARIANTS[0], true));
        return;
      }
      if (url === '/preview') {
        res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', Connection: 'close' });
        res.end(previewHtml());
        return;
      }
      if (url === '/vendors.js') {
        res.writeHead(200, { 'Content-Type': 'application/javascript; charset=utf-8', Connection: 'close' });
        fs.createReadStream(VENDORS_JS).pipe(res);
        return;
      }
      if (url.startsWith('/fonts/')) {
        const f = path.join(FONTS_DIR, path.basename(url));
        if (fs.existsSync(f)) {
          res.writeHead(200, { 'Content-Type': 'font/woff2', Connection: 'close' });
          fs.createReadStream(f).pipe(res);
          return;
        }
      }
      if (url.startsWith('/out/')) {
        const f = path.join(ASSETS_DIR, path.basename(url));
        if (fs.existsSync(f)) {
          res.writeHead(200, { 'Content-Type': 'image/png', Connection: 'close' });
          fs.createReadStream(f).pipe(res);
          return;
        }
      }
      res.writeHead(404, { Connection: 'close' });
      res.end('not found');
    });
    server.listen(0, '127.0.0.1', () => {
      resolve({ server, port: server.address().port });
    });
  });
}

async function screenshot(url, outFile, width, height, scale = 2) {
  const tmpFile = `${outFile}.raw.png`;
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), 'zg-og-chrome-'));
  try {
    await execFileAsync(
      CHROME,
      [
        '--headless=new',
        `--user-data-dir=${profileDir}`,
        '--no-first-run',
        '--no-default-browser-check',
        '--use-mock-keychain',
        '--password-store=basic',
        '--disable-extensions',
        '--disable-background-networking',
        '--disable-sync',
        '--disable-gpu',
        '--hide-scrollbars',
        `--force-device-scale-factor=${scale}`,
        `--window-size=${width},${height}`,
        '--virtual-time-budget=1500',
        `--screenshot=${tmpFile}`,
        url,
      ],
      { timeout: 25000, maxBuffer: 10 * 1024 * 1024 }
    );
  } finally {
    fs.rmSync(profileDir, { recursive: true, force: true });
  }

  if (scale !== 1) {
    try {
      await execFileAsync(
        'ffmpeg',
        ['-y', '-loglevel', 'error', '-i', tmpFile, '-vf', `scale=${width}:${height}:flags=lanczos`, '-compression_level', '9', outFile],
        { timeout: 15000 }
      );
      fs.unlinkSync(tmpFile);
      return;
    } catch {
      fs.unlinkSync(tmpFile);
      await screenshot(url, outFile, width, height, 1);
      return;
    }
  }
  fs.renameSync(tmpFile, outFile);
}

async function main() {
  fs.mkdirSync(ASSETS_DIR, { recursive: true });
  const { server, port } = await startServer();
  try {
    for (const v of VARIANTS) {
      await screenshot(`http://127.0.0.1:${port}/render/${v.name}`, v.out, v.width, v.height, 2);
      const kb = (fs.statSync(v.out).size / 1024).toFixed(1);
      console.log(`rendered ${path.relative(process.cwd(), v.out)} (${v.width}x${v.height}, ${kb} KB)`);
    }
    if (PREVIEW_PATH) {
      fs.mkdirSync(path.dirname(PREVIEW_PATH), { recursive: true });
      await screenshot(`http://127.0.0.1:${port}/preview`, PREVIEW_PATH, 1200, 860, 1);
      console.log(`rendered preview ${PREVIEW_PATH}`);
    }
  } finally {
    server.close();
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
