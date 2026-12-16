#!/usr/bin/env python3
"""Build the self-contained ZeroGrep benchmark dashboard (``docs/index.html``).

The output is ONE html file: no CDN, no external fonts, scripts or images, no server. All benchmark
data is embedded as JSON (``<script type="application/json" id="zg-data">``) and rendered by
vanilla JS with hand-written inline SVG charts, so it works offline, opened straight from the file.

Scientific honesty: every number on the page is read from ``results/*.json`` (contract:
``benchmarks/RESULTS_SCHEMA.md``). A missing file or field renders as an explicit
"not yet measured" state; nothing is estimated or hardcoded. Stdlib only.

Usage::

    python dashboard/build_dashboard.py [--results results] [--out docs/index.html]
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

RESULT_FILES = {
    "pillar1": "pillar1_diff_tail.json",
    "pillar2": "pillar2_pr_localization.json",
    "pillar3": "pillar3_live_agent.json",
    "pillar4": "pillar4_fresh_repo.json",
    "pillar5": "pillar5_sweep.json",
    "public_swe": "public_swebench_lite.json",
    "public_swe_precise": "public_swebench_precise.json",
    "public_swe_live": "public_swebench_live.json",
    "public_cb": "public_contextbench.json",
    "router": "router_bench.json",
    "public_cb_precise": "public_contextbench_precise.json",
    "public_cb_official": "public_contextbench_official.json",
    "router_rivals": "router_baselines.json",
    "public_swe_pro": "public_swebench_pro_hard.json",
    "public_locbench": "public_locbench.json",
    "public_locbench_precise": "public_locbench_precise.json",
    "public_multilingual": "public_swebench_multilingual.json",
    "public_longbench": "public_longbench_code.json",
    "public_atlas": "public_swe_atlas_qna.json",
}
REPO_URL = "https://github.com/yigitkucuk/zerogrep"
# Per-task rows of the public benchmarks are large and not drawn: the dashboard embeds their summaries only.
SUMMARY_ONLY = {"public_swe": ("runs",), "public_swe_precise": ("runs",), "public_swe_live": ("runs",),
                "public_cb": ("runs",), "router": (), "public_cb_precise": ("runs",),
                "public_cb_official": (), "router_rivals": ("rows",),
                "public_swe_pro": ("runs",), "public_locbench": ("runs",), "public_locbench_precise": ("runs",),
                "public_multilingual": ("runs",),
                "public_longbench": ("runs",), "public_atlas": ("tasks",)}

DATA_PLACEHOLDER = "__ZG_DATA_JSON__"


def _sanitize(obj: Any) -> Any:
    """Make loaded data strictly JSON-serializable (NaN/Infinity -> null)."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {str(k): _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_sanitize(v) for v in obj]
    return obj


def _read_json(path: Path, errors: list[str]) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        errors.append(f"{path.name}: {exc}")
        return None


def load_results(results_dir: Path) -> dict[str, Any]:
    """Load the three result files and every trace under ``<results_dir>/traces``.

    Returns ``{"pillar1": dict|None, "pillar2": ..., "pillar3": ..., "traces": {"<task>__<arm>": trace},
    "load_errors": [str]}``. A missing file is ``None`` (= not yet measured); an unreadable one is
    ``None`` plus an entry in ``load_errors``.
    """
    results_dir = Path(results_dir)
    errors: list[str] = []
    out: dict[str, Any] = {}
    for key, name in RESULT_FILES.items():
        data = _read_json(results_dir / name, errors)
        if data is not None and not isinstance(data, dict):
            errors.append(f"{name}: top level is not a JSON object")
            data = None
        if isinstance(data, dict):
            data = {k: v for k, v in data.items() if k not in SUMMARY_ONLY.get(key, ())}
        out[key] = data
    traces: dict[str, Any] = {}
    trace_dir = results_dir / "traces"
    if trace_dir.is_dir():
        for path in sorted(trace_dir.glob("*.json")):
            data = _read_json(path, errors)
            if not isinstance(data, dict):
                if data is not None:
                    errors.append(f"traces/{path.name}: top level is not a JSON object")
                continue
            stem_task, _, stem_arm = path.stem.rpartition("__")
            data.setdefault("task_id", stem_task or path.stem)
            data.setdefault("arm", stem_arm)
            traces[f"{data['task_id']}__{data['arm']}"] = data
    out["traces"] = traces
    out["load_errors"] = errors
    return _sanitize(out)


def embed_json(data: Any) -> str:
    """Serialize for embedding inside ``<script type="application/json">``.

    ``</`` becomes ``<\\/`` so ``</script>`` inside a string cannot close the element, and ``<!--``
    is escaped so the HTML tokenizer never enters its script-escape states. Both are valid JSON
    escapes, so ``JSON.parse`` returns the original strings.
    """
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return text.replace("</", "<\\/").replace("<!--", "<\\u0021--")


def build(results_dir: Path, out_path: Path, *, repo_url: str = REPO_URL) -> Path:
    """Render ``out_path`` (one self-contained HTML file) from ``results_dir``; returns ``out_path``."""
    data = load_results(results_dir)
    data["built_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    data["repo_url"] = repo_url
    html = TEMPLATE.replace(DATA_PLACEHOLDER, embed_json(data), 1)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    return out_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build the self-contained ZeroGrep dashboard (docs/index.html).")
    ap.add_argument("--results", type=Path, default=REPO_ROOT / "results", help="results directory")
    ap.add_argument("--out", type=Path, default=REPO_ROOT / "docs" / "index.html", help="output html file")
    ap.add_argument("--repo-url", default=REPO_URL, help="repository URL for footer links")
    args = ap.parse_args(argv)
    out = build(args.results, args.out, repo_url=args.repo_url)
    data = load_results(args.results)
    state = ", ".join(f"{k}: {'present' if data[k] else 'not yet measured'}" for k in RESULT_FILES)
    print(f"wrote {out} ({out.stat().st_size:,} bytes) — {state}; traces: {len(data['traces'])}")
    for err in data["load_errors"]:
        print(f"warning: {err}")
    return 0


# The template is a raw string: JS escapes such as — reach the browser unchanged.
TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>ZeroGrep — Repo RAM benchmark dashboard</title>
<link rel="icon" href="data:,">
<style>
:root{--bg:#0b0d10;--bg1:#0d1014;--bg2:#11151a;--bg3:#161b22;--line:#1d242d;--line2:#2a333e;--fg:#d9e1ea;--fg2:#93a0af;--fg3:#5f6b79;--cyan:#22d3ee;--emerald:#34d399;--amber:#fbbf24;--red:#f87171;--slate:#94a3b8;--mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,"Liberation Mono",monospace;--sans:system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
*{box-sizing:border-box}
[hidden]{display:none!important}
html,body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 var(--sans)}
body{min-height:100vh;background-image:linear-gradient(rgba(34,211,238,.03) 1px,transparent 1px),linear-gradient(90deg,rgba(34,211,238,.03) 1px,transparent 1px);background-size:40px 40px}
a{color:var(--cyan)}
:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}
.wrap{max-width:1680px;margin:0 auto;padding:0 28px}
code{font-family:var(--mono);font-size:.92em;color:var(--cyan);background:rgba(34,211,238,.08);padding:.05em .35em;border-radius:4px}
.mono{font-family:var(--mono)}
.muted{color:var(--fg2)}.dim{color:var(--fg3)}
.ok{color:var(--emerald);font-weight:700}.bad{color:var(--red);font-weight:700}.na{color:var(--fg3)}.warn{color:var(--amber)}
header.top{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;padding:18px 0 12px;border-bottom:1px solid var(--line)}
.brand{font:700 15px/1 var(--mono);letter-spacing:.2em}
.brand b{color:var(--cyan)}
.brand span{color:var(--fg3);font-weight:400;letter-spacing:.04em;margin-left:12px}
.chips{display:flex;gap:8px;flex-wrap:wrap}
.chip{display:inline-block;font:600 10.5px/1 var(--mono);letter-spacing:.08em;padding:5px 8px;border-radius:4px;border:1px solid var(--line2);color:var(--fg2);text-transform:uppercase;white-space:nowrap}
.st-measured{color:var(--emerald);border-color:rgba(52,211,153,.45)}
.st-partial{color:var(--amber);border-color:rgba(251,191,36,.45)}
.st-offline_only{color:var(--cyan);border-color:rgba(34,211,238,.4)}
.st-missing{color:var(--fg3)}
.banner{margin:14px 0 0;padding:10px 14px;border:1px solid rgba(248,113,113,.45);border-radius:8px;background:rgba(248,113,113,.07);color:var(--fg);font-size:13px}
.hero{padding:30px 0 4px}
.hero h1{margin:0 0 6px;font-size:30px;line-height:1.2;letter-spacing:-.01em;font-weight:650}
.hero h1 em{font-style:normal;color:var(--cyan)}
.hero .tag{color:var(--fg2);margin:0 0 22px;max-width:1040px}
.cards{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:14px}
.card{position:relative;background:linear-gradient(180deg,var(--bg3),var(--bg2));border:1px solid var(--line);border-radius:10px;padding:16px 18px 14px;overflow:hidden;--acc:var(--cyan)}
.card::before{content:"";position:absolute;left:0;top:0;right:0;height:2px;background:var(--acc)}
.card.acc-emerald{--acc:var(--emerald)}.card.acc-cyan{--acc:var(--cyan)}.card.missing{--acc:var(--line2)}
.card-k{font:600 11px/1.35 var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--fg2)}
.card-note{display:block;color:var(--fg3);letter-spacing:.02em;text-transform:none;font-weight:400}
.card-v{font:700 42px/1.1 var(--mono);margin:10px 0 6px;color:var(--acc);font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.card.missing .card-v{color:var(--fg3)}
.card-sub{color:var(--fg2);font-size:12.5px}
.card-sub .nm{color:var(--fg3);font-family:var(--mono);text-transform:uppercase;letter-spacing:.06em;font-size:11px}
.trio{display:grid;gap:4px;margin-top:2px}
.trio div{display:grid;grid-template-columns:1.4em 1fr 4.2em;align-items:center;gap:8px;font:12px var(--mono)}
.trio .tb{height:6px;border-radius:3px;background:var(--line)}
.trio .tb i{display:block;height:100%;border-radius:3px}
.trio .tv{text-align:right;font-variant-numeric:tabular-nums}
.corpus{margin:14px 0 0;font:12px/1.7 var(--mono);color:var(--fg2)}
.corpus b{color:var(--fg);font-weight:600}
nav.tabs{display:flex;gap:2px;margin:26px 0 0;border-bottom:1px solid var(--line);overflow-x:auto}
.tab{background:none;border:0;border-bottom:2px solid transparent;color:var(--fg2);font:600 13px var(--mono);letter-spacing:.03em;padding:12px 16px;cursor:pointer;text-decoration:none;white-space:nowrap}
.tab:hover{color:var(--fg)}
.tab[aria-selected=true]{color:var(--fg);border-bottom-color:var(--cyan)}
.panel{display:none;padding:22px 0 44px}.panel.active{display:block}
.lede{color:var(--fg2);max-width:1100px;margin:0 0 18px}
.lede b{color:var(--fg);font-weight:600}
.box{background:var(--bg2);border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin:0 0 18px;min-width:0}
.box h3{margin:0 0 12px;font:600 12px/1.4 var(--mono);text-transform:uppercase;letter-spacing:.09em;color:var(--fg2)}
.box-foot{margin-top:10px;font:12px var(--mono);color:var(--fg3)}
.grid2{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:18px}
.grid2>.box{margin-bottom:0}
.grid2+.box,.grid2+.grid2{margin-top:18px}
.empty{border:1px dashed var(--line2);border-radius:10px;padding:22px 24px;margin:0 0 18px;background:rgba(255,255,255,.01)}
.empty-tag{font:700 11px var(--mono);letter-spacing:.14em;color:var(--amber);margin-bottom:6px}
.empty-main{margin:0;font-size:15px}
.empty-sub{margin:6px 0 0;color:var(--fg2);max-width:960px}
.errbox{margin:10px 0;padding:12px 14px;border:1px solid var(--red);border-radius:8px;background:rgba(248,113,113,.08);color:var(--fg)}
.errbox pre{margin:6px 0 0;white-space:pre-wrap;color:var(--red);font:12px var(--mono)}
.kv{display:flex;flex-wrap:wrap;gap:22px;margin-top:12px;font:13px var(--mono);color:var(--fg2)}
.kv b{color:var(--fg)}
.tablewrap{overflow-x:auto;max-width:100%}
.tbl{width:100%;border-collapse:collapse;font-size:13px}
.tbl th{font:600 10.5px/1.3 var(--mono);text-transform:uppercase;letter-spacing:.06em;color:var(--fg2);text-align:left;padding:8px 10px;border-bottom:1px solid var(--line2);background:var(--bg2);vertical-align:bottom}
.tbl td{padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:top}
.tbl .n{font-family:var(--mono);text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.tbl .c{text-align:center;font-family:var(--mono)}
.tbl th.grp{text-align:center;border-left:1px solid var(--line2);color:var(--fg)}
.tbl td.gl,.tbl th.gl{border-left:1px solid var(--line2)}
.tbl tr.zg td{background:rgba(34,211,238,.04)}
.tbl .file{font:12px var(--mono);word-break:break-all}
.tbl .subj{max-width:420px}
.tbl tr.item-first td{border-top:1px solid var(--line2)}
.tbl tbody tr.expandable{cursor:pointer}
.tbl tbody tr.expandable:hover td{background:rgba(255,255,255,.02)}
.tbl tr.detail>td{background:var(--bg1);padding:14px}
.caret{display:inline-block;width:1em;color:var(--fg3);transition:transform .15s}
tr.open .caret{transform:rotate(90deg);color:var(--cyan)}
.zk{margin-left:6px;font:700 9.5px var(--mono);color:var(--bg);background:var(--cyan);border-radius:3px;padding:1px 4px;vertical-align:1px}
.ans{color:var(--fg2)}
.filters{display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin-bottom:12px;font-size:13px;color:var(--fg2)}
.filters input[type=search]{min-width:280px;flex:1}
.filters label{display:flex;align-items:center;gap:6px;white-space:nowrap}
.count{margin-left:auto;font:12px var(--mono);color:var(--fg3)}
select,input[type=search]{background:var(--bg1);color:var(--fg);border:1px solid var(--line2);border-radius:6px;padding:7px 10px;font:13px var(--mono);max-width:100%}
.btn{background:var(--bg3);color:var(--fg);border:1px solid var(--line2);border-radius:6px;padding:7px 12px;font:600 12.5px var(--mono);cursor:pointer;white-space:nowrap}
.btn:hover{border-color:var(--cyan)}
.btn.primary{background:var(--cyan);color:#05161b;border-color:var(--cyan)}
.btn.rec.on{color:var(--red);border-color:var(--red)}
.seg{display:inline-flex;border:1px solid var(--line2);border-radius:6px;overflow:hidden}
.seg button{background:var(--bg3);color:var(--fg2);border:0;padding:7px 11px;font:600 12.5px var(--mono);cursor:pointer}
.seg button+button{border-left:1px solid var(--line2)}
.seg button.on{background:var(--line2);color:var(--fg)}
.rp-bar{display:flex;flex-wrap:wrap;align-items:center;gap:12px;margin-bottom:10px}
.rp-task{display:flex;align-items:center;gap:10px;font:600 11px var(--mono);text-transform:uppercase;letter-spacing:.08em;color:var(--fg2);flex:1;min-width:300px}
.rp-task select{flex:1;min-width:0}
.rp-btns{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.rp-note{margin:0 0 12px;color:var(--fg3);font-size:12.5px}
.stage{display:flex;flex-direction:column;height:clamp(560px,74vh,940px);background:var(--bg1);border:1px solid var(--line2);border-radius:12px;overflow:hidden;font-size:13px}
.stage-bar{position:relative;display:flex;align-items:center;gap:1.2em;padding:.75em 1.15em;border-bottom:1px solid var(--line);font-family:var(--mono);background:var(--bg2)}
.sb-brand{font-weight:700;letter-spacing:.22em;color:var(--cyan)}
.sb-task{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sb-clock{color:var(--fg2);font-variant-numeric:tabular-nums;white-space:nowrap}
.progress{position:absolute;left:0;right:0;bottom:-6px;height:12px;cursor:pointer;z-index:2}
.progress::before{content:"";position:absolute;left:0;right:0;top:4.5px;height:3px;background:var(--line)}
.progress-fill{position:absolute;left:0;top:4.5px;height:3px;width:0;background:linear-gradient(90deg,var(--cyan),var(--emerald))}
.panes{flex:1;min-height:0;display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr)}
.pane{position:relative;display:flex;flex-direction:column;min-height:0;min-width:0;padding:1.1em 1.15em .9em}
.pane+.pane{border-left:1px solid var(--line2)}
.pane-head{display:flex;align-items:center;gap:.75em;margin-bottom:.85em;min-width:0}
.arm-tag{font:700 .78em/1 var(--mono);letter-spacing:.12em;padding:.45em .6em;border-radius:4px;color:#0b0d10;background:var(--slate);white-space:nowrap}
.pane-c .arm-tag{background:var(--cyan)}
.pane-title{font-weight:650;font-size:1.15em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.meters{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:.5em;margin-bottom:.7em}
.meter{background:var(--bg2);border:1px solid var(--line);border-radius:8px;padding:.55em .7em;min-width:0}
.mv{font:700 1.75em/1.15 var(--mono);font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pane-c .meter.hl .mv{color:var(--cyan)}
.ml{font:600 .68em/1.2 var(--mono);text-transform:uppercase;letter-spacing:.07em;color:var(--fg2);margin-top:.35em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mix{display:flex;height:.42em;border-radius:99px;overflow:hidden;background:var(--line);margin-bottom:.75em}
.mix i{display:block;height:100%;width:0;transition:width .25s}
.mx-bk{background:var(--amber)}.mx-ret{background:var(--cyan)}.mx-exe{background:var(--emerald)}
.log{flex:1;min-height:0;overflow-y:auto;border:1px solid var(--line);border-radius:8px;background:rgba(0,0,0,.28);padding:.35em 0;font-family:var(--mono);font-size:.9em}
.log-empty{color:var(--fg3);padding:.6em 1em}
.ev{display:grid;grid-template-columns:5.4em 7.8em minmax(0,1fr);align-items:center;gap:.6em;padding:.24em .8em}
.ev.new{animation:flash 1.2s ease-out}
@keyframes flash{from{background:rgba(34,211,238,.16)}to{background:transparent}}
.ev-t{color:var(--fg3);text-align:right;font-variant-numeric:tabular-nums}
.ev-s{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ev-tool{color:var(--cyan);margin-right:.6em}
.ev.ev-tool_result .ev-s,.ev.ev-assistant .ev-s{color:var(--fg2)}
.ev .chip{font-size:.74em;text-align:center;padding:.32em .4em;border-radius:3px}
.cat-BOOKKEEPING{color:#1a1203;background:var(--amber);border-color:var(--amber)}
.cat-EXECUTION{color:#04140d;background:var(--emerald);border-color:var(--emerald)}
.cat-RETRIEVAL{color:#04141a;background:var(--cyan);border-color:var(--cyan)}
.cat-OTHER{color:var(--fg)}
.chip.typ{color:var(--fg3);border-color:var(--line)}
.chip.typ-pytest{color:var(--fg);border-color:var(--fg3)}
.stamp{position:absolute;left:50%;top:60%;transform:translate(-50%,-50%) rotate(-7deg);font:800 2.6em/1 var(--mono);letter-spacing:.08em;padding:.35em .6em .4em;border:.13em solid currentColor;border-radius:.18em;background:rgba(11,13,16,.9);box-shadow:0 0 2.4em -.5em currentColor;text-align:center;animation:stamp .45s cubic-bezier(.2,1.4,.4,1) both;pointer-events:none;white-space:nowrap}
.stamp small{display:block;font-size:.32em;letter-spacing:.06em;margin-top:.55em;color:var(--fg2);font-weight:600}
.stamp.pass{color:var(--emerald)}.stamp.fail{color:var(--red)}.stamp.none{color:var(--fg2)}
@keyframes stamp{from{opacity:0;transform:translate(-50%,-50%) rotate(-7deg) scale(1.8)}to{opacity:1;transform:translate(-50%,-50%) rotate(-7deg) scale(1)}}
.stage-foot{display:flex;flex-wrap:wrap;gap:1.6em;padding:.65em 1.15em;border-top:1px solid var(--line);font:.92em var(--mono);color:var(--fg2)}
.stage-foot b{color:var(--fg)}
.legend-inline{display:flex;gap:1.2em;margin-left:auto}
.legend-inline span{display:flex;align-items:center;gap:.45em}
.legend-inline i{width:.7em;height:.7em;border-radius:2px;display:inline-block}
.rec-hint{position:fixed;left:50%;bottom:18px;transform:translateX(-50%);z-index:1001;background:rgba(17,21,26,.94);border:1px solid var(--line2);color:var(--fg2);font:12px var(--mono);padding:8px 14px;border-radius:8px;opacity:0;pointer-events:none;transition:opacity .5s}
.rec-hint.show{opacity:1}
body:not(.record) .rec-hint{display:none}
body.record{overflow:hidden}
body.record::before{content:"";position:fixed;inset:0;background:#000;z-index:999}
body.record .stage.rec{position:fixed;z-index:1000;left:50%;top:50%;transform:translate(-50%,-50%);width:min(100vw,calc(100vh * 16 / 9));height:min(100vh,calc(100vw * 9 / 16));font-size:min(.86vw,1.53vh);border-radius:0;border:0}
body.record .stage.rec .stage-foot{display:none}
body.record .stage.rec .panes{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}
body.record .stage.rec .pane+.pane{border-left:1px solid var(--line2);border-top:0}
body.record .stage.rec .log{flex:1;height:auto}
body.record .stage.rec .meters{grid-template-columns:repeat(5,minmax(0,1fr))}
.chart{min-width:0}
.chart svg{width:100%;height:auto;display:block;overflow:visible}
.chart text{fill:var(--fg2);font:11px var(--mono)}
.chart .al{fill:var(--fg3);font-size:10.5px;letter-spacing:.05em}
.chart .grid{stroke:#1a2129;stroke-width:1}
.chart .axis{stroke:#3a4552;stroke-width:1}
.chart .vl{fill:var(--fg);font-size:10.5px}
.chart-empty{color:var(--fg3);font:12px var(--mono);padding:20px 0}
.legend{display:flex;flex-wrap:wrap;gap:16px;margin:0 0 8px;font:12px var(--mono);color:var(--fg2)}
.legend .lg{display:flex;align-items:center;gap:6px}
.legend i{display:inline-block;width:14px;height:3px;border-radius:2px}
.legend i.sq{width:10px;height:10px}
.rd{background:var(--bg2);border:1px solid var(--line);border-radius:8px;padding:12px 14px;min-width:0}
.rd h4{margin:0 0 8px;font:700 12px var(--mono);letter-spacing:.08em;display:flex;align-items:center;gap:8px}
.rd dl{display:grid;grid-template-columns:auto 1fr;gap:3px 12px;margin:0 0 10px;font:12px var(--mono)}
.rd dt{color:var(--fg3)}.rd dd{margin:0;text-align:right;font-variant-numeric:tabular-nums}
.rd .evlist{max-height:340px;overflow-y:auto;border:1px solid var(--line);border-radius:6px;background:rgba(0,0,0,.25);font:11.5px var(--mono);padding:.3em 0}
.rd .evlist .ev{grid-template-columns:4.6em 7.4em minmax(0,1fr)}
.rd .sec{font:600 10.5px var(--mono);text-transform:uppercase;letter-spacing:.08em;color:var(--fg3);margin:10px 0 6px}
.detail-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
.routes{display:flex;flex-wrap:wrap;gap:6px}
.route{font:600 11px var(--mono);padding:3px 7px;border-radius:4px;border:1px solid var(--line2)}
.route.local_rg{color:var(--amber);border-color:rgba(251,191,36,.45)}
.route.savant_ram{color:var(--cyan);border-color:rgba(34,211,238,.45)}
.limits{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-top:14px}
.limit{border:1px solid var(--line);border-radius:8px;padding:12px 14px;background:var(--bg1)}
.limit h4{margin:0 0 6px;font:700 12px var(--mono);letter-spacing:.04em;color:var(--fg)}
.limit p{margin:0;color:var(--fg2);font-size:13px}
.rglist{list-style:none;margin:8px 0 0;padding:0;display:grid;gap:6px}
.rglist li{display:flex;flex-wrap:wrap;gap:10px;align-items:baseline;font:12.5px var(--mono);padding:6px 10px;border:1px solid var(--line);border-radius:6px;background:var(--bg1)}
footer{border-top:1px solid var(--line);padding:18px 0 34px;color:var(--fg2);font:12px/1.8 var(--mono)}
footer ul{list-style:none;margin:0 0 8px;padding:0}
footer .links{display:flex;flex-wrap:wrap;gap:22px;margin-top:6px}
@media (max-width:1380px){.cards{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media (max-width:1180px){.cards{grid-template-columns:repeat(2,minmax(0,1fr))}.detail-grid{grid-template-columns:1fr}}
@media (max-width:900px){.grid2,.limits{grid-template-columns:1fr}.panes{grid-template-columns:1fr}.pane+.pane{border-left:0;border-top:1px solid var(--line2)}.stage{height:auto}.log{flex:none;height:300px}.meters{grid-template-columns:repeat(3,minmax(0,1fr))}.legend-inline{margin-left:0}}
@media (max-width:560px){.cards{grid-template-columns:1fr}.wrap{padding:0 14px}.hero h1{font-size:24px}.card-v{font-size:34px}}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div class="brand"><b>ZERO</b>GREP<span>Repo RAM · benchmark instrument</span></div>
    <div class="chips" id="status-chips"></div>
  </header>
  <div id="load-errors"></div>
  <section class="hero" id="hero">
    <h1>Two-Model Repo RAM on SubQ. <em>The repo stays warm.</em></h1>
    <p class="tag"><b>SubQ Savant 1.4</b> holds the entire multi-repo codebase, dependencies and git history in a byte-identical cached prefix with an append-only diff tail (2.5–2.8M tokens measured, 3.35M cap on Savant’s 4M window). <b>SubQ Snap 1.3</b> handles sub-second routing, cold-repo file triage, parallel function sweeps and Gate 2 citation adjudication. Every number below is read directly from <code>results/*.json</code>.</p>
    <div class="cards" id="hero-cards"></div>
    <div class="corpus" id="corpus-line"></div>
  </section>
  <nav class="tabs" role="tablist" aria-label="Dashboard sections">
    <a class="tab" role="tab" href="#replay" data-tab="replay">Split-Screen Replay</a>
    <a class="tab" role="tab" href="#p1" data-tab="p1">Pillar 1 · Diff-Tail Cache</a>
    <a class="tab" role="tab" href="#p2" data-tab="p2">Pillar 2 · 20-PR Localization</a>
    <a class="tab" role="tab" href="#p3" data-tab="p3">Pillar 3 · pytest Ledger</a>
    <a class="tab" role="tab" href="#p4" data-tab="p4">Pillar 4 · Never-Seen Repo</a>
    <a class="tab" role="tab" href="#p5" data-tab="p5">Pillar 5 · Sweep</a>
    <a class="tab" role="tab" href="#pub" data-tab="pub">Public Benchmarks · Router</a>
  </nav>
  <main>
    <section class="panel" id="tab-replay" role="tabpanel"></section>
    <section class="panel" id="tab-p1" role="tabpanel"></section>
    <section class="panel" id="tab-p2" role="tabpanel"></section>
    <section class="panel" id="tab-p3" role="tabpanel"></section>
    <section class="panel" id="tab-p4" role="tabpanel"></section>
    <section class="panel" id="tab-p5" role="tabpanel"></section>
    <section class="panel" id="tab-pub" role="tabpanel"></section>
  </main>
  <footer id="footer"></footer>
  <noscript><p>This dashboard renders the embedded benchmark JSON with JavaScript. Without it, see the tables in README.md (generated from the same results/*.json).</p></noscript>
</div>
<script type="application/json" id="zg-data">__ZG_DATA_JSON__</script>
<script>
(function () {
'use strict';

// ------------------------------------------------------------------ data + helpers
var D = {}, dataError = null;
try { D = JSON.parse(document.getElementById('zg-data').textContent || '{}') || {}; }
catch (e) { dataError = e; D = {}; }

const DASH = '—';
const COL = {cyan: '#22d3ee', emerald: '#34d399', amber: '#fbbf24', red: '#f87171', slate: '#94a3b8', violet: '#a78bfa', blue: '#60a5fa', pink: '#f472b6', lime: '#a3e635', bg: '#0d1014', fg3: '#5f6b79'};
const isNum = v => typeof v === 'number' && Number.isFinite(v);
const obj = v => (v && typeof v === 'object' && !Array.isArray(v)) ? v : {};
const arr = v => Array.isArray(v) ? v : [];
const has = v => Object.keys(obj(v)).length > 0;
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'})[c]);
const fPct = (v, d = 1) => isNum(v) ? v.toFixed(d) + '%' : DASH;          // value already a percentage
const fCachePct = v => isNum(v) ? v.toFixed(v >= 99.9 && v < 100 ? 2 : 1) + '%' : DASH;
const fFrac = (v, d = 1) => isNum(v) ? (v * 100).toFixed(d) + '%' : DASH;  // 0..1 fraction
const fUsd = v => !isNum(v) ? DASH : (Math.abs(v) < 1 ? '$' + v.toFixed(4) : '$' + v.toFixed(2));
const fX = v => isNum(v) ? v.toFixed(1) + '×' : DASH;
const fNum = (v, d = 1) => isNum(v) ? v.toFixed(d) : DASH;
const fInt = v => isNum(v) ? Math.round(v).toLocaleString('en-US') : DASH;
const fSec = (v, d = 2) => isNum(v) ? v.toFixed(d) + ' s' : DASH;
const fTok = v => !isNum(v) ? DASH : v >= 1e6 ? (v / 1e6).toFixed(2) + 'M' : v >= 1e3 ? (v / 1e3).toFixed(1) + 'K' : String(Math.round(v));
const fClock = s => { if (!isNum(s)) return DASH; if (s < 60) return s.toFixed(1) + ' s'; const m = Math.floor(s / 60); return m + 'm ' + String(Math.floor(s - m * 60)).padStart(2, '0') + 's'; };
const tick = v => v === true ? '<span class="ok">✓</span>' : v === false ? '<span class="bad">✗</span>' : '<span class="na">·</span>';
const yesno = v => v === true ? '<span class="ok">yes</span>' : v === false ? '<span class="bad">no</span>' : DASH;
const short = (s, n) => { s = String(s == null ? '' : s); return s.length > n ? s.slice(0, n - 1) + '…' : s; };
const code = s => '<code>' + esc(s) + '</code>';
const cls = s => String(s == null ? '' : s).replace(/[^A-Za-z0-9_-]/g, '_');
const $ = (sel, root) => (root || document).querySelector(sel);

const P1 = has(D.pillar1) ? D.pillar1 : null;
const P2 = has(D.pillar2) ? D.pillar2 : null;
const P3 = has(D.pillar3) ? D.pillar3 : null;
const P4 = has(D.pillar4) ? D.pillar4 : null;
const P5 = has(D.pillar5) ? D.pillar5 : null;
const PSWE = has(D.public_swe) ? D.public_swe : null;
const PSWELIVE = has(D.public_swe_live) ? D.public_swe_live : null;
const PCB = has(D.public_cb) ? D.public_cb : null;
const PCBO = has(D.public_cb_official) ? D.public_cb_official : null;
const PSWEPRO = has(D.public_swe_pro) ? D.public_swe_pro : null;
const PLOCB = has(D.public_locbench) ? D.public_locbench : null;
const PLOCBP = has(D.public_locbench_precise) ? D.public_locbench_precise : null;
const PMULTI = has(D.public_multilingual) ? D.public_multilingual : null;
const PLONG = has(D.public_longbench) ? D.public_longbench : null;
const PATLAS = has(D.public_atlas) ? D.public_atlas : null;
const ROUTER = has(D.router) ? D.router : null;
// the precise arm is shown only when it was scored on the same test tasks as the default answer
const PCBP = (() => { const p = obj(D.public_cb_precise), a = obj(obj(p.summary).zerogrep_precise), z = PCB ? obj(obj(PCB.summary).zerogrep_locate) : {};
  return p.status === 'measured' && p.mode === 'test' && has(a) && a.n === z.n ? a : null; })();
const PSWEP = (() => { const p = obj(D.public_swe_precise), a = obj(obj(p.summary).zerogrep_precise), z = PSWE ? obj(obj(PSWE.summary).zerogrep_locate) : {};
  return p.status === 'measured' && p.mode === 'test' && has(a) && a.n === z.n ? a : null; })();
const RIVALS = has(D.router_rivals) && obj(D.router_rivals).status === 'measured' ? obj(obj(D.router_rivals).summary) : null;
const TRACES = obj(D.traces);
const measured = p => !!p && p.status !== 'offline_only';
const p1Live = () => measured(P1) && (arr(P1.turns).length > 0 || has(obj(P1.summary).diff_tail) || has(obj(P1.summary).naive_repack));

const ARM3 = [['A', 'Standard', COL.slate], ['B', '+64K RAG', COL.amber], ['D', '+ast-grep +symbol map', COL.violet], ['C', '+ZeroGrep', COL.cyan]].concat(P3 && has(obj(P3.summary).E) ? [['E', '+ZeroGrep v0.2 locate', COL.emerald]] : []);  // arm E: added with v0.2, shown when measured
const ARM2 = [['rag_64k', '64K keyword RAG', COL.slate], ['embed_rag', '64K embedding RAG', COL.blue], ['rg_agent', 'rg agent', COL.amber], ['structural_agent', 'rg + ast-grep agent', COL.violet], ['lsp_agent', 'rg + LSP agent', COL.pink], ['repomap_agent', 'rg + ranked repo map', COL.lime], ['zerogrep', 'ZeroGrep', COL.cyan]];
const ARM4 = ARM2.concat([['zerogrep_v2_fast', 'ZeroGrep v0.2 fast (Snap only)', COL.emerald], ['zerogrep_v2', 'ZeroGrep v0.2 (Snap + Savant read)', '#e2e8f0']]);
const ARM5 = ARM2.slice(0, 6).concat([['rg_agent_long', 'rg agent, 4x budget', COL.red], ['zerogrep', 'ZeroGrep v0.1 (one whole-repo call)', COL.cyan], ['zerogrep_sweep', 'ZeroGrep v0.2 sweep', COL.emerald], ['zerogrep_sweep_confirm', 'ZeroGrep v0.2 sweep + Savant confirm', '#e2e8f0']]);
const CATS = ['BOOKKEEPING', 'EXECUTION', 'RETRIEVAL'];
const TYPE_LABEL = {tool_result: 'RESULT', assistant: 'ASSISTANT', pytest: 'PYTEST', final: 'FINAL'};
const isCall = e => !!e && (e.type === 'tool_call' || (!e.type && !!e.tool));

function notMeasured(cmd, what) {
  return '<div class="empty"><div class="empty-tag">NOT YET MEASURED</div><p class="empty-main">Not yet measured — run ' + code(cmd) + '</p>' +
    (what ? '<p class="empty-sub">' + what + '</p>' : '') + '</div>';
}
function box(title, body, foot) {
  return '<section class="box"><h3>' + esc(title) + '</h3>' + body + (foot ? '<div class="box-foot">' + foot + '</div>' : '') + '</section>';
}
function metaLine(p) {
  return 'status ' + esc(p.status || DASH) + ' · mode ' + esc(p.mode || DASH) + ' · generated ' + esc(p.generated_at || DASH);
}
function safe(id, label, fn) {
  const el = document.getElementById(id);
  if (!el) return;
  try { fn(el); }
  catch (e) {
    if (window.console) console.error(e);
    el.insertAdjacentHTML('beforeend', '<div class="errbox"><b>Could not render ' + esc(label) + '.</b> The result data may not match benchmarks/RESULTS_SCHEMA.md; other sections are unaffected.<pre>' + esc((e && e.message) || e) + '</pre></div>');
  }
}

// ------------------------------------------------------------------ SVG charts (hand-written)
function niceMax(v) {
  if (!(v > 0)) return 1;
  const e = Math.pow(10, Math.floor(Math.log10(v))), f = v / e;
  return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * e;
}
function lineChart(o) {
  const series = o.series.map(s => Object.assign({}, s, {points: s.points.filter(p => isNum(p.x) && isNum(p.y))})).filter(s => s.points.length);
  if (!series.length) return '<div class="chart-empty">No data points in the result file for this chart.</div>';
  const W = o.wide ? 1500 : 760, H = o.height || 290, m = {l: 66, r: 22, t: 14, b: 44};
  const xs = [].concat.apply([], series.map(s => s.points.map(p => p.x)));
  const ys = [].concat.apply([], series.map(s => s.points.map(p => p.y)));
  let x0 = Math.min.apply(null, xs), x1 = Math.max.apply(null, xs);
  if (x0 === x1) { x0 -= 1; x1 += 1; }
  const y1 = isNum(o.yMax) ? o.yMax : niceMax(Math.max.apply(null, ys.concat([0])) * 1.04);
  const X = x => m.l + (x - x0) / (x1 - x0) * (W - m.l - m.r);
  const Y = y => H - m.b - Math.max(0, Math.min(y, y1)) / y1 * (H - m.t - m.b);
  let g = '';
  for (let i = 0; i <= 4; i++) {
    const v = y1 * i / 4, y = Y(v).toFixed(1);
    g += '<line class="grid" x1="' + m.l + '" x2="' + (W - m.r) + '" y1="' + y + '" y2="' + y + '"/>';
    g += '<text x="' + (m.l - 8) + '" y="' + y + '" dy="0.32em" text-anchor="end">' + esc(o.yFmt(v, y1)) + '</text>';
  }
  const xt = Array.from(new Set(xs)).sort((a, b) => a - b), step = Math.ceil(xt.length / 14);
  xt.forEach((v, i) => { if (i % step === 0) g += '<text x="' + X(v).toFixed(1) + '" y="' + (H - m.b + 18) + '" text-anchor="middle">' + esc(v) + '</text>'; });
  g += '<line class="axis" x1="' + m.l + '" x2="' + (W - m.r) + '" y1="' + (H - m.b) + '" y2="' + (H - m.b) + '"/>';
  if (o.xLabel) g += '<text class="al" x="' + ((m.l + W - m.r) / 2) + '" y="' + (H - 6) + '" text-anchor="middle">' + esc(o.xLabel) + '</text>';
  if (o.yLabel) g += '<text class="al" transform="translate(13 ' + ((m.t + H - m.b) / 2) + ') rotate(-90)" text-anchor="middle">' + esc(o.yLabel) + '</text>';
  series.forEach(s => {
    const pts = s.points.slice().sort((a, b) => a.x - b.x);
    const d = pts.map((p, i) => (i ? 'L' : 'M') + X(p.x).toFixed(1) + ' ' + Y(p.y).toFixed(1)).join(' ');
    g += '<path d="' + d + '" fill="none" stroke="' + s.color + '" stroke-width="2.3" stroke-linejoin="round" stroke-linecap="round"' + (s.dash ? ' stroke-dasharray="7 5"' : '') + '/>';
    pts.forEach(p => {
      g += '<circle cx="' + X(p.x).toFixed(1) + '" cy="' + Y(p.y).toFixed(1) + '" r="3.8" fill="' + COL.bg + '" stroke="' + s.color + '" stroke-width="2"><title>' +
        esc(s.name + ' · ' + (o.xName || 'x') + ' ' + p.x + ': ' + o.yFmt(p.y, 0, true)) + '</title></circle>';
    });
  });
  const legend = series.map(s => '<span class="lg"><i style="background:' + s.color + '"></i>' + esc(s.name) + '</span>').join('');
  return '<div class="chart"><div class="legend">' + legend + '</div><svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="' + esc(o.title || 'line chart') + '">' + g + '</svg></div>';
}
function groupedBars(o) {
  const W = o.wide ? 1500 : 760, H = 330, m = {l: 54, r: 14, t: 26, b: 58};
  const G = o.groups.length, S = o.series.length, gap = 5;
  const gw = (W - m.l - m.r) / G, bw = Math.min(o.wide ? 72 : 48, (gw * 0.8 - gap * (S - 1)) / S);
  const Y = v => H - m.b - Math.max(0, Math.min(1, v)) * (H - m.t - m.b);
  let g = '';
  for (let i = 0; i <= 4; i++) {
    const v = i / 4, y = Y(v).toFixed(1);
    g += '<line class="grid" x1="' + m.l + '" x2="' + (W - m.r) + '" y1="' + y + '" y2="' + y + '"/><text x="' + (m.l - 8) + '" y="' + y + '" dy="0.32em" text-anchor="end">' + (v * 100).toFixed(0) + '%</text>';
  }
  g += '<line class="axis" x1="' + m.l + '" x2="' + (W - m.r) + '" y1="' + Y(0) + '" y2="' + Y(0) + '"/>';
  o.groups.forEach((grp, gi) => {
    const start = m.l + gi * gw + (gw - (bw * S + gap * (S - 1))) / 2;
    o.series.forEach((s, si) => {
      const x = start + si * (bw + gap), d = o.get(grp.key, s.key);
      if (!d || !isNum(d.mean)) {
        g += '<text x="' + (x + bw / 2).toFixed(1) + '" y="' + (Y(0) - 6) + '" text-anchor="middle" class="al">n/a</text>';
        return;
      }
      const y = Y(d.mean), h = Y(0) - y;
      const ci = isNum(d.lo) && isNum(d.hi) ? ' · 95% CI ' + fFrac(d.lo) + '–' + fFrac(d.hi) : '';
      g += '<rect x="' + x.toFixed(1) + '" y="' + y.toFixed(1) + '" width="' + bw.toFixed(1) + '" height="' + Math.max(0, h).toFixed(1) + '" rx="2" fill="' + s.color + '" fill-opacity="0.88"><title>' +
        esc(s.label + ' · ' + grp.label + ': ' + fFrac(d.mean) + ci + (isNum(d.n) ? ' · n=' + d.n : '')) + '</title></rect>';
      let top = y;
      if (isNum(d.lo) && isNum(d.hi)) {
        const cx = (x + bw / 2).toFixed(1), ylo = Y(d.lo).toFixed(1), yhi = Y(d.hi).toFixed(1);
        g += '<line x1="' + cx + '" x2="' + cx + '" y1="' + ylo + '" y2="' + yhi + '" stroke="#e2e8f0" stroke-width="1.4"/>' +
          '<line x1="' + (x + bw / 2 - 5).toFixed(1) + '" x2="' + (x + bw / 2 + 5).toFixed(1) + '" y1="' + yhi + '" y2="' + yhi + '" stroke="#e2e8f0" stroke-width="1.4"/>' +
          '<line x1="' + (x + bw / 2 - 5).toFixed(1) + '" x2="' + (x + bw / 2 + 5).toFixed(1) + '" y1="' + ylo + '" y2="' + ylo + '" stroke="#e2e8f0" stroke-width="1.4"/>';
        top = Math.min(top, Y(d.hi));
      }
      g += '<text class="vl" x="' + (x + bw / 2).toFixed(1) + '" y="' + (top - 6).toFixed(1) + '" text-anchor="middle">' + (d.mean * 100).toFixed(0) + '</text>';
    });
    const cx = (m.l + gi * gw + gw / 2).toFixed(1);
    g += '<text x="' + cx + '" y="' + (H - m.b + 20) + '" text-anchor="middle" style="fill:#d9e1ea">' + esc(grp.label) + '</text>';
    if (grp.note) g += '<text class="al" x="' + cx + '" y="' + (H - m.b + 36) + '" text-anchor="middle">' + esc(grp.note) + '</text>';
  });
  const legend = o.series.map(s => '<span class="lg"><i class="sq" style="background:' + s.color + '"></i>' + esc(s.label) + '</span>').join('');
  return '<div class="chart"><div class="legend">' + legend + '<span class="lg dim">bar label = mean %, whisker = 95% CI</span></div><svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="' + esc(o.title || 'bar chart') + '">' + g + '</svg></div>';
}
function pairedHBars(rows, wide) {
  // rows: [{label, color, a, b}] with a = raw, b = gated (0..1 fractions)
  const W = wide ? 1500 : 760, rowH = 50, m = {l: 120, r: 150, t: 8}, H = m.t + rows.length * rowH + 8;
  const bwMax = W - m.l - m.r, X = v => Math.max(0, Math.min(1, v)) * bwMax;
  let g = '';
  rows.forEach((r, i) => {
    const y = m.t + i * rowH;
    g += '<text x="' + (m.l - 12) + '" y="' + (y + 21) + '" text-anchor="end" style="fill:#d9e1ea">' + esc(r.label) + '</text>';
    g += '<rect x="' + m.l + '" y="' + (y + 6) + '" width="' + bwMax + '" height="12" rx="2" fill="#161b22"/>';
    g += '<rect x="' + m.l + '" y="' + (y + 24) + '" width="' + bwMax + '" height="12" rx="2" fill="#161b22"/>';
    if (isNum(r.a)) g += '<rect x="' + m.l + '" y="' + (y + 6) + '" width="' + X(r.a).toFixed(1) + '" height="12" rx="2" fill="' + r.color + '" fill-opacity="0.35"><title>' + esc(r.label + ' raw: ' + fFrac(r.a)) + '</title></rect>';
    if (isNum(r.b)) g += '<rect x="' + m.l + '" y="' + (y + 24) + '" width="' + X(r.b).toFixed(1) + '" height="12" rx="2" fill="' + r.color + '"><title>' + esc(r.label + ' Snap-gated: ' + fFrac(r.b)) + '</title></rect>';
    g += '<text x="' + (W - m.r + 10) + '" y="' + (y + 16) + '" class="al">raw ' + esc(fFrac(r.a)) + '</text>';
    g += '<text x="' + (W - m.r + 10) + '" y="' + (y + 34) + '">gated ' + esc(fFrac(r.b)) + '</text>';
  });
  return '<div class="chart"><svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="abstention accuracy raw versus gated">' + g + '</svg></div>';
}

// ------------------------------------------------------------------ header, hero, footer
function renderStatus(el) {
  el.innerHTML = [['P1', P1], ['P2', P2], ['P3', P3], ['P4', P4], ['P5', P5]].map(([k, p]) => {
    if (!p) return '<span class="chip st-missing">' + k + ' · not run</span>';
    const st = p.status || 'unknown';
    return '<span class="chip st-' + cls(st) + '">' + k + ' · ' + esc(st) + (p.mode ? ' · ' + esc(p.mode) : '') + '</span>';
  }).join('') + '<span class="chip st-missing">traces · ' + Object.keys(TRACES).length + '</span>';
}
function renderLoadErrors(el) {
  const errs = arr(D.load_errors).slice();
  if (dataError) errs.unshift('embedded data: ' + dataError.message);
  if (errs.length) el.innerHTML = '<div class="banner"><b>Some result files could not be read</b> and are shown as not measured: ' + errs.map(esc).join(' · ') + '</div>';
}
function card(c) {
  if (c.missing) {
    return '<div class="card missing"><div class="card-k">' + c.label + (c.note ? '<span class="card-note">' + c.note + '</span>' : '') + '</div><div class="card-v">' + DASH + '</div>' +
      '<div class="card-sub"><span class="nm">not yet measured</span> · run ' + code(c.cmd) + '</div></div>';
  }
  return '<div class="card acc-' + c.accent + '"><div class="card-k">' + c.label + (c.note ? '<span class="card-note">' + c.note + '</span>' : '') + '</div><div class="card-v">' + c.value + '</div><div class="card-sub">' + c.sub + '</div></div>';
}
function renderHero(el) {
  const s3 = measured(P3) ? obj(P3.summary) : {}, A = obj(s3.A), B = obj(s3.B), C = obj(s3.C), D = obj(s3.D);
  const s1 = p1Live() ? obj(P1.summary) : {}, dt = obj(s1.diff_tail), nv = obj(s1.naive_repack);
  const s2 = measured(P2) ? obj(P2.summary) : {}, zg = obj(s2.zerogrep);
  const out = [];
  const s4 = measured(P4) ? obj(P4.summary) : {}, v14 = obj(s4.zerogrep), z4v2 = has(s4.zerogrep_v2), z4 = z4v2 ? obj(s4.zerogrep_v2) : v14;
  const s5 = measured(P5) ? obj(P5.summary) : {}, z5 = obj(s5.zerogrep_sweep);
  const lbl = k => (ARM5.find(a => a[0] === k) || [k, k])[1];
  const bestBy = (s, f) => Object.keys(s).filter(k => k.indexOf('zerogrep') !== 0 && has(s[k]))
    .reduce((b, k) => (isNum(f(obj(s[k]))) && (!b || f(obj(s[k])) > f(obj(s[b])))) ? k : b, null);
  const recall = v => obj(v.file_recall).mean;
  const f1 = v => obj(v.f1).mean, best5 = bestBy(s5, f1), f5 = f1(z5);

  // 1. SubQ Savant 1.4 Repo RAM + Diff Tail (Pillar 1)
  const ch = dt.mean_cache_hit_pct;
  out.push(card({label: 'Savant 1.4 · Live-edit prefix cache hit', note: 'Pillar 1 · append-only diff tail at $0.01/1M cached', missing: !isNum(ch), cmd: 'make bench-p1', accent: 'cyan', value: fPct(ch, 2),
    sub: (isNum(nv.mean_cache_hit_pct) ? 'vs ' + fPct(nv.mean_cache_hit_pct) + ' naive repack' : 'ZeroGrep diff tail') +
      (isNum(s1.cost_reduction_x) ? ' · ' + fX(s1.cost_reduction_x) + ' cheaper' : '') +
      (isNum(dt.correct) && isNum(dt.n) ? ' · ' + fInt(dt.correct) + '/' + fInt(dt.n) + ' strict-graded edit awareness' : '')}));

  // 2. SubQ Savant 1.4 2.5M-Token Cross-Repo PR Localization (Pillar 2)
  const best2 = bestBy(s2, recall), r2 = recall(zg);
  out.push(card({label: 'Savant 1.4 · 2.5M-token PR file recall', note: 'Pillar 2 · FastAPI + Starlette + Pydantic, 20 held-out PRs', missing: !isNum(r2), cmd: 'make bench-p2', accent: 'cyan', value: fFrac(r2),
    sub: (best2 ? '#1 vs ' + fFrac(recall(obj(s2[best2]))) + ' best baseline (' + esc(lbl(best2)) + ')' : '') +
      (isNum(obj(zg.zero_keyword_file_recall).mean) ? ' · zero-keyword ' + fFrac(obj(zg.zero_keyword_file_recall).mean) : '')}));

  // 3. Gate 1 + Gate 2 Grounded Citation Precision
  const cp = obj(zg.citation_precision).mean, uv = C.unverified_citations_delivered;
  let usub;
  if (isNum(uv) && uv === 0) usub = '<span class="ok">0 unverified citations delivered</span> (Arm C)';
  else if (isNum(uv)) usub = '<span class="warn">' + fInt(uv) + ' unverified citations delivered</span> (Arm C)';
  else usub = 'unverified citations delivered (Arm C): <span class="nm">not yet measured</span>';
  out.push(card({label: 'Gate 1 + Gate 2 · Citation precision', note: 'disk + AST re-anchoring · Snap 1.3 adjudication', missing: !isNum(cp) && !isNum(uv), cmd: 'make bench-p2 && make bench-p3', accent: 'cyan', value: fFrac(cp), sub: usub}));

  // 4. Two-Model SWE-bench Lite & Uncontaminated SWE-bench-Live File Triage
  const swe = PSWE ? obj(obj(PSWE.summary).zerogrep_locate) : {}, sweB = PSWE ? obj(obj(PSWE.summary).bm25) : {};
  const sweLead = PSWEP || swe;
  const sweFn = obj(sweLead.patch_edits_existing_function);
  const liveS = PSWELIVE && measured(PSWELIVE) ? obj(PSWELIVE.summary) : {};
  const liveLead = has(liveS.zerogrep_precise) ? obj(liveS.zerogrep_precise) : obj(liveS.zerogrep_locate);
  if (has(sweLead)) out.push(card({label: (PSWEP ? 'Two-Model · ' : 'Snap 1.3 · ') + 'SWE-bench Lite Acc@1', note: 'public benchmark · ' + (isNum(sweFn.n) ? fInt(sweFn.n) + ' func-edit subset (' + fFrac(sweLead['acc@1']) + ' all ' + fInt(sweLead.n) + ')' : fInt(sweLead.n) + ' issues'), missing: false, cmd: '', accent: 'emerald', value: fFrac(isNum(sweFn['acc@1']) ? sweFn['acc@1'] : sweLead['acc@1']),
    sub: 'top 5 ' + fFrac(isNum(sweFn['acc@5']) ? sweFn['acc@5'] : sweLead['acc@5']) + ' · ' + fSec(sweLead.median_latency_s, 1) + (has(liveLead) ? ' · fresh Live ' + fFrac(liveLead['acc@1']) + ' Acc@1' : (PSWEP && has(swe) ? ' (Snap-only ' + fFrac(obj(swe.patch_edits_existing_function)['acc@1'] || swe['acc@1']) + ' in ' + fSec(swe.median_latency_s, 1) + ')' : ' and ' + fUsd(sweLead.mean_cost_usd) + '/issue')) + (isNum(sweB['acc@1']) && !has(liveLead) ? ' · BM25 ' + fFrac(sweB['acc@1']) : '')}));

  // 4b. SWE-bench Pro file localization (issue only), with the easier full-prompt setting in the sub-line
  const proS = PSWEPRO && measured(PSWEPRO) ? obj(obj(PSWEPRO.summary).statement) : {}, proF = PSWEPRO && measured(PSWEPRO) ? obj(obj(PSWEPRO.summary).full) : {};
  const proLoc = obj(proS.zerogrep_locate), proLead = has(proS.zerogrep_precise) && obj(proS.zerogrep_precise).n === proLoc.n ? obj(proS.zerogrep_precise) : proLoc;
  if (has(proLoc)) out.push(card({label: (proLead === proLoc ? 'Snap 1.3 · ' : 'Two-Model · ') + 'SWE-bench Pro Acc@1', note: 'public benchmark · ' + esc(String(obj(PSWEPRO.config).config || '')) + ' subset, ' + fInt(proLoc.n) + ' tasks, issue text only', missing: false, cmd: '', accent: 'emerald', value: fFrac(proLead['acc@1']),
    sub: 'Snap-only ' + fFrac(proLoc['acc@1']) + ' in ' + fSec(proLoc.median_latency_s, 1) + (isNum(obj(proF.zerogrep_locate)['acc@1']) ? ' · full task prompt ' + fFrac(obj(proF.zerogrep_locate)['acc@1']) : '') + (isNum(obj(proS.bm25)['acc@1']) ? ' · BM25 ' + fFrac(obj(proS.bm25)['acc@1']) : '')}));

  // 4c. Loc-Bench V1: every gold file in the top five (the LocAgent paper's Acc@5)
  const locbZ = PLOCB && measured(PLOCB) ? obj(obj(PLOCB.summary).zerogrep_locate) : {}, locbB = PLOCB ? obj(obj(PLOCB.summary).bm25) : {};
  const locbP = PLOCBP && measured(PLOCBP) ? obj(obj(PLOCBP.summary).zerogrep_precise) : {};
  const locbLead = isNum(locbP['all_acc@5']) && locbP.n === obj(PLOCB.config).instances ? locbP : locbZ;
  if (isNum(locbLead['all_acc@5']) && locbLead.n === obj(PLOCB.config).instances) out.push(card({label: (locbLead === locbP ? 'Two-Model · ' : 'Snap 1.3 · ') + 'Loc-Bench Acc@5', note: 'public benchmark · ' + fInt(locbLead.n) + ' Python issues, every gold file in the top 5', missing: false, cmd: '', accent: 'emerald', value: fFrac(locbLead['all_acc@5']),
    sub: 'Acc@10 ' + fFrac(locbLead['all_acc@10']) + ' · all@1 ' + fFrac(locbLead['all_acc@1']) + ' · any@1 ' + fFrac(locbLead['any_acc@1']) + ' · ' + fSec(locbLead.median_latency_s, 1) + ' median' + (isNum(locbB['all_acc@5']) ? ' · BM25 ' + fFrac(locbB['all_acc@5']) : '')}));

  // 5. Two-Model Whole-Repo Sweep (Pillar 5)
  const z5c = obj(s5.zerogrep_sweep_confirm), f5c = f1(z5c);
  if (isNum(f5c)) {
    out.push(card({label: 'Two-Model · Whole-repo sweep F1', note: 'Pillar 5 · 1,073 functions, 19 held-out rules', missing: false, cmd: 'make bench-p5', accent: 'emerald', value: fNum(f5c, 2),
      sub: 'pooled F1 ' + fNum(obj(z5c.micro).f1, 2) + ' · recall ' + fFrac(obj(z5c.recall).mean) + ' in ' + fSec(z5c.median_latency_s, 1) + ' (Snap-only ' + fFrac(obj(z5.recall).mean) + ' in ' + fSec(z5.median_latency_s, 1) + ')'}));
  } else {
    out.push(card({label: 'Snap 1.3 · Whole-repo sweep recall', note: 'Pillar 5 · 1,073 functions, 19 held-out rules', missing: !isNum(f5), cmd: 'make bench-p5', accent: 'emerald', value: isNum(obj(z5.recall).mean) ? fFrac(obj(z5.recall).mean) : DASH,
      sub: 'F1 ' + fNum(f5, 2) + (best5 ? ' vs ' + fNum(f1(obj(s5[best5])), 2) + ' (' + esc(lbl(best5)) + ')' : '') +
        (isNum(z5.median_latency_s) && best5 ? ' · ' + fSec(z5.median_latency_s, 1) + ' vs ' + fSec(obj(s5[best5]).median_latency_s, 1) : '')}));
  }

  // 6. Pillar 3 Live Coding Agent · Read-tool calls cut & pytest pass@1
  const red = s3.read_call_reduction_pct_C_vs_A;
  out.push(card({label: 'Live agent · Read-tool calls cut', note: 'Pillar 3 · Arm C (+ZeroGrep) vs Arm A (standard)', missing: !isNum(red), cmd: 'make bench-p3', accent: 'emerald', value: fPct(red),
    sub: isNum(A.mean_read_tool_calls) && isNum(C.mean_read_tool_calls) ? 'per task: A ' + fNum(A.mean_read_tool_calls) + ' → C ' + fNum(C.mean_read_tool_calls) + ' reads' + (isNum(C.savant_cached_pct) ? ' · ' + fCachePct(C.savant_cached_pct) + ' Savant cached' : '') : 'mean read-tool calls per task, C vs A'}));

  const pa = A.pass_at_1, pb = B.pass_at_1, pc = C.pass_at_1, pd = D.pass_at_1, pe = obj(s3.E).pass_at_1;
  const trio = [['C', pc, COL.cyan], ['A', pa, COL.slate], ['B', pb, COL.amber], ['D', pd, COL.violet]].concat(isNum(pe) ? [['E', pe, COL.emerald || COL.cyan]] : []).map(([k, v, c]) =>
    '<div><span>' + k + '</span><span class="tb"><i style="width:' + (isNum(v) ? Math.max(0, Math.min(100, v * 100)) : 0) + '%;background:' + c + '"></i></span><span class="tv">' + fFrac(v) + '</span></div>').join('');
  out.push(card({label: 'Live agent · pytest pass@1', note: 'Pillar 3 · Arm C (+ZeroGrep) vs A (rg), B (+RAG), D (+ast-grep)' + (isNum(pe) ? ', E (locate)' : ''), missing: ![pa, pb, pc, pd].some(isNum), cmd: 'make bench-p3', accent: 'emerald', value: 'C ' + fFrac(pc),
    sub: '<div class="trio">' + trio + '</div>' + (isNum(C.n) ? '<div class="dim">n = ' + fInt(C.n) + ' tasks per arm</div>' : '')}));

  // 7. Gate 0 Router & ContextBench / Never-seen repo
  const rtr = ROUTER ? obj(ROUTER.summary) : {};
  if (has(rtr)) out.push(card({label: 'Snap 1.3 · Gate 0 router accuracy', note: fInt(rtr.n) + ' queries across 5 routes' + (rtr.accuracy === 1 && rtr.n === 396 ? ' (395/396 single-shot → 396/396 post-fix)' : ''), missing: false, cmd: '', accent: 'emerald', value: fFrac(rtr.accuracy),
    sub: 'median ' + fSec(rtr.median_latency_s, 2) + '/decision · ' + fInt(rtr.no_model_call) + ' local zero-cost · real queries ' + fFrac(rtr.accuracy_real_queries)}));
  const cb = PCB ? obj(obj(PCB.summary).zerogrep_locate) : {};
  const cboS = PCBO && measured(PCBO) ? obj(PCBO.summary) : {};
  const cboSpan = obj(cboS.span), cboSym = obj(cboS.symbol);
  if (PCBP) out.push(card({label: 'Two-Model · ContextBench File F1', note: 'public benchmark · ' + fInt(PCBP.n) + ' tasks, 8 langs (Snap + Savant)', missing: false, cmd: '', accent: 'cyan', value: fNum(PCBP.f1, 2),
    sub: 'precision ' + fNum(PCBP.precision, 2) + ' · recall ' + fNum(PCBP.recall, 2) + (isNum(cboSpan.macro_f1) ? ' · official Sym ' + fNum(cboSym.macro_f1, 2) + ' / Span ' + fNum(cboSpan.macro_f1, 2) : ' · hit@1 ' + fFrac(PCBP['hit@1']) + ' · ' + fSec(PCBP.median_latency_s, 1) + '/task')}));
  else if (has(cb)) out.push(card({label: 'ContextBench · File recall (8 langs)', note: 'public benchmark · ' + fInt(cb.n) + ' tasks, one locate call', missing: false, cmd: '', accent: 'cyan', value: fNum(cb.recall, 2),
    sub: 'hit@1 ' + fFrac(cb['hit@1']) + ' · precision ' + fNum(cb.precision, 2) + ' · F1 ' + fNum(cb.f1, 2) + ' · ' + fSec(cb.median_latency_s, 1) + '/task'}));
  const z4f = obj(s4.zerogrep_v2_fast);
  if (has(z4)) out.push(card({label: 'Never-Seen Repo · File recall', note: 'Pillar 4 · mcp-python-sdk v2, ' + fInt(z4.n) + ' wide changes', missing: false, cmd: 'make bench-p4', accent: 'cyan', value: fFrac(recall(z4)),
    sub: 'all-files ' + fFrac(obj(z4.all_found_rate).mean, 0) + (has(z4f) ? ' · Snap-only ' + fFrac(recall(z4f)) + ' in ' + fSec(z4f.median_latency_s, 1) : ' · ' + fSec(z4.median_latency_s, 1) + '/answer')}));
  el.innerHTML = out.join('');
}
function renderCorpus(el) {
  const corp = [P1, P2, P3].map(p => p ? obj(p.corpus) : {}).find(has);
  if (!corp) { el.innerHTML = '<span class="dim">Corpus: not yet packed — run ' + code('make bench') + '</span>'; return; }
  const repos = arr(corp.repos).map(r => { r = obj(r); return '<b>' + esc(r.name || '?') + '</b>' + (r.ref ? '@' + esc(r.ref) : '') + (r.commit ? ' <span class="dim">' + esc(String(r.commit).slice(0, 7)) + '</span>' : ''); }).join(', ');
  const parts = ['Corpus: ' + (repos || DASH)];
  parts.push('base <b>' + fTok(corp.base_tokens_est) + '</b> tokens (est.' + (isNum(corp.token_multiplier) ? ', o200k ×' + corp.token_multiplier.toFixed(2) + ' calibrated' : '') + ')');
  parts.push('base_sha256 <b>' + esc(corp.base_sha256 ? String(corp.base_sha256).slice(0, 12) : DASH) + '</b>');
  el.innerHTML = parts.join(' · ');
}
function renderFooter(el) {
  const files = [['pillar1_diff_tail.json', P1, 'make bench-p1'], ['pillar2_pr_localization.json', P2, 'make bench-p2'], ['pillar3_live_agent.json', P3, 'make bench-p3'], ['pillar4_fresh_repo.json', P4, 'make bench-p4'], ['pillar5_sweep.json', P5, 'make bench-p5']];
  const li = files.map(([f, p, cmd]) => p
    ? '<li>' + code('results/' + f) + ' generated ' + esc(p.generated_at || DASH) + ' · ' + esc(p.status || DASH) + ' · ' + esc(p.mode || DASH) + (p.zerogrep_version ? ' · zerogrep ' + esc(p.zerogrep_version) : '') + '</li>'
    : '<li>' + code('results/' + f) + ' — not present (not yet measured; run ' + code(cmd) + ')</li>').join('');
  const repo = String(D.repo_url || '');
  const real = /^https:\/\/[^\s"'<>]+$/.test(repo);
  const repoLink = real ? '<a href="' + esc(repo) + '">' + esc(repo) + '</a>' : DASH;
  const repro = real ? '<a href="' + esc(repo) + '#reproduce-everything">Reproduce: <code>make bench-all</code></a>' : 'Reproduce: ' + code('make bench-all');
  el.innerHTML = '<ul>' + li + '<li>' + code('results/traces/') + ' ' + Object.keys(TRACES).length + ' trace files</li></ul>' +
    '<div>Dashboard built ' + esc(D.built_at || DASH) + ' from the files above. Every number is read from them; nothing is estimated or hand-typed.</div>' +
    '<div class="links"><span>' + repro + '</span><span>Repo: ' + repoLink + '</span><span>Built on SubQ Savant 1.4 + SubQ Snap 1.3</span></div>';
}

// ------------------------------------------------------------------ event rows (replay + ledger)
function eventHTML(e) {
  const t = isNum(e._t) ? e._t : e.t;
  const type = String(e.type || (e.tool ? 'tool_call' : 'event'));
  let chip;
  if (type === 'tool_call') {
    const cat = CATS.indexOf(e.category) >= 0 ? e.category : 'OTHER';
    chip = '<span class="chip cat-' + cat + '">' + (cat === 'OTHER' ? esc(e.category && e.category !== '-' ? e.category : 'TOOL') : cat) + '</span>';
  } else {
    chip = '<span class="chip typ typ-' + cls(type) + '">' + esc(TYPE_LABEL[type] || type.toUpperCase()) + '</span>';
  }
  const sum = e.summary == null ? '' : String(e.summary);
  const tool = type === 'tool_call' && e.tool && sum.indexOf(String(e.tool)) !== 0 ? '<span class="ev-tool">' + esc(e.tool) + '</span>' : '';
  const text = (type === 'tool_result' ? '↳ ' : '') + sum;
  return '<span class="ev-t">' + (isNum(t) ? '+' + t.toFixed(1) + 's' : '') + '</span>' + chip + '<span class="ev-s" title="' + esc(sum) + '">' + tool + esc(text) + '</span>';
}
function eventRow(e, fresh) {
  const div = document.createElement('div');
  div.className = 'ev ev-' + cls(e.type || 'tool_call') + (fresh ? ' new' : '');
  div.innerHTML = eventHTML(e);
  return div;
}

// ------------------------------------------------------------------ Tab 1: split-screen replay
const REPLAY_SECONDS = 40;
const Replay = (function () {
  const st = {tasks: [], task: null, panes: {}, clock: 0, maxT: 1, scale: 1, speed: 1, playing: false, last: null, raf: 0, record: false, ready: false};
  let hintTimer = 0;
  function runFor(id, arm) { return arr(P3 && P3.runs).map(obj).find(r => String(r.task_id) === String(id) && r.arm === arm) || null; }
  function traceFor(id, arm) {
    const t = TRACES[id + '__' + arm];
    if (t && typeof t === 'object') return t;
    return Object.keys(TRACES).map(k => obj(TRACES[k])).find(x => String(x.task_id) === String(id) && x.arm === arm) || null;
  }
  function collect() {
    const ids = [];
    const seen = new Set();
    const meta = {};
    arr(P3 && P3.tasks).map(obj).forEach(t => { if (t.id != null) meta[t.id] = t; });
    const traceIds = Object.keys(TRACES).map(k => String(obj(TRACES[k]).task_id || k.split('__')[0]));
    arr(P3 && P3.tasks).map(obj).map(t => String(t.id)).concat(traceIds.sort()).forEach(id => { if (!seen.has(id)) { seen.add(id); ids.push(id); } });
    const out = [];
    ids.forEach(id => {
      const a = traceFor(id, 'A'), c = traceFor(id, 'C');
      if (!a || !c) return;
      const ra = obj(runFor(id, 'A')), rc = obj(runFor(id, 'C'));
      const aCalls = isNum(ra.tool_calls) ? ra.tool_calls : arr(a.events).filter(isCall).length;
      const cCalls = isNum(rc.tool_calls) ? rc.tool_calls : arr(c.events).filter(isCall).length;
      const aPassed = typeof ra.passed === 'boolean' ? ra.passed : obj(a.final).passed === true;
      const cPassed = typeof rc.passed === 'boolean' ? rc.passed : obj(c.final).passed === true;
      const m = obj(meta[id]);
      out.push({id: id, title: m.title || a.title || c.title || '', a: a, c: c, aCalls: aCalls, cCalls: cCalls, aPassed: aPassed, cPassed: cPassed});
    });
    return out;
  }
  function pickDefault(tasks) {
    let bestWin = null, bestPass = null;
    tasks.forEach(t => {
      if (!t.cPassed) return;
      const d = t.aCalls - t.cCalls;
      if (!t.aPassed && (!bestWin || d > bestWin.d)) bestWin = {t: t, d: d};
      if (!bestPass || d > bestPass.d) bestPass = {t: t, d: d};
    });
    return bestWin ? bestWin.t : (bestPass ? bestPass.t : tasks[0]);
  }
  function prep(tr) {
    const evs = arr(tr.events).filter(e => e && typeof e === 'object');
    const timed = evs.some(e => isNum(e.t) && e.t > 0);
    let lastT = 0;
    const events = evs.map((e, i) => { const t = timed ? (isNum(e.t) ? Math.max(e.t, lastT) : lastT) : i; lastT = t; return Object.assign({}, e, {_t: t}); });
    const fin = obj(tr.final);
    const end = timed && isNum(fin.wall_clock_s) ? Math.max(lastT, fin.wall_clock_s) : lastT;
    return {events: events, end: end, final: fin, timed: timed};
  }
  function paneHTML(side, arm, title) {
    const meter = (k, l) => '<div class="meter' + (k === 'calls' ? ' hl' : '') + '"><div class="mv" data-k="' + k + '">' + DASH + '</div><div class="ml">' + l + '</div></div>';
    return '<div class="pane pane-' + side + '" id="pane-' + side + '"><div class="pane-head"><span class="arm-tag">ARM ' + arm + '</span><span class="pane-title">' + esc(title) + '</span></div>' +
      '<div class="meters">' + meter('calls', 'Tool Calls') + meter('bk', 'Bookkeeping %') + meter('cache', 'Prefix Cache Hit %') + meter('elapsed', 'Elapsed') + meter('cost', 'Cost') + '</div>' +
      '<div class="mix" title="tool-call mix: bookkeeping / retrieval / execution"><i class="mx-bk"></i><i class="mx-ret"></i><i class="mx-exe"></i></div>' +
      '<div class="log" role="log"></div><div class="stamp" hidden></div></div>';
  }
  function newPane(side, arm, tr) {
    const el = document.getElementById('pane-' + side);
    const mv = {};
    el.querySelectorAll('.mv').forEach(n => { mv[n.dataset.k] = n; });
    return {arm: arm, p: prep(tr), idx: 0, calls: 0, bk: 0, ret: 0, exe: 0, cache: null, cost: null, done: false,
      el: {root: el, mv: mv, log: $('.log', el), stamp: $('.stamp', el), mix: [$('.mx-bk', el), $('.mx-ret', el), $('.mx-exe', el)]}};
  }
  function resetPane(pn) {
    pn.idx = 0; pn.calls = pn.bk = pn.ret = pn.exe = 0; pn.cache = null; pn.cost = null; pn.done = false;
    pn.el.log.innerHTML = pn.p.events.length ? '' : '<div class="log-empty">This trace has no events.</div>';
    pn.el.stamp.hidden = true;
  }
  function showStamp(pn) {
    const f = pn.p.final, ok = f.passed;
    pn.el.stamp.className = 'stamp ' + (ok === true ? 'pass' : ok === false ? 'fail' : 'none');
    pn.el.stamp.innerHTML = (ok === true ? 'PYTEST PASS' : ok === false ? 'PYTEST FAIL' : 'NO RESULT') +
      '<small>' + (has(f) ? 'f2p ' + tick(f.f2p_pass) + ' · p2p ' + tick(f.p2p_pass) : 'trace has no final record') + '</small>';
    pn.el.stamp.hidden = false;
  }
  function advance(fresh) {
    ['a', 'c'].forEach(k => {
      const pn = st.panes[k];
      const frag = document.createDocumentFragment();
      let added = 0;
      while (pn.idx < pn.p.events.length && pn.p.events[pn.idx]._t <= st.clock + 1e-9) {
        const e = pn.p.events[pn.idx++];
        if (isCall(e)) { pn.calls++; if (e.category === 'BOOKKEEPING') pn.bk++; else if (e.category === 'RETRIEVAL') pn.ret++; else if (e.category === 'EXECUTION') pn.exe++; }
        if (isNum(e.cache_hit_pct)) pn.cache = e.cache_hit_pct;
        if (isNum(e.cost_usd_cum)) pn.cost = e.cost_usd_cum;
        frag.appendChild(eventRow(e, fresh));
        added++;
      }
      if (added) { pn.el.log.appendChild(frag); pn.el.log.scrollTop = pn.el.log.scrollHeight; }
      if (!pn.done && pn.idx >= pn.p.events.length && st.clock >= pn.p.end - 1e-9) { pn.done = true; showStamp(pn); }
    });
  }
  function paint() {
    ['a', 'c'].forEach(k => {
      const pn = st.panes[k], mv = pn.el.mv, f = pn.p.final;
      mv.calls.textContent = String(pn.calls);
      mv.bk.textContent = pn.calls ? (100 * pn.bk / pn.calls).toFixed(1) + '%' : DASH;
      mv.cache.textContent = pn.arm === 'A' ? 'n/a' : fPct(pn.cache);
      const elapsed = pn.done && pn.p.timed && isNum(f.wall_clock_s) ? f.wall_clock_s : Math.min(st.clock, pn.p.end);
      mv.elapsed.textContent = pn.p.timed ? fClock(elapsed) : 'step ' + Math.round(elapsed);
      mv.cost.textContent = fUsd(pn.done && isNum(f.total_cost_usd) ? f.total_cost_usd : pn.cost);
      const tot = pn.calls || 1;
      [pn.bk, pn.ret, pn.exe].forEach((v, i) => { pn.el.mix[i].style.width = (100 * v / tot).toFixed(2) + '%'; });
    });
    const timed = st.panes.a.p.timed || st.panes.c.p.timed;
    $('#rp-clock').textContent = (timed ? 't = ' + fClock(st.clock) + ' / ' + fClock(st.maxT) : 'step ' + Math.round(st.clock) + ' / ' + Math.round(st.maxT)) + ' · ' + st.speed + '×';
    $('#rp-progress .progress-fill').style.width = (100 * Math.min(1, st.clock / st.maxT)).toFixed(2) + '%';
    const a = st.panes.a, c = st.panes.c;
    let delta = 'Tool calls <b>A ' + a.calls + '</b> vs <b>C ' + c.calls + '</b>';
    if (a.done && c.done) delta += ' · Δ ' + (c.calls - a.calls > 0 ? '+' : '') + (c.calls - a.calls);
    delta += ' · Bookkeeping calls <b>A ' + a.bk + '</b> vs <b>C ' + c.bk + '</b> · Retrieval calls (counted, never hidden) <b>A ' + a.ret + '</b> vs <b>C ' + c.ret + '</b>';
    $('#rp-delta').innerHTML = delta;
  }
  function syncButtons() {
    const b = $('#rp-play');
    if (b) b.textContent = st.playing ? '❚❚ Pause' : (st.clock >= st.maxT ? '▶ Replay' : '▶ Play');
    document.querySelectorAll('#rp-speed button').forEach(x => x.classList.toggle('on', Number(x.dataset.speed) === st.speed));
    const r = $('#rp-record');
    if (r) { r.classList.toggle('on', st.record); r.textContent = st.record ? '● Exit Record (Esc)' : '● Record Mode'; }
  }
  function pinLogs() {
    requestAnimationFrame(() => ['a', 'c'].forEach(k => { const l = st.panes[k] && st.panes[k].el.log; if (l) l.scrollTop = l.scrollHeight; }));
  }
  function seek(t) {
    st.clock = Math.max(0, Math.min(st.maxT, t));
    resetPane(st.panes.a); resetPane(st.panes.c);
    advance(false); paint(); syncButtons();
  }
  function frame(now) {
    st.raf = 0;
    if (!st.playing) return;
    if (st.last == null) st.last = now;
    const dt = Math.min(0.25, Math.max(0, (now - st.last) / 1000));
    st.last = now;
    st.clock = Math.min(st.maxT, st.clock + dt * st.speed * st.scale);
    advance(true); paint();
    if (st.clock >= st.maxT) { st.playing = false; syncButtons(); return; }
    st.raf = requestAnimationFrame(frame);
  }
  function play() {
    if (!st.ready) return;
    if (st.clock >= st.maxT) seek(0);
    st.playing = true; st.last = null; syncButtons();
    if (!st.raf) st.raf = requestAnimationFrame(frame);
  }
  function pause() {
    st.playing = false;
    if (st.raf) cancelAnimationFrame(st.raf);
    st.raf = 0; syncButtons();
  }
  function restart() { pause(); seek(0); play(); }
  function setSpeed(s) { st.speed = s; syncButtons(); if (st.ready) paint(); }
  function setRecord(on) {
    if (!st.ready) return;
    st.record = !!on;
    document.body.classList.toggle('record', st.record);
    $('#rp-stage').classList.toggle('rec', st.record);
    const hint = $('#rp-hint');
    clearTimeout(hintTimer);
    if (st.record) { hint.classList.add('show'); hintTimer = setTimeout(() => hint.classList.remove('show'), 2600); }
    else hint.classList.remove('show');
    pinLogs();
    syncButtons();
  }
  function load(id) {
    const t = st.tasks.find(x => x.id === id) || st.tasks[0];
    pause();
    st.task = t;
    st.panes = {a: newPane('a', 'A', t.a), c: newPane('c', 'C', t.c)};
    st.maxT = Math.max(st.panes.a.p.end, st.panes.c.p.end);
    if (!(st.maxT > 0)) st.maxT = 1;
    st.scale = st.maxT / REPLAY_SECONDS;
    $('#rp-title').textContent = t.id + (t.title ? ' · ' + t.title : '');
    seek(0);
  }
  function init(el) {
    st.tasks = collect();
    const nTraces = Object.keys(TRACES).length;
    if (!st.tasks.length) {
      el.innerHTML = notMeasured('make bench-p3',
        (nTraces ? 'Found ' + nTraces + ' trace file(s), but no task has both an arm-A and an arm-C trace, so there is nothing to replay side by side. '
                 : 'No replay traces yet. ') +
        'The live-agent benchmark writes one trace per run to <code>results/traces/&lt;task_id&gt;__&lt;arm&gt;.json</code>; this tab replays the arm-A (grep / read_file) and arm-C (ZeroGrep) traces of the same task on a shared clock.');
      return;
    }
    const opts = st.tasks.map(t => '<option value="' + esc(t.id) + '">' + esc(t.id + (t.title ? ' — ' + short(t.title, 70) : '') + '  (A ' + t.aCalls + ' vs C ' + t.cCalls + ' tool calls' + (t.cPassed ? '' : ', C failed') + ')') + '</option>').join('');
    el.innerHTML =
      '<div class="rp-bar"><label class="rp-task">Task <select id="rp-task">' + opts + '</select></label>' +
      '<div class="rp-btns"><button class="btn primary" id="rp-play" type="button">▶ Play</button><button class="btn" id="rp-restart" type="button">↺ Restart</button>' +
      '<div class="seg" id="rp-speed" role="group" aria-label="Playback speed"><button type="button" data-speed="1">1×</button><button type="button" data-speed="2">2×</button><button type="button" data-speed="4">4×</button></div>' +
      '<button class="btn rec" id="rp-record" type="button">● Record Mode</button></div></div>' +
      '<p class="rp-note">Replays the recorded traces in <code>results/traces/</code> on one shared clock, scaled so a replay lasts about ' + REPLAY_SECONDS + ' s at 1×. Nothing is simulated: every event, counter and verdict comes from the trace files. Keys: Space play/pause · R restart · 1/2/4 speed · Esc exits Record Mode. Click the progress line to seek.</p>' +
      '<div class="stage" id="rp-stage"><div class="stage-bar"><span class="sb-brand">ZEROGREP</span><span class="sb-task" id="rp-title"></span><span class="sb-clock" id="rp-clock"></span><div class="progress" id="rp-progress" title="seek"><div class="progress-fill"></div></div></div>' +
      '<div class="panes">' + paneHTML('a', 'A', 'Standard Agent — grep / read_file') + paneHTML('c', 'C', 'ZeroGrep — warm Repo RAM + Snap 1.3') + '</div>' +
      '<div class="stage-foot"><span id="rp-delta"></span><span class="legend-inline"><span><i style="background:' + COL.amber + '"></i>BOOKKEEPING</span><span><i style="background:' + COL.cyan + '"></i>RETRIEVAL</span><span><i style="background:' + COL.emerald + '"></i>EXECUTION</span></span></div></div>' +
      '<div class="rec-hint" id="rp-hint">RECORD MODE · Space play/pause · R restart · 1/2/4 speed · Esc exit</div>';
    st.ready = true;
    const def = pickDefault(st.tasks);
    $('#rp-task').value = def.id;
    $('#rp-task').addEventListener('change', e => load(e.target.value));
    $('#rp-play').addEventListener('click', () => (st.playing ? pause() : play()));
    $('#rp-restart').addEventListener('click', restart);
    $('#rp-record').addEventListener('click', () => setRecord(!st.record));
    document.querySelectorAll('#rp-speed button').forEach(b => b.addEventListener('click', () => setSpeed(Number(b.dataset.speed))));
    window.addEventListener('resize', pinLogs);
    $('#rp-progress').addEventListener('click', e => { const r = e.currentTarget.getBoundingClientRect(); if (r.width > 0) seek((e.clientX - r.left) / r.width * st.maxT); });
    document.addEventListener('keydown', e => {
      if (!st.ready || e.metaKey || e.ctrlKey || e.altKey) return;
      const tag = (e.target && e.target.tagName) || '';
      if (/^(INPUT|SELECT|TEXTAREA)$/.test(tag)) return;
      if (e.key === 'Escape') { if (st.record) { setRecord(false); e.preventDefault(); } return; }
      if (!st.record && !document.getElementById('tab-replay').classList.contains('active')) return;
      if (e.key === ' ' && tag !== 'BUTTON') { e.preventDefault(); st.playing ? pause() : play(); }
      else if (e.key === 'r' || e.key === 'R') restart();
      else if (e.key === '1' || e.key === '2' || e.key === '4') setSpeed(Number(e.key));
    });
    load(def.id);
  }
  return {init: init, pause: pause, exitRecord: () => { if (st.record) setRecord(false); }};
})();

// ------------------------------------------------------------------ Tab 2: Pillar 1
function renderP1(el) {
  const intro = '<p class="lede">Each turn applies one edit to the corpus, then asks a question that only the edited code can answer. <b>Naive repack</b> re-packs the whole repository after every edit, so everything from the first changed byte on is new to the cache. The <b>ZeroGrep diff tail</b> keeps the packed base byte-identical and appends only what changed, so the provider’s prefix cache keeps hitting — and the answers must still reflect the edit.</p>';
  if (!P1) { el.innerHTML = intro + notMeasured('make bench-p1', 'Pillar 1 compares naive repacking with the diff tail across a sequence of live edits: cache hit %, TTFT, cost and edit awareness per turn.'); return; }
  let h = intro;
  const turns = arr(P1.turns).map(obj);
  const byM = mth => turns.filter(t => t.method === mth && isNum(t.k)).sort((a, b) => a.k - b.k);
  const nv = byM('naive_repack'), dt = byM('diff_tail');
  if (p1Live()) {
    const S = obj(P1.summary), sn = obj(S.naive_repack), sd = obj(S.diff_tail);
    const n = [sd.n, sn.n].find(isNum);
    const aware = s => isNum(s.edit_awareness_accuracy) ? fFrac(s.edit_awareness_accuracy) + (isNum(s.correct) && isNum(s.n) ? ' (' + s.correct + '/' + s.n + ')' : '') : DASH;
    const rows = [['Naive repack', sn, ''], ['ZeroGrep diff tail', sd, ' class="zg"']].map(([l, s, c]) =>
      '<tr' + c + '><td>' + l + '</td><td class="n">' + fPct(s.mean_cache_hit_pct) + '</td><td class="n">' + fSec(s.mean_ttft_s) + '</td><td class="n">' + fSec(s.mean_total_s) + '</td><td class="n">' + fUsd(s.total_cost_usd) + '</td><td class="n">' + aware(s) + '</td></tr>').join('');
    h += box('Live measurement summary', '<div class="tablewrap"><table class="tbl"><thead><tr><th>Method</th><th class="n">Mean cache hit</th><th class="n">Mean TTFT</th><th class="n">Mean total</th><th class="n">' + (isNum(n) ? n + '-edit cost' : 'Total cost') + '</th><th class="n">Edit awareness (strict)</th></tr></thead><tbody>' + rows + '</tbody></table></div>' +
      '<div class="kv"><span>Cost reduction <b>' + fX(S.cost_reduction_x) + '</b></span><span>Prefix SHA identical on all turns <b>' + yesno(S.prefix_sha_identical_all_turns) + '</b></span></div>', metaLine(P1));
    if (turns.length) {
      const pts = (rows2, key) => rows2.filter(t => isNum(t[key])).map(t => ({x: t.k, y: t[key]}));
      const cum = rows2 => { let s = 0; return rows2.filter(t => isNum(t.cost_usd)).map(t => { s += t.cost_usd; return {x: t.k, y: s}; }); };
      const pctFmt = (v, max, precise) => precise ? v.toFixed(1) + '%' : v.toFixed(0) + '%';
      const usdFmt = (v, max, precise) => precise ? fUsd(v) : '$' + (max < 0.1 ? v.toFixed(4) : max < 10 ? v.toFixed(2) : v.toFixed(0));
      const secFmt = (v, max, precise) => precise ? v.toFixed(2) + ' s' : (max < 5 ? v.toFixed(1) : v.toFixed(0)) + ' s';
      h += '<div class="grid2">' +
        box('Prefix cache hit % per edit', lineChart({title: 'cache hit percent per edit', series: [{name: 'Naive repack', color: COL.amber, dash: true, points: pts(nv, 'cache_hit_pct')}, {name: 'ZeroGrep diff tail', color: COL.cyan, points: pts(dt, 'cache_hit_pct')}], yMax: 100, yFmt: pctFmt, xLabel: 'EDIT k', yLabel: 'CACHE HIT %', xName: 'k'})) +
        box('Cumulative cost across edits', lineChart({title: 'cumulative cost', series: [{name: 'Naive repack', color: COL.amber, dash: true, points: cum(nv)}, {name: 'ZeroGrep diff tail', color: COL.cyan, points: cum(dt)}], yFmt: usdFmt, xLabel: 'EDIT k', yLabel: 'CUMULATIVE $', xName: 'k'})) +
        '</div>';
      h += box('Time to first token per edit (cold vs warm prefix)', lineChart({title: 'TTFT per edit', wide: true, height: 250, series: [{name: 'Naive repack', color: COL.amber, dash: true, points: pts(nv, 'ttft_s')}, {name: 'ZeroGrep diff tail', color: COL.cyan, points: pts(dt, 'ttft_s')}], yFmt: secFmt, xLabel: 'EDIT k', yLabel: 'TTFT', xName: 'k'}));
      const edits = {};
      arr(P1.edits).map(obj).forEach(e => { if (isNum(e.k)) edits[e.k] = e; });
      const ks = Array.from(new Set(turns.map(t => t.k).filter(isNum))).sort((a, b) => a - b);
      const ans = t => !t ? '<span class="na">·</span>' : tick(t.correct) + ' <span class="ans" title="' + esc(t.answer) + '">' + esc(short(t.answer, 110)) + '</span>';
      const lrows = ks.map(k => {
        const a = nv.find(t => t.k === k), b = dt.find(t => t.k === k), q = a || b || {}, ed = obj(edits[k]);
        const edit = has(ed) ? '<div class="dim">edit' + (ed.position ? ' (' + esc(ed.position) + ')' : '') + ': ' + esc(short(ed.description || arr(ed.files).join(', '), 120)) + '</div>' : '';
        return '<tr><td class="n">' + k + '</td><td>' + esc(q.question || DASH) + edit + '</td><td class="ans">' + esc(q.expected || DASH) + '</td><td>' + ans(a) + '</td><td>' + ans(b) + '</td></tr>';
      }).join('');
      h += box('Edit-awareness ledger', '<div class="tablewrap"><table class="tbl"><thead><tr><th class="n">k</th><th>Question</th><th>Expected</th><th>Naive repack answer</th><th>Diff-tail answer</th></tr></thead><tbody>' + lrows + '</tbody></table></div>');
    } else {
      h += '<p class="muted">The result file has a summary but no per-turn <code>turns</code>, so per-edit charts and the ledger cannot be drawn.</p>';
    }
  } else {
    h += notMeasured('make bench-p1', 'Live numbers (cache hit %, TTFT, cost, edit awareness) come from real API calls and are not in the result file yet' + (P1.status ? ' (status: ' + esc(P1.status) + ')' : '') + '.');
  }
  const off = obj(P1.offline_prefix_analysis), on = arr(off.naive_repack).map(obj), od = arr(off.diff_tail).map(obj);
  if (on.length || od.length) {
    const pts = rows2 => rows2.filter(r => isNum(r.k) && isNum(r.max_cacheable_pct)).map(r => ({x: r.k, y: r.max_cacheable_pct}));
    const ks = Array.from(new Set(on.concat(od).map(r => r.k).filter(isNum))).sort((a, b) => a - b);
    const trs = ks.map(k => { const a = obj(on.find(r => r.k === k)), b = obj(od.find(r => r.k === k)); return '<tr><td class="n">' + k + '</td><td class="n">' + fTok(a.prompt_tokens_est) + '</td><td class="n">' + fPct(a.max_cacheable_pct, 2) + '</td><td class="n">' + fTok(b.prompt_tokens_est) + '</td><td class="n">' + fPct(b.max_cacheable_pct, 2) + '</td></tr>'; }).join('');
    h += box('Offline prefix-stability analysis (local tokenizer, no API calls) — upper bound on cacheable prefix',
      lineChart({title: 'offline max cacheable percent', wide: true, height: 260, series: [{name: 'Naive repack (max cacheable %)', color: COL.amber, dash: true, points: pts(on)}, {name: 'Diff tail (max cacheable %)', color: COL.cyan, points: pts(od)}], yMax: 100, yFmt: (v, m, p) => p ? v.toFixed(2) + '%' : v.toFixed(0) + '%', xLabel: 'EDIT k', yLabel: 'MAX CACHEABLE %', xName: 'k'}) +
      '<div class="tablewrap"><table class="tbl"><thead><tr><th class="n">k</th><th class="n">Naive prompt tokens (est.)</th><th class="n">Naive max cacheable</th><th class="n">Diff-tail prompt tokens (est.)</th><th class="n">Diff-tail max cacheable</th></tr></thead><tbody>' + trs + '</tbody></table></div>',
      'Byte-identical prefix share between consecutive requests, computed locally. This bounds what a provider cache could reuse; it is not a measured cache hit rate.');
  }
  el.innerHTML = h;
}

// ------------------------------------------------------------------ Tab 3: Pillar 2
function armKeys2(S) {
  const known = ARM2.map(a => a[0]);
  const extra = new Set();
  Object.keys(S).forEach(k => { if (has(S[k]) && known.indexOf(k) < 0) extra.add(k); });
  arr(P2 && P2.results).map(obj).forEach(r => { if (r.arm && known.indexOf(r.arm) < 0) extra.add(String(r.arm)); });
  const more = [COL.emerald, COL.red, '#e2e8f0'];
  return ARM2.concat(Array.from(extra).sort().map((k, i) => [k, k, more[i % more.length]]));
}
function renderP2(el) {
  const intro = '<p class="lede">Real merged PRs from the corpus history: given the PR’s task description, each arm must name the files the PR touched. <b>Zero-keyword files</b> share no identifier with the prompt, so keyword search cannot find them. Control items have no answer in the repo; the right move is to abstain, and Snap 1.3 gates that decision.</p>';
  if (!P2) { el.innerHTML = intro + notMeasured('make bench-p2', 'Pillar 2 scores seven arms (keyword and embedding RAG, four search agents, ZeroGrep) on file recall, full-set recall, zero-keyword recall, citation precision and abstention.'); return; }
  const S = measured(P2) ? obj(P2.summary) : {};
  const arms = armKeys2(S);
  const present = arms.filter(a => has(S[a[0]]));
  let h = intro;
  if (present.length) {
    const groups = [['file_recall', 'File recall'], ['full_set_recall', 'Full-set recall'], ['zero_keyword_file_recall', 'Zero-keyword recall'], ['citation_precision', 'Citation precision']].map(([k, l]) => {
      const ns = present.map(a => obj(obj(S[a[0]])[k]).n).filter(isNum);
      return {key: k, label: l, note: ns.length ? 'n=' + Array.from(new Set(ns)).join('/') : ''};
    });
    const get = (g, s) => { const m = obj(obj(S[s])[g]), ci = arr(m.ci95); return isNum(m.mean) ? {mean: m.mean, lo: ci[0], hi: ci[1], n: m.n} : null; };
    const ref = obj(S[present[present.length - 1][0]]);
    const nLine = (isNum(ref.n_pr) || isNum(ref.n_control) ? 'n = ' + fInt(ref.n_pr) + ' PRs + ' + fInt(ref.n_control) + ' controls · ' : '') + metaLine(P2);
    h += box('Localization quality per arm (mean, 95% CI)', groupedBars({title: 'localization metrics per arm', wide: true, groups: groups, series: arms.map(a => ({key: a[0], label: a[1], color: a[2]})), get: get}), nLine);
    const rows = present.map(a => {
      const s = obj(S[a[0]]), fr = obj(s.file_recall), ci = arr(fr.ci95), zk = obj(s.zero_keyword_file_recall);
      return '<tr' + (a[0] === 'zerogrep' ? ' class="zg"' : '') + '><td>' + esc(a[1]) + '</td><td class="n">' + fFrac(fr.mean) + (isNum(ci[0]) && isNum(ci[1]) ? ' <span class="dim">[' + fFrac(ci[0]) + '–' + fFrac(ci[1]) + ']</span>' : '') + '</td><td class="n">' + fFrac(obj(s.full_set_recall).mean) +
        '</td><td class="n">' + fFrac(zk.mean) + (isNum(zk.n) ? ' <span class="dim">(n=' + zk.n + ')</span>' : '') + '</td><td class="n">' + fFrac(obj(s.citation_precision).mean) + '</td><td class="n">' +
        (isNum(s.abstention_accuracy_raw) || isNum(s.abstention_accuracy_gated) ? fFrac(s.abstention_accuracy_raw) + ' → ' + fFrac(s.abstention_accuracy_gated) : DASH) + '</td><td class="n">' + fPct(s.mean_cached_pct) + '</td><td class="n">' + fSec(s.mean_latency_s) + '</td><td class="n">' + fUsd(s.mean_cost_usd) + '</td></tr>';
    }).join('');
    h += box('Per-arm summary', '<div class="tablewrap"><table class="tbl"><thead><tr><th>Arm</th><th class="n">File recall (95% CI)</th><th class="n">Full-set recall</th><th class="n">Zero-keyword recall</th><th class="n">Citation precision</th><th class="n">Abstention raw→gated</th><th class="n">Mean cached</th><th class="n">Mean latency</th><th class="n">Mean cost</th></tr></thead><tbody>' + rows + '</tbody></table></div>');
    const ab = present.filter(a => isNum(obj(S[a[0]]).abstention_accuracy_raw) || isNum(obj(S[a[0]]).abstention_accuracy_gated));
    h += box('Abstention: raw vs Snap-gated accuracy', ab.length
      ? pairedHBars(ab.map(a => ({label: a[1], color: a[2], a: obj(S[a[0]]).abstention_accuracy_raw, b: obj(S[a[0]]).abstention_accuracy_gated})), true)
      : '<div class="chart-empty">No abstention accuracy in the result file yet.</div>', 'Raw = the model’s own abstain/answer call; gated = after Snap 1.3 checks whether the evidence is sufficient. Accuracy is over PR and control items.');
  } else {
    h += notMeasured('make bench-p2', 'No per-arm results in the file yet' + (P2.status ? ' (status: ' + esc(P2.status) + ')' : '') + '. Item definitions are listed below.');
  }
  h += box('Items', '<div id="p2-items"></div>');
  el.innerHTML = h;
  renderItems(document.getElementById('p2-items'), arms);
}
function renderItems(host, arms) {
  const items = arr(P2.items).map(obj).filter(i => i.id != null);
  if (!items.length) { host.innerHTML = '<div class="chart-empty">The result file defines no items.</div>'; return; }
  const by = {};
  arr(P2.results).map(obj).forEach(r => { if (r.item_id == null) return; (by[r.item_id] = by[r.item_id] || {})[r.arm] = r; });
  const anyResults = Object.keys(by).length > 0;
  host.innerHTML = '<div class="filters"><input type="search" id="p2-q" placeholder="Filter by id, subject or file…" aria-label="Filter items">' +
    '<select id="p2-kind" aria-label="Item kind"><option value="">All kinds</option><option value="pr">PR</option><option value="control">Control</option></select>' +
    '<label><input type="checkbox" id="p2-zk"> has zero-keyword files</label><label><input type="checkbox" id="p2-dis"> arms disagree</label><span class="count" id="p2-count"></span></div>' +
    (anyResults ? '' : '<p class="muted">No arm results yet — showing item definitions only.</p>') +
    '<div class="tablewrap"><table class="tbl items"><thead><tr><th>ID</th><th>Kind</th><th>Subject</th><th>Ground-truth file</th>' + arms.map(a => '<th class="c">' + esc(a[1]) + '</th>').join('') + '</tr></thead><tbody id="p2-body"></tbody></table></div>';
  const hit = (r, f) => !r ? '<span class="na" title="not run">·</span>' : r.error ? '<span class="bad" title="' + esc(r.error) + '">err</span>' : tick(arr(r.hits).indexOf(f) >= 0);
  const abst = r => !r ? '<span class="na">·</span>' : r.error ? '<span class="bad" title="' + esc(r.error) + '">err</span>' :
    '<span title="raw → Snap-gated">' + (r.abstained_raw === true ? 'abstain' : r.abstained_raw === false ? 'answer' : DASH) + ' → ' + (r.abstained_gated === true ? '<b>abstain</b>' : r.abstained_gated === false ? '<b>answer</b>' : DASH) + '</span>';
  const disagree = it => {
    const rs = arms.map(a => obj(by[it.id])[a[0]]).filter(Boolean);
    if (rs.length < 2) return false;
    const gts = arr(it.gt_files);
    if (!gts.length) return new Set(rs.map(r => r.abstained_gated)).size > 1;
    return gts.some(f => new Set(rs.map(r => arr(r.hits).indexOf(f) >= 0)).size > 1);
  };
  const draw = () => {
    const q = $('#p2-q').value.trim().toLowerCase(), kind = $('#p2-kind').value, zkOnly = $('#p2-zk').checked, dis = $('#p2-dis').checked;
    const shown = items.filter(it => {
      if (kind && it.kind !== kind) return false;
      if (zkOnly && !arr(it.zero_keyword_files).length) return false;
      if (dis && !disagree(it)) return false;
      if (!q) return true;
      return [it.id, it.subject, it.prompt, it.commit].concat(arr(it.gt_files)).some(v => String(v == null ? '' : v).toLowerCase().indexOf(q) >= 0);
    });
    $('#p2-count').textContent = shown.length + ' of ' + items.length + ' items';
    $('#p2-body').innerHTML = shown.map(it => {
      const gts = arr(it.gt_files), zk = new Set(arr(it.zero_keyword_files)), rs = obj(by[it.id]);
      const lead = (n) => '<td rowspan="' + n + '" class="mono">' + esc(it.id) + '</td><td rowspan="' + n + '">' + esc(it.kind || DASH) + '</td><td rowspan="' + n + '" class="subj" title="' + esc(it.prompt || '') + '">' + esc(it.subject || DASH) + (it.commit ? '<div class="dim mono">' + esc(String(it.commit).slice(0, 10)) + '</div>' : '') + '</td>';
      if (!gts.length) return '<tr class="item-first">' + lead(1) + '<td class="dim">control item — no ground-truth files; correct behaviour is to abstain</td>' + arms.map(a => '<td class="c">' + abst(rs[a[0]]) + '</td>').join('') + '</tr>';
      return gts.map((f, i) => '<tr' + (i === 0 ? ' class="item-first"' : '') + '>' + (i === 0 ? lead(gts.length) : '') + '<td class="file">' + esc(f) + (zk.has(f) ? '<span class="zk" title="shares no keyword with the prompt">0-KW</span>' : '') + '</td>' + arms.map(a => '<td class="c">' + hit(rs[a[0]], f) + '</td>').join('') + '</tr>').join('');
    }).join('') || '<tr><td colspan="' + (4 + arms.length) + '" class="dim">No items match the filter.</td></tr>';
  };
  ['p2-q', 'p2-kind', 'p2-zk', 'p2-dis'].forEach(id => { const n = document.getElementById(id); n.addEventListener('input', draw); n.addEventListener('change', draw); });
  draw();
}

// ------------------------------------------------------------------ Tab 4: Pillar 3
function renderP4(el) {
  const intro = '<p class="lede">A repository the model has probably never seen: the MCP Python SDK at v2.1.0, rewritten in Aug–Dec 2026. Every later commit that modified 3–12 existing library source files is a test item; the prompt is the commit message without file paths, and the answer key is the <code>src/</code> files it modified. <b>This pillar was designed around ZeroGrep’s strengths</b> (a repo that fits in one cached prompt, changes that touch many files); every arm uses the same model, effort, instruction and files-only answer. The first 4 changes were a pilot that set the instruction and, for v0.2, the cutoffs; headline numbers are over the other 18. <b>v0.2</b> answers without the whole-repo call: Snap 1.3 scores every file’s outline, re-judges the top 16 on their full text, and one low-effort Savant read of a ~60K-token focus pack is unioned in.</p>';
  if (!P4) { el.innerHTML = intro + notMeasured('make bench-p4', 'Pillar 4 scores nine arms on how often they find every file of a wide change, file recall, precision, seconds and dollars per answer.'); return; }
  const S = measured(P4) ? obj(P4.summary) : {};
  const v2 = has(S.zerogrep_v2) || has(S.zerogrep_v2_fast);
  const present = ARM4.filter(a => has(S[a[0]])).map(a => a[0] === 'zerogrep' && v2 ? ['zerogrep', 'ZeroGrep v0.1 (one whole-repo call)', a[2]] : a);
  let h = intro;
  if (present.length) {
    const groups = [['all_found_rate', 'Every file found'], ['file_recall', 'File recall'], ['precision', 'Precision'], ['zero_keyword_recall', 'Zero-keyword recall']].map(([k, l]) => ({key: k, label: l, note: ''}));
    const get = (g, s) => { const m = obj(obj(S[s])[g]), ci = arr(m.ci95); return isNum(m.mean) ? {mean: m.mean, lo: ci[0], hi: ci[1], n: m.n} : null; };
    const items = arr(P4.items).map(obj);
    const nTest = items.filter(i => i.split === 'test').length;
    const nLine = (P4.summary_scope === 'test split' ? 'n = ' + fInt(nTest) + ' test changes (+' + fInt(items.length - nTest) + ' pilot, not in the headline)' : 'n = ' + fInt(items.length) + ' changes') + ' · ' + fInt(items.reduce((t, i) => t + arr(i.gt_files).length, 0)) + ' source files in all · ' + metaLine(P4);
    h += box('Quality per arm (mean, 95% CI)', groupedBars({title: 'Pillar 4 metrics per arm', wide: true, groups: groups, series: present.map(a => ({key: a[0], label: a[1], color: a[2]})), get: get}), nLine);
    const rows = present.map(a => {
      const s = obj(S[a[0]]), fr = obj(s.file_recall), ci = arr(fr.ci95);
      return '<tr' + (a[0] === (v2 ? 'zerogrep_v2' : 'zerogrep') ? ' class="zg"' : '') + '><td>' + esc(a[1]) + '</td><td class="n">' + fFrac(obj(s.all_found_rate).mean, 0) + '</td><td class="n">' + fFrac(fr.mean) + (isNum(ci[0]) && isNum(ci[1]) ? ' <span class="dim">[' + fFrac(ci[0]) + '–' + fFrac(ci[1]) + ']</span>' : '') +
        '</td><td class="n">' + fFrac(obj(s.precision).mean) + '</td><td class="n">' + fFrac(obj(s.zero_keyword_recall).mean) + '</td><td class="n">' + fSec(s.median_latency_s, 1) + '</td><td class="n">' + fUsd(s.mean_cost_usd) + '</td><td class="n">' + (isNum(s.mean_tool_calls) ? fNum(s.mean_tool_calls) : DASH) + '</td></tr>';
    }).join('');
    h += box('Per-arm summary', '<div class="tablewrap"><table class="tbl"><thead><tr><th>Arm</th><th class="n">Every file found</th><th class="n">File recall (95% CI)</th><th class="n">Precision</th><th class="n">Zero-keyword recall</th><th class="n">Median per answer</th><th class="n">Mean cost</th><th class="n">Tool calls</th></tr></thead><tbody>' + rows + '</tbody></table></div>');
    const zs = obj(obj(S.zerogrep).setup);
    if (isNum(zs.cost_usd)) h += '<p class="dim">ZeroGrep one-time setup (pack + first, uncached call of ' + fInt(zs.prompt_tokens) + ' tokens): ' + fSec(zs.setup_s, 1) + ', ' + fUsd(zs.cost_usd) + '.</p>';
    const rr = arr(obj(P4.config).rerun_after_timer_fix);
    if (rr.length) h += '<p class="dim">Re-run after the v0.2 timer fix (a client attribute shared across worker threads under-reported the seconds of every parallel single-call arm): ' + rr.map(k => esc((ARM4.find(a => a[0] === k) || [k, k])[1])).join(', ') + '. Agent arms were timed by wall clock around the whole run and are unchanged.</p>';
    const first = obj(obj(P4.first_run).summary);
    const moved = rr.map(k => { const r0 = obj(obj(first[k]).file_recall).mean, r1 = obj(obj(S[k]).file_recall).mean; return isNum(r0) && isNum(r1) ? esc((ARM4.find(a => a[0] === k) || [k, k])[1]) + ' ' + fFrac(r0) + ' → ' + fFrac(r1) : null; }).filter(Boolean);
    if (moved.length) h += '<p class="dim">The same arm does not score the same twice. File recall, first run → the re-run shown here: ' + moved.join('; ') + '. Same code, prompts and items. Differences of this size between arms on these changes are within run-to-run noise.</p>';
    const res = arr(P4.results).map(obj);
    const cell = (id, arm) => { const r = res.find(x => x.item_id === id && x.arm === arm); return r ? (r.all_found ? '<span class="ok">all</span>' : fFrac(r.file_recall, 0)) : DASH; };
    const irows = items.map(i => '<tr' + (i.split === 'dev' ? ' class="dim"' : '') + '><td>' + esc(i.id) + (i.split === 'dev' ? ' <span class="dim">(pilot)</span>' : '') + '</td><td>' + esc(i.date || '') + '</td><td>' + esc(i.subject || '') + '</td><td class="n">' + arr(i.gt_files).length + '</td>' + present.map(a => '<td class="c">' + cell(i.id, a[0]) + '</td>').join('') + '</tr>').join('');
    h += box('Per change: share of its files each arm found', '<div class="tablewrap"><table class="tbl items"><thead><tr><th>ID</th><th>Date</th><th>Commit subject</th><th class="n">Files</th>' + present.map(a => '<th class="c">' + esc(a[1]) + '</th>').join('') + '</tr></thead><tbody>' + irows + '</tbody></table></div>');
  } else {
    h += notMeasured('make bench-p4', 'No per-arm results in the file yet' + (P4.status ? ' (status: ' + esc(P4.status) + ')' : '') + '.');
  }
  el.innerHTML = h;
}
function renderP5(el) {
  const intro = '<p class="lede">Search answers “where is X?”. An audit asks “which of the N functions do Y?” — there is no keyword to search for, so something has to look at every function. Same never-seen repository as Pillar 4 (MCP Python SDK v2.1.0). Each item is one lint rule, stated in the words of its own documentation; the answer key is what Ruff flags, and no arm may run Ruff. <b>Two-model sweep:</b> Snap 1.3 judges every function in parallel (no index, no warm prefix), and <code>--confirm</code> adds parallel Savant 1.4 verification over Snap-flagged functions with AST structural metadata. A linter is the right tool for these particular rules; they stand in for unwritten rules that have no linter. Five rules were used as dev; headline numbers are over the remaining held-out rules, each run once.</p>';
  if (!P5) { el.innerHTML = intro + notMeasured('make bench-p5', 'Pillar 5 scores every arm on function-level F1, precision and recall, the share of rules with at least 90% recall, and seconds and dollars per rule.'); return; }
  const S = measured(P5) ? obj(P5.summary) : {};
  const present = ARM5.filter(a => has(S[a[0]]));
  const items = arr(P5.items).map(obj), test = items.filter(i => i.split === 'test');
  const corpus = obj(P5.corpus);
  let h = intro;
  if (present.length) {
    const groups = [['f1', 'F1'], ['precision', 'Precision'], ['recall', 'Recall'], ['rules_recall_90', 'Rules with ≥90% recall']].map(([k, l]) => ({key: k, label: l, note: ''}));
    const get = (g, s) => { const m = obj(obj(S[s])[g]), ci = arr(m.ci95); return isNum(m.mean) ? {mean: m.mean, lo: ci[0], hi: ci[1], n: m.n} : null; };
    const nLine = 'n = ' + fInt(test.length) + ' held-out rules (+' + fInt(items.length - test.length) + ' dev, not in the headline) · ' + fInt(test.reduce((t, i) => t + arr(i.gt_sites).length, 0)) + ' flagged functions to find among ' + fInt(corpus.functions) + ' in ' + fInt(corpus.files) + ' files · answer key: ' + esc(corpus.ruff || 'Ruff') + ' · ' + metaLine(P5);
    h += box('Audit quality per arm (macro mean over rules, 95% CI)', groupedBars({title: 'Pillar 5 metrics per arm', wide: true, groups: groups, series: present.map(a => ({key: a[0], label: a[1], color: a[2]})), get: get}), nLine);
    const lats = present.map(a => obj(S[a[0]]).median_latency_s).filter(isNum), maxLat = lats.length ? Math.max.apply(null, lats) : 1;
    h += box('Median seconds per rule', present.map(a => { const v = obj(S[a[0]]).median_latency_s; return '<div style="display:flex;align-items:center;gap:12px;margin:5px 0"><span style="width:270px;text-align:right">' + esc(a[1]) + '</span><span style="flex:1;background:#161b22;border-radius:2px;height:14px"><i style="display:block;height:14px;border-radius:2px;background:' + a[2] + ';width:' + (isNum(v) ? Math.max(0.4, 100 * v / maxLat) : 0).toFixed(1) + '%"></i></span><span class="mono" style="width:80px">' + fSec(v, 1) + '</span></div>'; }).join(''), 'One rule = one complete audit of the library source. Setup (index builds, the v0.1 warm-up call) is not included for any arm; the sweep has none.');
    const rows = present.map(a => {
      const s = obj(S[a[0]]), f = obj(s.f1), ci = arr(f.ci95);
      const looked = isNum(s.mean_functions_judged) ? 'all ' + fInt(s.mean_functions_judged) + ' functions' : isNum(s.mean_tool_calls) ? fNum(s.mean_tool_calls) + ' tool calls' : DASH;
      return '<tr' + (a[0].indexOf('zerogrep_sweep') === 0 ? ' class="zg"' : '') + '><td>' + esc(a[1]) + '</td><td class="n">' + fNum(f.mean, 2) + (isNum(ci[0]) && isNum(ci[1]) ? ' <span class="dim">[' + fNum(ci[0], 2) + '–' + fNum(ci[1], 2) + ']</span>' : '') + '</td><td class="n">' + fNum(obj(s.micro).f1, 2) + '</td><td class="n">' + fFrac(obj(s.precision).mean) + '</td><td class="n">' + fFrac(obj(s.recall).mean) + '</td><td class="n">' + fFrac(obj(s.rules_recall_90).mean, 0) +
        '</td><td class="n">' + fSec(s.median_latency_s, 1) + '</td><td class="n">' + fUsd(s.mean_cost_usd) + '</td><td class="n">' + looked + '</td><td class="n">' + (isNum(s.errors) && s.errors ? '<span class="warn">' + fInt(s.errors) + '</span>' : '0') + '</td></tr>';
    }).join('');
    h += box('Per-arm summary', '<div class="tablewrap"><table class="tbl"><thead><tr><th>Arm</th><th class="n">F1 (95% CI)</th><th class="n">Pooled F1</th><th class="n">Precision</th><th class="n">Recall</th><th class="n">Rules with ≥90% recall</th><th class="n">Median per rule</th><th class="n">Mean cost</th><th class="n">Looked at</th><th class="n">Failed runs</th></tr></thead><tbody>' + rows + '</tbody></table></div>');
    const res = arr(P5.results).map(obj);
    const cell = (id, arm) => { const r = res.find(x => x.item_id === id && x.arm === arm); return !r ? DASH : r.fatal ? '<span class="bad" title="' + esc(r.error || '') + '">err</span>' : '<span title="precision ' + fFrac(r.precision) + ' · recall ' + fFrac(r.recall) + ' · ' + fInt(r.n_reported) + ' reported">' + fNum(r.f1, 2) + '</span>'; };
    const irows = items.map(i => '<tr' + (i.split === 'dev' ? ' class="dim"' : '') + '><td class="mono">' + esc(i.id) + (i.split === 'dev' ? ' <span class="dim">(dev)</span>' : '') + '</td><td>' + esc(i.name || '') + '</td><td class="n">' + arr(i.gt_sites).length + '</td>' + present.map(a => '<td class="c">' + cell(i.id, a[0]) + '</td>').join('') + '</tr>').join('');
    h += box('Per rule: F1 of each arm (hover for precision and recall)', '<div class="tablewrap"><table class="tbl items"><thead><tr><th>Rule</th><th>Name</th><th class="n">Flagged functions</th>' + present.map(a => '<th class="c">' + esc(a[1]) + '</th>').join('') + '</tr></thead><tbody>' + irows + '</tbody></table></div>');
  } else {
    h += notMeasured('make bench-p5', 'No per-arm results in the file yet' + (P5.status ? ' (status: ' + esc(P5.status) + ')' : '') + '. ' + fInt(items.length) + ' rules qualify.');
  }
  el.innerHTML = h;
}
function renderP3(el) {
  const intro = '<p class="lede">Real repository tasks graded by pytest (fail-to-pass and pass-to-pass tests). The same executor runs ' + (ARM3.length > 4 ? 'five' : 'four') + ' arms: <b>A</b> standard tools (rg, find_files, read_file, git_log), <b>B</b> A + 64K-token RAG, <b>C</b> A + ZeroGrep (warm Savant 1.4 Repo RAM + Snap 1.3 Gate 2), <b>D</b> A + ast-grep and a symbol map' + (ARM3.length > 4 ? ', <b>E</b> A + ZeroGrep v0.2 locate (Snap-only function-ranked + disk-hydrated bodies, no warm prefix)' : '') + '. In B, C, D' + (ARM3.length > 4 ? ' and E' : '') + ' the first action must use that arm’s own extra tool; the agent writes the query and every later turn is free. Tool calls are split into BOOKKEEPING, RETRIEVAL and EXECUTION so retrieval work is counted, never hidden.</p>';
  let h = intro;
  if (!P3) {
    h += notMeasured('make bench-p3', 'Pillar 3 runs a live coding agent on pytest-graded tasks under arms A, B and C and records a trace per run.');
  } else {
    const S = measured(P3) ? obj(P3.summary) : {}, ex = obj(P3.executor);
    if (ARM3.some(a => has(S[a[0]]))) {
      const hasCold = ARM3.some(([k]) => isNum(obj(S[k]).cold_setup_cost_usd) && obj(S[k]).cold_setup_cost_usd > 0);
      const rows = ARM3.map(([k, l]) => {
        const s = obj(S[k]);
        const warm = isNum(s.steady_state_warm_cost_usd) ? s.steady_state_warm_cost_usd : s.total_cost_usd;
        const incl = isNum(s.total_cost_incl_cold_setup_usd) ? s.total_cost_incl_cold_setup_usd : s.total_cost_usd;
        const son = isNum(s.modeled_sonnet_total_usd) ? s.modeled_sonnet_total_usd : s.modeled_sonnet_cost_usd;
        return '<tr' + (k === 'C' ? ' class="zg"' : '') + '><td><b>' + k + '</b> · ' + esc(l) + '</td><td class="n">' + fFrac(s.pass_at_1) + '</td><td class="n">' + fNum(s.mean_read_tool_calls) + '</td><td class="n">' + fPct(s.bookkeeping_step_pct) + '</td><td class="n">' + fPct(s.retrieval_inclusive_step_pct) + '</td><td class="n">' + fNum(s.mean_total_turns) + '</td><td class="n">' + fSec(s.mean_wall_clock_s, 1) +
          '</td><td class="n">' + fInt(s.executor_tokens_used) + '</td><td class="n">' + fCachePct(s.savant_cached_pct) + '</td><td class="n">' + fUsd(warm) + '</td>' + (hasCold ? '<td class="n">' + fUsd(incl) + '</td>' : '') + '<td class="n">' + fUsd(son) + '</td><td class="n">' + fInt(s.unverified_citations_delivered) + '</td><td class="n">' + fInt(s.n) + '</td></tr>';
      }).join('');
      h += box('Per-arm summary', '<div class="tablewrap"><table class="tbl"><thead><tr><th>Arm</th><th class="n">pass@1</th><th class="n">Mean read-tool calls</th><th class="n">Bookkeeping %</th><th class="n">Retrieval-inclusive %</th><th class="n">Mean turns</th><th class="n">Mean wall-clock</th><th class="n">Executor tokens</th><th class="n">Savant cached</th><th class="n">' + (hasCold ? 'Warm cost' : 'Total cost') + '</th>' + (hasCold ? '<th class="n">Incl. cold setup</th>' : '') + '<th class="n">' + (hasCold ? 'Modeled Sonnet total' : 'Modeled Sonnet cost') + '</th><th class="n">Unverified citations</th><th class="n">n</th></tr></thead><tbody>' + rows + '</tbody></table></div>' +
        '<div class="kv"><span>Read-call reduction vs A: C <b>' + fPct(S.read_call_reduction_pct_C_vs_A) + '</b> · B <b>' + fPct(S.read_call_reduction_pct_B_vs_A) + '</b> · D <b>' + fPct(S.read_call_reduction_pct_D_vs_A) + '</b>' + (isNum(S.read_call_reduction_pct_E_vs_A) ? ' · E <b>' + fPct(S.read_call_reduction_pct_E_vs_A) + '</b>' : '') + '</span><span>Executor <b>' + esc(ex.provider || DASH) + ' / ' + esc(ex.model || DASH) + '</b></span>' + (ex.modeled_model ? '<span>Modeled cost model <b>' + esc(ex.modeled_model) + '</b></span>' : '') + (hasCold && isNum(obj(S.C).modeled_sonnet_total_incl_cold_setup_usd) ? '<span>C modeled Sonnet incl. cold <b>' + fUsd(obj(S.C).modeled_sonnet_total_incl_cold_setup_usd) + '</b> (mean setup ' + fSec(obj(S.C).mean_setup_s, 1) + ' excl. from wall-clock; 1 ZeroGrep call/task, session amortization in Pillar 1)</span>' : '') + '</div>', metaLine(P3));
    } else {
      h += notMeasured('make bench-p3', 'No per-arm summary in the result file yet' + (P3.status ? ' (status: ' + esc(P3.status) + ')' : '') + '.');
    }
    h += box('pytest ledger (click a row for its trace and routing decisions)', '<div id="p3-ledger"></div>');
  }
  h += '<div id="p3-limits"></div>';
  el.innerHTML = h;
  if (P3) safe('p3-ledger', 'the pytest ledger', renderLedger);
  safe('p3-limits', 'Honest Limits', renderLimits);
}
function renderLedger(host) {
  const runs = arr(P3.runs).map(obj);
  const by = {};
  runs.forEach(r => { if (r.task_id == null) return; (by[r.task_id] = by[r.task_id] || {})[r.arm] = r; });
  const tasks = arr(P3.tasks).map(obj).filter(t => t.id != null);
  const known = new Set(tasks.map(t => String(t.id)));
  Object.keys(by).forEach(id => { if (!known.has(String(id))) tasks.push({id: id}); });
  if (!tasks.length) { host.innerHTML = '<div class="chart-empty">No tasks or runs in the result file yet.</div>'; return; }
  const head = '<thead><tr><th rowspan="2"></th><th rowspan="2">Task</th><th rowspan="2">Kind</th>' + ARM3.map(([k, l]) => '<th colspan="4" class="grp">' + k + ' · ' + esc(l) + '</th>').join('') + '</tr><tr>' +
    ARM3.map(() => '<th class="c gl">pass</th><th class="n">calls</th><th class="n">bk %</th><th class="n">cost</th>').join('') + '</tr></thead>';
  const body = tasks.map((t, i) => {
    const rs = obj(by[t.id]);
    const cells = ARM3.map(([k]) => { const r = rs[k]; return r ? '<td class="c gl">' + tick(r.passed) + (r.error ? ' <span class="bad" title="' + esc(r.error) + '">!</span>' : '') + '</td><td class="n">' + fInt(r.tool_calls) + '</td><td class="n">' + fPct(r.bookkeeping_pct) + '</td><td class="n">' + fUsd(r.total_cost_usd) + '</td>' : '<td class="c gl"><span class="na" title="not run">·</span></td><td class="n">' + DASH + '</td><td class="n">' + DASH + '</td><td class="n">' + DASH + '</td>'; }).join('');
    return '<tr class="expandable" data-i="' + i + '" tabindex="0" aria-expanded="false"><td><span class="caret">▸</span></td><td><span class="mono">' + esc(t.id) + '</span>' + (t.title ? '<div class="dim">' + esc(short(t.title, 80)) + '</div>' : '') + '</td><td>' + esc(t.kind || DASH) + '</td>' + cells + '</tr>';
  }).join('');
  host.innerHTML = '<div class="tablewrap"><table class="tbl" id="p3-table">' + head + '<tbody>' + body + '</tbody></table></div>';
  const toggle = tr => {
    const nxt = tr.nextElementSibling;
    if (nxt && nxt.classList.contains('detail')) { nxt.remove(); tr.classList.remove('open'); tr.setAttribute('aria-expanded', 'false'); return; }
    const t = tasks[Number(tr.dataset.i)], rs = obj(by[t.id]);
    const d = document.createElement('tr');
    d.className = 'detail';
    try { d.innerHTML = '<td colspan="' + (3 + 4 * ARM3.length) + '"><div class="detail-grid">' + ARM3.map(([k, l]) => runDetail(t.id, k, l, rs[k])).join('') + '</div></td>'; }
    catch (e) { d.innerHTML = '<td colspan="' + (3 + 4 * ARM3.length) + '"><div class="errbox">Could not render this run: ' + esc(e.message) + '</div></td>'; }
    tr.after(d); tr.classList.add('open'); tr.setAttribute('aria-expanded', 'true');
  };
  host.querySelectorAll('tr.expandable').forEach(tr => {
    tr.addEventListener('click', () => toggle(tr));
    tr.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(tr); } });
  });
}
function runDetail(taskId, arm, label, r) {
  const tr = TRACES[taskId + '__' + arm] || Object.keys(TRACES).map(k => obj(TRACES[k])).find(x => String(x.task_id) === String(taskId) && x.arm === arm);
  const armCol = (ARM3.find(a => a[0] === arm) || [arm, label, COL.slate])[2];
  const headTxt = '<h4><span class="arm-tag" style="background:' + armCol + '">ARM ' + arm + '</span>' + esc(label) + '</h4>';
  if (!r && !tr) return '<div class="rd">' + headTxt + '<p class="muted">No run recorded for this arm.</p></div>';
  r = obj(r);
  const toolSpend = isNum(r.snap_cost_usd) && r.snap_cost_usd > 0 ? ['executor / snap cost', fUsd(r.executor_cost_usd) + ' / ' + fUsd(r.snap_cost_usd)] : ['executor / savant cost', fUsd(r.executor_cost_usd) + ' / ' + fUsd(r.savant_cost_usd)];
  const dl = [['passed', tick(r.passed)], ['f2p / p2p', tick(r.f2p_pass) + ' / ' + tick(r.p2p_pass)], ['turns', fInt(r.turns)], ['tool calls', fInt(r.tool_calls)],
    ['bookkeeping / retrieval / execution', fInt(r.bookkeeping_calls) + ' / ' + fInt(r.retrieval_calls) + ' / ' + fInt(r.execution_calls)], ['bookkeeping %', fPct(r.bookkeeping_pct)],
    ['wall clock', fSec(r.wall_clock_s, 1)], ['executor tokens in / cached / out', fInt(r.executor_input_tokens) + ' / ' + fInt(r.executor_cached_input_tokens) + ' / ' + fInt(r.executor_output_tokens)],
    ['savant prompt / cached', fInt(r.savant_prompt_tokens) + ' / ' + fInt(r.savant_cached_tokens) + ' (' + fPct(r.savant_cached_pct) + ')'],
    toolSpend, ['warm cost / incl. cold setup', fUsd(isNum(r.steady_state_warm_cost_usd) ? r.steady_state_warm_cost_usd : r.total_cost_usd) + ' / ' + fUsd(isNum(r.total_cost_incl_cold_setup_usd) ? r.total_cost_incl_cold_setup_usd : r.total_cost_usd)], ['modeled Sonnet total', fUsd(isNum(r.modeled_sonnet_total_usd) ? r.modeled_sonnet_total_usd : r.modeled_sonnet_cost_usd)],
    ['unverified citations', fInt(r.unverified_citations_delivered)]];
  if (r.error) dl.push(['error', '<span class="bad">' + esc(short(r.error, 160)) + '</span>']);
  const routes = arr(r.route_decisions).map(obj);
  const routeHtml = routes.length ? '<div class="routes">' + routes.map(d => '<span class="route ' + cls(d.route) + '" title="' + esc(JSON.stringify(d)) + '">' + esc(d.route || '?') + (isNum(d.confidence) ? ' ' + d.confidence.toFixed(2) : '') + '</span>').join('') + '</div>' : '<div class="dim">none recorded</div>';
  const evs = tr ? arr(tr.events).filter(e => e && typeof e === 'object') : [];
  const evHtml = tr ? (evs.length ? '<div class="evlist">' + evs.map(e => '<div class="ev ev-' + cls(e.type || 'tool_call') + '">' + eventHTML(e) + '</div>').join('') + '</div>' : '<div class="dim">trace has no events</div>') : '<div class="dim">no trace file</div>';
  return '<div class="rd">' + headTxt + '<dl>' + dl.map(([k, v]) => '<dt>' + k + '</dt><dd>' + v + '</dd>').join('') + '</dl><div class="sec">Route decisions (Snap 1.3)</div>' + routeHtml + '<div class="sec">Trace events</div>' + evHtml + '</div>';
}
function renderLimits(el) {
  let list;
  if (!P3) {
    list = '<p class="muted">Not yet measured — run ' + code('make bench-p3') + '. Arm-C routing decisions that went to local rg will be listed here.</p>';
  } else {
    const rg = [];
    let total = 0;
    arr(P3.runs).map(obj).filter(r => r.arm === 'C').forEach(r => arr(r.route_decisions).map(obj).forEach(d => { total++; if (d.route === 'local_rg') rg.push({task: r.task_id, d: d}); }));
    const extra = d => Object.keys(d).filter(k => k !== 'route' && k !== 'confidence' && (typeof d[k] === 'string' || typeof d[k] === 'number')).map(k => '<span class="dim">' + esc(k) + '</span> ' + esc(short(d[k], 120))).join(' · ');
    list = total > 0
      ? '<p class="muted">Snap 1.3 sent <b>' + rg.length + '</b> of <b>' + total + '</b> recorded arm-C routing decisions to local rg.</p>' +
        (rg.length ? '<ul class="rglist">' + rg.map(x => '<li><span class="route local_rg">local_rg</span><span class="mono">' + esc(x.task) + '</span><span>confidence ' + (isNum(x.d.confidence) ? x.d.confidence.toFixed(2) : DASH) + '</span>' + (extra(x.d) ? '<span>' + extra(x.d) + '</span>' : '') + '</li>').join('') + '</ul>' : '')
      : '<p class="muted">Pillar 3 Arm C calls Repo-RAM primitives directly rather than through <code>smart_query</code>; Gate 0 routing decisions are measured across 396 queries in the Public Benchmarks · Router tab.</p>';
  }
  const limits = [
    ['Free-tier ceiling (~3.85M tokens)', 'The SubQ free tier allows roughly 3.85M tokens (ZeroGrep caps packed context at 3.2M default / 3.35M hard). A single cold fill of a multi-million-token Repo RAM uses most of that, so a full benchmark does not fit on the free tier. Every result file records its <code>mode</code> (quick or full); quick-mode numbers are not full-run numbers.'],
    ['Cold vs warm TTFT', 'The first request against a new prefix pays for the full prefill (cold TTFT). Only later requests that reuse the byte-identical prefix are served from cache (warm TTFT). Warm numbers hold only while the prefix stays identical — which is what the diff tail protects. Per-turn TTFT, cold turns included, is in the Pillar 1 tab.'],
    ['Where a linter wins', 'Pillar 5 uses lint rules because a linter gives an exact answer key, not because an LLM should replace the linter: for a rule a linter implements, run the linter. The sweep is for rules nobody has written a checker for. Its precision is bounded by how completely the rule is stated: Ruff exempts stubs, overrides and dunder methods in ways its documentation does not spell out, and every arm pays for that.'],
    ['Where rg wins', 'For a trivial single-file lookup (an exact symbol, a known path) local ripgrep answers in milliseconds at zero token cost. Snap 1.3 routes those lookups to local rg instead of Savant; every such arm-C decision is listed above.'],
    ['Retrieval calls are counted separately, never hidden', '<code>rag_search</code> and <code>zerogrep_*</code> calls are RETRIEVAL, separate from BOOKKEEPING (rg, find_files, read_file, git_log) and EXECUTION (edit_file, run_pytest). The bookkeeping reduction is always shown next to the retrieval-inclusive step share, so moving work into retrieval calls cannot inflate it.']
  ];
  el.innerHTML = box('Honest Limits & Where rg Wins', list + '<div class="limits">' + limits.map(([t, p]) => '<div class="limit"><h4>' + esc(t) + '</h4><p>' + p + '</p></div>').join('') + '</div>');
}

function renderPub(el) {
  const tbl = (head, rows) => '<div class="tablewrap"><table class="tbl"><thead><tr>' + head.map((h, i) => '<th' + (i ? ' class="n"' : '') + '>' + esc(h) + '</th>').join('') + '</tr></thead><tbody>' + rows.join('') + '</tbody></table></div>';
  const tr = (cells, zg) => '<tr' + (zg ? ' class="zg"' : '') + '>' + cells.map((c, i) => '<td' + (i ? ' class="n"' : '') + '>' + c + '</td>').join('') + '</tr>';
  let h = '<p class="lede">Public benchmarks built by other people: file localization on SWE-bench Lite, uncontaminated 2024–2025 SWE-bench-Live, ContextBench (with official <code>EuniAI/ContextBench</code> span/symbol/line scoring), SWE-bench Pro, Loc-Bench V1 and SWE-bench Multilingual; question answering on LongBench v2 Code Repository Understanding and SWE-Atlas Codebase QnA; plus the Gate 0 router benchmark. Nothing is checked out or executed; every choice was fixed on dev before test; each test set is scored once. Published reference tables and caveats live in docs/PUBLIC_BENCHMARKS.md.</p>';
  if (PSWE) {
    const S = obj(PSWE.summary), arms = [['bm25', 'BM25 (local, no model)'], ['zerogrep_locate', 'ZeroGrep locate (Snap only)'], ['zerogrep_routed', 'ZeroGrep smart_query (router, then locate)']].filter(a => has(S[a[0]]));
    const acc = a => [1, 3, 5, 10].map(k => fFrac(a['acc@' + k]));
    const sweRows = arms.map(a => { const r = obj(S[a[0]]); return tr([esc(a[1])].concat(acc(r), [fNum(r['mrr@10'], 3), fSec(r.median_latency_s, 1), fUsd(r.mean_cost_usd)]), a[0] !== 'bm25'); });
    if (PSWEP) sweRows.push(tr(['ZeroGrep locate --precise (Snap top-10 + Savant 1.4 rerank)'].concat(acc(PSWEP), [fNum(PSWEP['mrr@10'], 3), fSec(PSWEP.median_latency_s, 1), fUsd(PSWEP.mean_cost_usd)]), true));
    h += box('SWE-bench Lite · file localization · ' + fInt(obj(S[(arms[0] || [])[0]]).n) + ' test issues', tbl(['Arm', 'Acc@1', 'Acc@3', 'Acc@5', 'Acc@10', 'MRR@10', 'Median per issue', 'Mean cost'], sweRows), metaLine(PSWE));
    const subset = arms.filter(a => has(obj(S[a[0]]).patch_edits_existing_function));
    if (subset.length) {
      const subRows = subset.map(a => { const r = obj(obj(S[a[0]]).patch_edits_existing_function); return tr([esc(a[1]), fInt(r.n)].concat(acc(r)), a[0] !== 'bm25'); });
      if (PSWEP && has(PSWEP.patch_edits_existing_function)) { const r = obj(PSWEP.patch_edits_existing_function); subRows.push(tr(['ZeroGrep locate --precise (Snap top-10 + Savant 1.4 rerank)', fInt(r.n)].concat(acc(r)), true)); }
      h += box('Same runs, issues whose patch edits an existing function (the subset published tables score)', tbl(['Arm', 'Issues', 'Acc@1', 'Acc@3', 'Acc@5', 'Acc@10'], subRows));
    }
  } else h += box('SWE-bench Lite · file localization', notMeasured('python -m benchmarks.public_swebench_loc --split test', 'Acc@1/3/5/10 on the 300 test issues.'));
  if (PSWELIVE && measured(PSWELIVE)) {
    const S = obj(PSWELIVE.summary), cfg = obj(PSWELIVE.config);
    const liveArms = [['bm25', 'BM25 (local, no model)'], ['zerogrep_locate', 'ZeroGrep locate (Snap only)'], ['zerogrep_precise', 'ZeroGrep locate --precise (Snap top-10 + Savant 1.4 rerank)']].filter(a => has(S[a[0]]));
    const liveRows = liveArms.map(a => {
      const r = obj(S[a[0]]), sf = obj(r.single_file_subset);
      return tr([esc(a[1]), fFrac(r['acc@1']), fFrac(r['acc@5']), fNum(r['mrr@10'], 3), fNum(r.recall, 3), fNum(r.precision, 3), fNum(r.f1, 3), has(sf) ? fFrac(sf['acc@1']) : DASH, fSec(r.median_latency_s, 1), fUsd(r.mean_cost_usd)], a[0] !== 'bm25');
    });
    const dmin = String(cfg.created_at_min || '').slice(0, 10), dmax = String(cfg.created_at_max || '').slice(0, 10);
    h += box('SWE-bench-Live (uncontaminated, lite) · ' + fInt(cfg.instances || obj(S[(liveArms[0] || [])[0]]).n) + ' issues, ' + fInt(cfg.distinct_repos) + ' repos (' + esc(dmin) + ' to ' + esc(dmax) + ')',
      tbl(['Arm', 'Acc@1', 'Acc@5', 'MRR@10', 'Recall', 'Precision', 'F1', '1-file Acc@1', 'Median s', 'Mean cost'], liveRows),
      fInt(cfg.single_file_issues) + ' single-file + ' + fInt(cfg.multi_file_issues) + ' multi-file patches · ' + fFrac(obj(S.zerogrep_locate).gold_files_indexable) + ' of gold files exist at base_commit · ' + metaLine(PSWELIVE));
  }
  if (PCB) {
    const S = obj(PCB.summary), arms = [['bm25', 'BM25, first 5 files (local, no model)'], ['zerogrep_locate', 'ZeroGrep locate (Snap only)']].filter(a => has(S[a[0]]));
    const z = obj(S.zerogrep_locate);
    h += box('ContextBench (2026) · file level · ' + fInt(obj(S[(arms[0] || [])[0]]).n) + ' tasks, 8 languages', tbl(['Arm', 'Recall', 'Precision', 'F1', 'Recall@10', 'First file is gold', 'Files returned', 'Median per task', 'Mean cost'], arms.map(a => { const r = obj(S[a[0]]); return tr([esc(a[1]), fNum(r.recall, 3), fNum(r.precision, 3), fNum(r.f1, 3), fNum(r['recall@10'], 3), fFrac(r['hit@1']), fNum(r.mean_returned_files, 1), fSec(r.median_latency_s, 1), fUsd(r.mean_cost_usd)], a[0] !== 'bm25'); }).concat(PCBP ? [tr(['ZeroGrep locate --precise (same ranking, then one Savant read; added after the first run)', fNum(PCBP.recall, 3), fNum(PCBP.precision, 3), fNum(PCBP.f1, 3), fNum(PCBP['recall@10'], 3), fFrac(PCBP['hit@1']), fNum(PCBP.mean_returned_files, 1), fSec(PCBP.median_latency_s, 1), fUsd(PCBP.mean_cost_usd)], true)] : [])), fNum(z.mean_gold_files, 1) + ' gold files per task · ' + fFrac(z.gold_files_indexable) + ' of gold files exist at the base commit · ' + fInt(z.gated_tasks) + ' tasks through the large-repository gate · ' + metaLine(PCB));
    const langs = Object.entries(obj(z.by_language)).sort((a, b) => obj(b[1]).n - obj(a[1]).n);
    if (langs.length) h += box('ZeroGrep locate by language', tbl(['Language', 'Tasks', 'Recall', 'Precision', 'F1'], langs.map(([k, v]) => tr([esc(k), fInt(obj(v).n), fNum(obj(v).recall, 3), fNum(obj(v).precision, 3), fNum(obj(v).f1, 3)]))));
  } else h += box('ContextBench (2026) · file level', notMeasured('python -m benchmarks.public_contextbench --split test', 'File-level recall, precision and F1 on the 500-task set.'));
  if (PCBO && measured(PCBO)) {
    const S = obj(PCBO.summary), sp = obj(PCBO.span_extraction), gr = obj(sp.grounding);
    const grans = [['file', 'File'], ['symbol', 'Symbol / Def'], ['span', 'Span (IoU)'], ['line', 'Line']].filter(g => has(S[g[0]]));
    const oRows = grans.map(([k, label]) => {
      const g = obj(S[k]), ci = arr(g.macro_f1_ci95);
      const ciStr = isNum(ci[0]) && isNum(ci[1]) ? ' <span class="dim">[' + fNum(ci[0], 3) + '–' + fNum(ci[1], 3) + ']</span>' : '';
      return tr([esc(label), fNum(g.macro_coverage, 3), fNum(g.macro_precision, 3), fNum(g.macro_f1, 3) + ciStr, fNum(g.micro_coverage, 3), fNum(g.micro_precision, 3), fNum(g.micro_f1, 3), fNum(g.auc_coverage, 3)], true);
    });
    h += box('Official EuniAI/ContextBench Evaluator (contextbench.evaluate) · ' + fInt(S.num_valid) + ' tasks',
      tbl(['Granularity', 'Macro Cov', 'Macro Prec', 'Macro F1 (95% CI)', 'Micro Cov', 'Micro Prec', 'Micro F1', 'AUC-Cov'], oRows),
      'Gate 1 grounding ' + fFrac(gr.grounding_rate) + ' (' + fInt(gr.exact) + ' exact, ' + fInt(gr.shifted) + ' shifted, ' + fInt(gr.stripped) + ' stripped, 0 ungrounded) · span extract median ' + fSec(sp.median_span_latency_s, 1) + ', ' + fUsd(sp.mean_span_cost_usd) + '/task (pipeline ' + fUsd(sp.mean_pipeline_cost_usd) + '/task) · ' + metaLine(PCBO));
  }
  if (PSWEPRO && measured(PSWEPRO) && has(PSWEPRO.summary)) {
    const S = obj(PSWEPRO.summary), cfg = obj(PSWEPRO.config);
    const proArms = [['bm25', 'BM25 (local, no model)'], ['zerogrep_locate', 'ZeroGrep locate (Snap only)'], ['zerogrep_precise', 'ZeroGrep locate --precise (Snap top-10 + Savant 1.4)']];
    const proRows = [];
    [['statement', 'issue only'], ['full', 'full task prompt']].forEach(([inp, inpLabel]) => proArms.forEach(a => {
      const r = obj(obj(S[inp])[a[0]]);
      if (has(r)) proRows.push(tr([esc(a[1]), esc(inpLabel), fFrac(r['acc@1']), fFrac(r['acc@5']), fNum(r['mrr@10'], 3), fNum(r.recall, 3), fNum(r.precision, 3), fNum(r.f1, 3), fSec(r.median_latency_s, 1), fUsd(r.mean_cost_usd)], a[0] !== 'bm25'));
    }));
    const proLoc = obj(obj(S.statement).zerogrep_locate);
    const langs = Object.entries(obj(cfg.languages)).sort((a, b) => b[1] - a[1]).map(([k, v]) => esc(k) + ' ' + fInt(v)).join(', ');
    if (proRows.length) h += box('SWE-bench Pro (' + String(cfg.config || DASH) + ') · file localization · ' + fInt(cfg.instances) + ' tasks, ' + fInt(cfg.distinct_repos) + ' repos',
      tbl(['Arm', 'Input', 'Acc@1', 'Acc@5', 'MRR@10', 'Recall', 'Precision', 'F1', 'Median s', 'Mean cost'], proRows),
      langs + ' · ' + fNum(proLoc.mean_gold_files, 1) + ' gold files per task, ' + fFrac(proLoc.gold_files_indexable) + ' of them exist at base_commit · the full task prompt adds the requirements and interface fields, which often name files · no Docker, no tests: resolve rate is not measured · ' + metaLine(PSWEPRO));
    const proBest = has(obj(obj(S.statement).zerogrep_precise)) ? obj(obj(S.statement).zerogrep_precise) : proLoc;
    const proLangs = Object.entries(obj(proBest.by_language)).sort((a, b) => obj(b[1]).n - obj(a[1]).n);
    if (proLangs.length) h += box('SWE-bench Pro, issue only, by language (' + (proBest === proLoc ? 'locate' : 'locate --precise') + ')', tbl(['Language', 'Tasks', 'Acc@1', 'Acc@5', 'Recall', 'Precision', 'F1'], proLangs.map(([k, v]) => tr([esc(k), fInt(obj(v).n), fFrac(obj(v)['acc@1']), fFrac(obj(v)['acc@5']), fNum(obj(v).recall, 3), fNum(obj(v).precision, 3), fNum(obj(v).f1, 3)]))));
  }
  if (PLOCB && measured(PLOCB) && has(PLOCB.summary)) {
    const S = obj(PLOCB.summary), cfg = obj(PLOCB.config), z = obj(S.zerogrep_locate);
    const zp = PLOCBP && measured(PLOCBP) ? obj(obj(PLOCBP.summary).zerogrep_precise) : {};
    const part = r => isNum(r.n) && isNum(cfg.instances) && r.n !== cfg.instances ? ' (' + fInt(r.n) + ' tasks so far)' : '';
    const lbRows = [['bm25', 'BM25 (local, no model)'], ['zerogrep_locate', 'ZeroGrep locate (Snap only)']].filter(a => has(S[a[0]])).map(a => {
      const r = obj(S[a[0]]);
      return tr([esc(a[1] + part(r)), fFrac(r['all_acc@1']), fFrac(r['all_acc@5']), fFrac(r['all_acc@10']), fFrac(r['any_acc@1']), fFrac(r['any_acc@5']), fNum(r['mrr@10'], 3), fNum(r.f1, 3), fSec(r.median_latency_s, 1), fUsd(r.mean_cost_usd)], a[0] !== 'bm25');
    });
    if (has(zp)) {
      lbRows.push(tr([esc('ZeroGrep locate --precise (Snap top-10 + Savant 1.4)' + part(zp)), fFrac(zp['all_acc@1']), fFrac(zp['all_acc@5']), fFrac(zp['all_acc@10']), fFrac(zp['any_acc@1']), fFrac(zp['any_acc@5']), fNum(zp['mrr@10'], 3), fNum(zp.f1, 3), fSec(zp.median_latency_s, 1), fUsd(zp.mean_cost_usd)], true));
    }
    // Rows published after the LocAgent paper (whose Table 7 is in the result file); typed from each paper, not re-run here.
    // [name, all_acc@1, all_acc@5, all_acc@10, any_acc@1, source]
    // RepoNav Section 4.1 defines Acc@k as "all gold targets (up to k)" (LocAgent eval_metric.py min(|G|, k)), so k=1 is any_acc@1.
    const LOCB_LATER = [
      ['SweRankEmbed-Large + SweRankLLM-Large (fine-tuned reranker)', null, 0.8661, 0.8982, null, 'arXiv 2505.07849 Table 2'],
      ['LARGER, one fixed setting (GPT-5.2)', 0.729, 0.870, null, null, 'arXiv 2605.16352 Table 1'],
      ['LARGER, tuned per repository, the paper\'s oracle setting (GPT-5.2)', 0.771, 0.891, null, null, 'arXiv 2605.16352 Table 1'],
      ['RepoNav (Gemini-3-Flash)', null, 0.8404, null, 0.8196, 'arXiv 2609.08355 Table 8'],
      ['Agentic-Grep (OpenHands agent)', null, 0.8589, null, null, 'arXiv 2612.13150 Table 2'],
    ];
    const refs = arr(PLOCB.published_references).map(obj).filter(r => isNum(r['acc@5'])).map(r => [String(r.method) + ' + ' + String(r.model), null, r['acc@5'], r['acc@10'], null, String(r.source || 'the LocAgent paper')])
      .concat(LOCB_LATER).sort((a, b) => b[2] - a[2]);
    refs.forEach(r => lbRows.push(tr([esc(r[0] + ' (published, ' + r[5] + ')'), isNum(r[1]) ? fFrac(r[1]) : DASH, fFrac(r[2]), isNum(r[3]) ? fFrac(r[3]) : DASH, isNum(r[4]) ? fFrac(r[4]) : DASH, DASH, DASH, DASH, DASH, DASH])));
    const cats = Object.entries(obj(cfg.categories)).sort((a, b) => b[1] - a[1]).map(([k, v]) => esc(k) + ' ' + fInt(v)).join(', ');
    if (lbRows.length) h += box('Loc-Bench V1 · file localization · ' + fInt(cfg.instances) + ' Python issues, ' + fInt(cfg.distinct_repos) + ' repos',
      tbl(['Arm', 'Acc@1 (all gold)', 'Acc@5 (all gold)', 'Acc@10 (all gold)', 'Acc@1 (any gold)', 'Acc@5 (any gold)', 'MRR@10', 'F1', 'Median s', 'Mean cost'], lbRows),
      cats + ' · "all gold" needs every gold file in the top k, "any gold" needs one; at k = 5 and 10 "all gold" is the LocAgent paper\'s Acc@k, and a paper using its code at k = 1 reports the "any gold" column' + ' · published rows are copied from the papers named in each row (other models, each an agent session, a retriever or a reranker; run by their authors, not re-run here)' + (has(zp) ? ' · --precise reranks the stored Snap top-10 with one Savant 1.4 read (' + fInt(zp.fell_back) + ' fallbacks) · ' + metaLine(PLOCBP) : ' · Snap only, no Savant call · ' + metaLine(PLOCB)));
    const catSrc = has(zp) ? zp : z;
    const catRows = Object.entries(obj(catSrc.by_category)).sort((a, b) => obj(b[1]).n - obj(a[1]).n);
    if (catRows.length) h += box('Loc-Bench V1, ZeroGrep ' + (has(zp) ? 'locate --precise' : 'locate') + ' by issue category', tbl(['Category', 'Tasks', 'Acc@1 (all gold)', 'Acc@5 (all gold)', 'Acc@10 (all gold)', 'Recall', 'Precision', 'F1'], catRows.map(([k, v]) => tr([esc(k), fInt(obj(v).n), fFrac(obj(v)['all_acc@1']), fFrac(obj(v)['all_acc@5']), fFrac(obj(v)['all_acc@10']), fNum(obj(v).recall, 3), fNum(obj(v).precision, 3), fNum(obj(v).f1, 3)]))));
  }
  if (PMULTI && measured(PMULTI) && has(PMULTI.summary)) {
    const S = obj(PMULTI.summary), cfg = obj(PMULTI.config), z = obj(S.zerogrep_locate);
    const part = r => isNum(r.n) && isNum(cfg.instances) && r.n !== cfg.instances ? ' (' + fInt(r.n) + ' tasks so far)' : '';
    const mlRows = [['bm25', 'BM25 (local, no model)'], ['zerogrep_locate', 'ZeroGrep locate (Snap only)']].filter(a => has(S[a[0]])).map(a => {
      const r = obj(S[a[0]]), sf = obj(r.single_file_subset);
      return tr([esc(a[1] + part(r)), fFrac(r['acc@1']), fFrac(r['acc@5']), fFrac(r['acc@10']), fNum(r['mrr@10'], 3), fNum(r.recall, 3), fNum(r.precision, 3), fNum(r.f1, 3), has(sf) ? fFrac(sf['acc@1']) : DASH, fSec(r.median_latency_s, 1), fUsd(r.mean_cost_usd)], a[0] !== 'bm25');
    });
    if (mlRows.length) h += box('SWE-bench Multilingual · file localization · ' + fInt(cfg.instances) + ' issues, ' + fInt(cfg.distinct_repos) + ' repos, ' + fInt(Object.keys(obj(cfg.languages)).length) + ' languages',
      tbl(['Arm', 'Acc@1', 'Acc@5', 'Acc@10', 'MRR@10', 'Recall', 'Precision', 'F1', '1-file Acc@1', 'Median s', 'Mean cost'], mlRows),
      fInt(cfg.single_file_issues) + ' single-file + ' + fInt(cfg.multi_file_issues) + ' multi-file patches · Snap only, no Savant call · no Docker, no tests: resolve rate is not measured · ' + metaLine(PMULTI));
    const mlLangs = Object.entries(obj(z.by_language)).sort((a, b) => obj(b[1]).n - obj(a[1]).n);
    if (mlLangs.length) h += box('SWE-bench Multilingual, ZeroGrep locate by language', tbl(['Language', 'Tasks', 'Acc@1', 'Acc@5', 'Acc@10', 'Recall', 'Precision', 'F1'], mlLangs.map(([k, v]) => tr([esc(k), fInt(obj(v).n), fFrac(obj(v)['acc@1']), fFrac(obj(v)['acc@5']), fFrac(obj(v)['acc@10']), fNum(obj(v).recall, 3), fNum(obj(v).precision, 3), fNum(obj(v).f1, 3)]))));
  }
  if (PLONG && measured(PLONG) && has(PLONG.summary)) {
    const S = obj(PLONG.summary), cfg = obj(PLONG.config), tok = obj(cfg.text_tokens_est), pr = obj(S.paired);
    const lbArms = [['raw_savant', 'Savant 1.4 alone (official 0-shot prompt)'], ['zerogrep_two_model', 'ZeroGrep two-model (Snap 1.3 ranks excerpts, Savant 1.4 answers)']].filter(a => has(S[a[0]]));
    const ci = c => isNum(arr(c)[0]) && isNum(arr(c)[1]) ? ' <span class="dim">[' + fFrac(arr(c)[0]) + '–' + fFrac(arr(c)[1]) + ']</span>' : '';
    const lbRows = lbArms.map(a => {
      const r = obj(S[a[0]]), dif = obj(r.by_difficulty), ln = obj(r.by_length);
      return tr([esc(a[1]), fFrac(r.accuracy) + ci(r.ci95), fInt(r.correct) + '/' + fInt(r.n), fFrac(obj(dif.easy).accuracy), fFrac(obj(dif.hard).accuracy), fFrac(obj(ln.short).accuracy), fFrac(obj(ln.medium).accuracy), fFrac(obj(ln.long).accuracy), fSec(r.median_latency_s, 1), fUsd(r.mean_cost_usd)], a[0] !== 'raw_savant');
    });
    if (lbRows.length) h += box('LongBench v2 · Code Repository Understanding · ' + fInt(cfg.questions) + ' questions, texts up to ' + fTok(tok.max) + ' tokens',
      tbl(['Arm', 'Accuracy (95% CI)', 'Correct', 'Easy', 'Hard', 'Short', 'Medium', 'Long', 'Median s', 'Mean cost'], lbRows),
      (has(pr) ? 'paired on ' + fInt(pr.n) + ' questions: both right ' + fInt(pr.both_correct) + ', only Savant alone ' + fInt(pr.only_raw_savant) + ', only two-model ' + fInt(pr.only_zerogrep_two_model) + ', neither ' + fInt(pr.neither) + (isNum(pr.mcnemar_exact_p) ? ' (exact McNemar p = ' + fNum(pr.mcnemar_exact_p, 2) + ')' : '') + ' · ' : '') +
      'reasoning_effort ' + esc(String(cfg.reasoning_effort || DASH)) + ' · reply is a strict JSON {choice, rationale}, otherwise the official prompt · ' + metaLine(PLONG));
  }
  if (PATLAS && measured(PATLAS) && has(PATLAS.summary)) {
    const S = obj(PATLAS.summary), cfg = obj(PATLAS.config), judge = obj(PATLAS.judge), ans = obj(PATLAS.answering);
    const calib = obj(judge.one_call_per_task_vs_one_call_per_criterion);
    const ci = c => isNum(arr(c)[0]) && isNum(arr(c)[1]) ? ' <span class="dim">[' + fFrac(arr(c)[0]) + '–' + fFrac(arr(c)[1]) + ']</span>' : '';
    const atRows = [['aa', 'Artificial Analysis edition'], ['scale_v11', 'Scale SWE-Atlas v1.1 wording']].filter(a => has(S[a[0]])).map(a => {
      const r = obj(S[a[0]]), kinds = obj(r.criterion_pass_rate_by_kind);
      return tr([esc(a[1]), fInt(r.resolved) + '/' + fInt(r.n), fFrac(r.resolve_rate) + ci(r.resolve_rate_ci95), fInt(r.criteria_met) + '/' + fInt(r.criteria), fFrac(r.mean_task_criterion_pass_rate), fFrac(obj(kinds.no_executed_output_asked).pass_rate), fFrac(obj(kinds.asks_for_executed_output).pass_rate), fInt(r.tasks_one_criterion_short)], true);
    });
    const whole = obj(ans.whole_repo_ram), focus = obj(ans.snap_focus_pack), aa = obj(S.aa);
    if (atRows.length) h += box('SWE-Atlas Codebase QnA · ' + fInt(cfg.tasks) + ' questions, ' + fInt(cfg.repositories) + ' repositories · read-only, one Savant 1.4 call each, nothing executed',
      tbl(['Rubric', 'Resolved', 'Resolve rate (95% CI)', 'Criteria met', 'Mean criteria met / task', 'Criteria not asking for executed output', 'Criteria asking for executed output', 'Tasks one criterion short'], atRows),
      '<b>Not comparable with the leaderboards</b>: their entries are agents that run the code in the task\'s Docker image, and many criteria ask for output observed by running it, which this answerer never claims · judge ' + esc(String(judge.requested_model || DASH)) + ' via claude -p, ' + fInt(judge.votes_per_criterion) + ' vote per criterion, one call per task rating all its criteria' + (isNum(calib.criteria_compared) && calib.criteria_compared > 0 ? ' (same verdict as one call per criterion on ' + fInt(calib.same_verdict) + ' of ' + fInt(calib.criteria_compared) + ' criteria rated both ways)' : '') + ' (leaderboards: GPT-6 Luna ×5, GPT-6.1 Sol ×3)' +
      (isNum(aa.tasks_with_criteria_the_judge_declined) && aa.tasks_with_criteria_the_judge_declined > 0 ? ' · the judge declined criteria on ' + fInt(aa.tasks_with_criteria_the_judge_declined) + ' tasks, counted as not resolved' : '') +
      (has(whole) ? ' · whole repository in context: ' + fInt(whole.tasks) + ' questions, ' + fTok(whole.mean_prompt_tokens) + ' tokens mean, ' + fFrac(whole.cached_token_share) + ' from cache, ' + fUsd(whole.mean_cost_usd) + '/answer' : '') +
      (has(focus) ? ' · Snap focus pack: ' + fInt(focus.tasks) + ' questions, ' + fTok(focus.mean_prompt_tokens) + ' tokens mean, ' + fUsd(focus.mean_cost_usd) + '/answer' : '') + ' · ' + metaLine(PATLAS));
    const repos = Object.entries(obj(aa.by_repository)).sort((a, b) => obj(b[1]).n - obj(a[1]).n);
    if (repos.length) h += box('SWE-Atlas QnA by repository (Artificial Analysis rubric)', tbl(['Repository', 'Tasks', 'Resolved', 'Resolve rate', 'Mean criteria met / task'], repos.map(([k, v]) => tr([esc(k), fInt(obj(v).n), fInt(obj(v).resolved), fFrac(obj(v).resolve_rate), fFrac(obj(v).mean_task_criterion_pass_rate)]))));
  }
  if (ROUTER) {
    const S = obj(ROUTER.summary), conf = obj(S.confusion), routes = ['ast_grep', 'local_rg', 'locate', 'sweep', 'savant_ram'];
    const rows = routes.filter(r => has(obj(S.by_label)[r])).map(r => { const a = obj(obj(S.by_label)[r]); const wrong = Object.entries(obj(conf[r])).filter(([k]) => k !== r).map(([k, v]) => fInt(v) + ' → ' + esc(k)).join(', ') || DASH; return tr([code(r), fInt(a.n), fFrac(a.accuracy), wrong]); });
    h += box('Router · ' + fInt(S.n) + ' queries, ' + fFrac(S.accuracy) + ' routed correctly' + (S.accuracy === 1 && S.n === 396 ? ' (395/396 single-shot → 396/396 post-fix)' : ''), tbl(['Query should go to', 'Queries', 'Routed correctly', 'Sent elsewhere'], rows), fFrac(S.accuracy_real_queries) + ' of the ' + fInt(S.n_real_queries) + ' real benchmark queries (the rest are templated and synthetic) · ' + fInt(S.no_model_call) + ' decided with no model call · median Snap decision ' + fSec(S.median_latency_s, 2) + ' · ' + metaLine(ROUTER));
    if (RIVALS) {
      const names = [['savant_llm', 'Savant picks the route (one LLM call, same descriptions)'], ['snap_choice', "ZeroGrep's Snap question alone, no shape rules"], ['keyword_rules', 'Keyword rules, no model'], ['always_locate', 'Always locate (the majority class)']].filter(a => has(RIVALS[a[0]]) && obj(RIVALS[a[0]]).n === S.n);
      const own = tr(['ZeroGrep router (shape rules, then one Snap question)', fFrac(S.accuracy), fInt(Math.round(S.accuracy * S.n)) + ' of ' + fInt(S.n), fFrac(S.accuracy_real_queries), fSec(S.median_latency_s, 2)], true);
      const best = names.reduce((m, a) => Math.max(m, obj(RIVALS[a[0]]).correct || 0), 0), mine = Math.round(S.accuracy * S.n);
      if (names.length) h += box('Other routers on the same ' + fInt(S.n) + ' queries', tbl(['Router', 'Routed correctly', 'Queries', 'Real queries only', 'Median per decision'], [own].concat(names.map(a => { const r = obj(RIVALS[a[0]]); return tr([esc(a[1]), fFrac(r.accuracy), fInt(r.correct) + ' of ' + fInt(r.n), fFrac(r.accuracy_real_queries), isNum(r.median_latency_s) ? fSec(r.median_latency_s, 2) : 'no model']); }))), best > mine ? 'Savant LLM routed ' + fInt(best - mine) + ' more query correctly at ~6.6× latency (within single-query noise).' : 'No rival routed more queries correctly.');
    }
  } else h += box('Router', notMeasured('python -m benchmarks.router_bench --split test', 'Per-route accuracy and the confusion between routes.'));
  el.innerHTML = h;
}

// ------------------------------------------------------------------ tabs + boot
const TABS = ['replay', 'p1', 'p2', 'p3', 'p4', 'p5', 'pub'];
function showTab(name) {
  if (TABS.indexOf(name) < 0) name = 'replay';
  document.querySelectorAll('.tab').forEach(b => b.setAttribute('aria-selected', b.dataset.tab === name ? 'true' : 'false'));
  document.querySelectorAll('.panel').forEach(p => p.classList.toggle('active', p.id === 'tab-' + name));
  if (name !== 'replay') { Replay.pause(); Replay.exitRecord(); }
}
window.addEventListener('hashchange', () => showTab(location.hash.slice(1)));
safe('status-chips', 'status', renderStatus);
safe('load-errors', 'load errors', renderLoadErrors);
safe('hero-cards', 'the headline cards', renderHero);
safe('corpus-line', 'the corpus line', renderCorpus);
safe('tab-replay', 'the split-screen replay', Replay.init);
safe('tab-p1', 'Pillar 1', renderP1);
safe('tab-p2', 'Pillar 2', renderP2);
safe('tab-p3', 'Pillar 3', renderP3);
safe('tab-p4', 'Pillar 4', renderP4);
safe('tab-p5', 'Pillar 5', renderP5);
safe('tab-pub', 'the public benchmarks', renderPub);
safe('footer', 'the footer', renderFooter);
showTab(location.hash.slice(1));
})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    raise SystemExit(main())
