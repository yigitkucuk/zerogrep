"""Gate 2 - SubQ Snap 1.3 calibrated adjudicator + the router.

* `route_query`: picks the cheapest tool that can answer. A query that carries an ast-grep pattern goes
  to local `ast-grep` with no model call at all; otherwise one Snap `choice` call picks between local
  `rg` (literal lookup), `locate` (which files a change touches), `sweep` (every function a rule flags)
  and the warm whole-repository Savant call (history, architecture, impact).
* `adjudicate_findings`: ONE batched Snap call scores every verified finding for relevance
  (`rel_i`) and support (`sup_i`), invariant severity (`sev_i`, score) and a global
  `sufficient_evidence` abstention check. Low-probability findings are dropped; if the
  evidence is insufficient the brief abstains (competence-anchored calibration).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zerogrep.clients.snap import ChoiceAnswer, ScoreAnswer, SnapClient, choice, compact_state, noul, score
from zerogrep.config import (
    ADJ_RELEVANCE_MIN,
    ADJ_SUFFICIENT_MIN,
    ADJ_SUPPORT_MIN,
    ROUTER_LOCAL_CONFIDENCE,
    SNAP_MAX_QUESTIONS,
)
from zerogrep.tools.schemas import Adjudication, RouteInfo, VerifiedFinding

SEVERITY_LEVELS = ["Low", "Medium", "High", "Critical"]

ROUTES = ("local_rg", "ast_grep", "locate", "sweep", "savant_ram")
ROUTE_QUESTION = choice(
    "Which retrieval strategy should handle this coding-agent query about the repository?",
    {
        "local_rg": "A lookup: where one named symbol, file or exact string is defined or used - a plain text "
                    "search answers it",
        "locate": "A change to make (bug report, feature request, refactor, behaviour change): the need is WHICH "
                  "FILES have to be edited",
        "sweep": "An audit with no change requested: list EVERY existing function that matches a rule, property "
                 "or pattern described in words",
        "savant_ram": "A question to explain: why code is the way it is, its git history, the architecture, "
                      "unwritten invariants, or what else a change would break",
    },
)
_BARE = re.compile(r"^\s*[`'\"]?([A-Za-z_][\w.]*(?:/[\w.\-]+)*)[`'\"]?\s*[?.]?\s*$")
_COST_ORDER = ("locate", "sweep", "savant_ram")  # model-backed routes, cheapest first
PRIMITIVES_ROUTABLE = (
    "surgical_brief", "blast_radius", "check_invariants", "git_archaeology",
    "review_pr", "audit_security", "triage_commits", "hunt_bugs",
)
PRIMITIVE_QUESTION = choice(
    "If handled by whole-repository Savant Repo-RAM, which specialized ZeroGrep primitive best fits this task?",
    {
        "surgical_brief": "General architecture question or starting a task: minimal edit targets, callers, tests, and plan",
        "blast_radius": "Impact analysis: what callers, contracts, schemas, configs, or tests a diff or refactor will break",
        "check_invariants": "Negative-space convention check: what unwritten repository conventions a change omits or violates",
        "git_archaeology": "History question: why code is written this way, originating commits, or past bug fixes",
        "review_pr": "Code review of a pull request or current working-tree diff for bugs, security, races, or defects",
        "audit_security": "Whole-repo security vulnerability audit tracing attacker-reachable source-to-sink flows",
        "triage_commits": "Scan recent git commits for silent, unannounced high-severity security fixes (patchless window)",
        "hunt_bugs": "Autonomous whole-repo bug hunt with no hint: discover bugs contradicting docs, types, or standards",
    },
)


@dataclass
class AdjudicationOutcome:
    kept: list[VerifiedFinding]
    dropped: list[VerifiedFinding]
    info: Adjudication
    abstain: bool = False
    abstain_reason: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------------------
# Local rg fast path
# --------------------------------------------------------------------------------------
# An inline code span, Markdown (`x`) or reStructuredText (``x``): one line, and not the edge of a ``` fence (a
# fenced block is quoted output or config, not the thing being asked for).
_BACKTICK = re.compile(r"(?<!`)(?:``|`)(?!`)([^`\n]{2,120})(?:``|`)(?!`)")
# A quoted string: the quotes must not touch a word character on the outside, so the apostrophes of "where's" and
# "doesn't" do not open and close a "literal". A Python string prefix (r'..', b'..', f'..') may precede it.
_QUOTED = re.compile(r"(?<![\w\"'])(?:[rRbBfFuU]{1,2})?[\"']([^\"'\n]{2,120})[\"'](?![\w\"'])")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_\.]{2,}")
_STOP = {"where", "what", "which", "defined", "define", "find", "the", "function", "class", "method",
         "file", "does", "this", "that", "with", "from", "into", "typo", "fix", "rename", "show", "used",
         "call", "calls", "called", "how", "why", "when", "and", "for", "are", "is", "in", "of", "e.g", "i.e",
         "etc"}


def extract_literal(task: str) -> str | None:
    for pat in (_BACKTICK, _QUOTED):
        m = pat.search(task)
        if m:
            return m.group(1).strip()
    # A name at the end of a sentence carries the sentence's full stop: "Find parse_config." means parse_config.
    idents = [t for t in (raw.rstrip(".") for raw in _IDENT.findall(task)) if len(t) >= 3 and t.lower() not in _STOP]
    if not idents:
        return None
    # Prefer code-looking identifiers (snake_case, CamelCase, dotted).
    idents.sort(key=lambda t: (("_" in t) or ("." in t) or (t[:1].isupper() and t[1:] != t[1:].lower())),
                reverse=True)
    return idents[0]


_METAVAR = re.compile(r"\$\$?\$?[A-Z_][A-Z0-9_]*")
_SHELL_PATH = re.compile(r"\$[A-Z_][A-Z0-9_]*/")  # `$HOME/.config/app`: a variable used as a directory
_SHELL_WORD = re.compile(r"^(?:export|echo|cd|source|unset|sudo|env)\s")


def extract_pattern(task: str) -> str | None:
    """The ast-grep pattern a query carries, if any: a one-line backticked snippet with a $METAVARIABLE in it and
    some code around it. A snippet that is nothing but a metavariable (`$HOME`, `$VIRTUAL_ENV`) is an environment
    variable someone mentioned, and as a pattern it would match every node of every file; `$HOME/bin` and
    `export PATH=$PATH:/x` are shell, not patterns. A wrong guess here costs one local search: when ast-grep
    finds nothing the query goes to the model router."""
    for m in _BACKTICK.finditer(task):
        snippet = m.group(1).strip()
        if not _METAVAR.search(snippet) or not re.search(r"[A-Za-z0-9_]", _METAVAR.sub("", snippet)):
            continue
        if _SHELL_PATH.search(snippet) or _SHELL_WORD.match(snippet):
            continue
        return snippet
    return None


def local_ast_grep(root: Path, pattern: str, max_results: int = 50, extra_roots: dict[str, Path] | None = None,
                   timeout_s: float = 30.0) -> list[dict[str, Any]]:
    """Structural search with ast-grep (language inferred per file); returns {path, line, text} matches."""
    exe = shutil.which("ast-grep")
    results: list[dict[str, Any]] = []
    if not exe or not pattern.strip():
        return results
    roots = [("", Path(root))] + [(f"{k}/", Path(v)) for k, v in (extra_roots or {}).items()]
    for prefix, base in roots:
        if len(results) >= max_results:
            break
        try:
            proc = subprocess.run([exe, "run", "--pattern", pattern, "--json=stream", "."], cwd=base,
                                  capture_output=True, text=True, errors="replace", timeout=timeout_s)
        except (OSError, subprocess.SubprocessError):
            continue
        for line in proc.stdout.splitlines():
            if len(results) >= max_results:
                break
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            path = str(ev.get("file", "")).removeprefix("./")
            first = str(ev.get("lines", "")).split("\n")[0]
            results.append({"path": prefix + path, "text": first.rstrip()[:300],
                            "line": int(ev.get("range", {}).get("start", {}).get("line", 0)) + 1})
    return results


def local_rg(root: Path, literal: str, max_results: int = 50, extra_roots: dict[str, Path] | None = None,
             timeout_s: float = 10.0) -> list[dict[str, Any]]:
    """Fixed-string ripgrep (fallback: grep) over the repo; returns {path, line, text} matches."""
    results: list[dict[str, Any]] = []
    roots = [("", Path(root))] + [(f"{k}/", Path(v)) for k, v in (extra_roots or {}).items()]
    rg = shutil.which("rg")
    for prefix, base in roots:
        if len(results) >= max_results:
            break
        if rg:
            cmd = [rg, "--json", "-F", "-n", "--max-count", "20", "--max-columns", "300", "--", literal, "."]
        else:
            cmd = ["grep", "-rnF", "--exclude-dir=.git", "--exclude-dir=node_modules", "--", literal, "."]
        try:
            proc = subprocess.run(cmd, cwd=base, capture_output=True, text=True, errors="replace", timeout=timeout_s)
        except (OSError, subprocess.SubprocessError):
            continue
        for line in proc.stdout.splitlines():
            if len(results) >= max_results:
                break
            if rg:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("type") != "match":
                    continue
                d = ev["data"]
                path = d["path"].get("text", "")
                text = (d.get("lines") or {}).get("text", "")
                results.append({"path": prefix + path.removeprefix("./"), "line": d["line_number"],
                                "text": text.rstrip("\n")})
            else:
                parts = line.split(":", 2)
                if len(parts) == 3 and parts[1].isdigit():
                    results.append({"path": prefix + parts[0].removeprefix("./"), "line": int(parts[1]),
                                    "text": parts[2]})
    return results


# --------------------------------------------------------------------------------------
# Adjudicator
# --------------------------------------------------------------------------------------
class Adjudicator:
    def __init__(self, snap: SnapClient | None, relevance_min: float = ADJ_RELEVANCE_MIN,
                 support_min: float = ADJ_SUPPORT_MIN, sufficient_min: float = ADJ_SUFFICIENT_MIN,
                 local_confidence: float = ROUTER_LOCAL_CONFIDENCE) -> None:
        self.snap = snap
        self.relevance_min = relevance_min
        self.support_min = support_min
        self.sufficient_min = sufficient_min
        self.local_confidence = local_confidence

    # ---------------------------------------------------------------- router
    def route_query(self, task: str, repo_summary: str = "", *, patterns: bool = True) -> RouteInfo:
        """`patterns=False` skips the ast-grep shape rule: used after ast-grep itself found nothing."""
        # Layer 0 - the query's shape decides, no model call: a structural pattern, or nothing but one name.
        if patterns and extract_pattern(task) and shutil.which("ast-grep"):
            return RouteInfo(route="ast_grep", confidence=1.0, used_snap=False,
                             reason="the query carries an ast-grep pattern")
        bare = _BARE.match(task)
        if bare and len(bare.group(1)) >= 3:
            return RouteInfo(route="local_rg", fallback="locate", confidence=1.0, used_snap=False,
                             reason="the query is a single name: exact search first")
        if self.snap is None:
            return RouteInfo(route="savant_ram", used_snap=False,
                             reason="Snap unavailable; defaulting to warm Repo-RAM")
        state = {"task": task, "repository": repo_summary[:4000]}
        t0 = time.perf_counter()
        try:
            resp = self.snap.decide(state, {"route": ROUTE_QUESTION, "primitive": PRIMITIVE_QUESTION}, tag="route")
        except Exception as e:  # router failure must never block the agent
            return RouteInfo(route="savant_ram", used_snap=False, reason=f"Snap router error: {e}"[:300])
        ans = resp.answers.get("route")
        pans = resp.answers.get("primitive")
        picked_prim = pans.choice if (isinstance(pans, ChoiceAnswer) and pans.choice in PRIMITIVES_ROUTABLE) else None
        if not isinstance(ans, ChoiceAnswer):  # a reply without the answer is a router failure like any other
            return RouteInfo(route="savant_ram", used_snap=True, latency_s=round(time.perf_counter() - t0, 4),
                             reason="Snap router reply carried no route; defaulting to warm Repo-RAM")
        # Layer 1 - Snap's calibrated choice. Layer 2 - cheapest-first: exact search is free and checks itself
        # (no match -> `fallback`), so it only needs to be the likeliest route; `fallback` is the likeliest
        # model-backed route, and among near-ties the cheaper one.
        probs = {k: float(v) for k, v in (ans.probabilities or {}).items() if k in ROUTES}
        conf = ans.confidence if ans.confidence is not None else probs.get(ans.choice)
        route = ans.choice
        reason = "Snap choice"
        backed = sorted(_COST_ORDER, key=lambda r: (-round(probs.get(r, 0.0), 1), _COST_ORDER.index(r)))
        fallback = backed[0] if probs else "savant_ram"
        if route == "local_rg" and (conf is None or conf < self.local_confidence):
            route, reason = fallback, f"local_rg confidence {conf} < {self.local_confidence}; took {fallback}"
        if route not in ("local_rg", "locate", "sweep", "savant_ram"):
            route, reason = "savant_ram", f"unknown route {ans.choice!r}; escalated"
        return RouteInfo(route=route, fallback=fallback if route == "local_rg" else "savant_ram", confidence=conf,
                         probabilities=ans.probabilities, used_snap=True,
                         latency_s=round(time.perf_counter() - t0, 4), reason=reason,
                         primitive=picked_prim if route == "savant_ram" else None)

    # ---------------------------------------------------------------- findings
    def adjudicate_findings(self, task: str, findings: list[VerifiedFinding], primitive: str = "",
                            score_severity: bool = False) -> AdjudicationOutcome:
        if self.snap is None:
            return AdjudicationOutcome(findings, [], Adjudication(adjudicated=False, kept_findings=len(findings),
                                                                  note="Snap unavailable; Gate 2 skipped"))
        per_item = 3 if score_severity else 2
        max_items = (SNAP_MAX_QUESTIONS - 1) // per_item
        items = findings[:max_items]
        overflow = findings[max_items:]
        state_items = []
        questions: dict[str, dict[str, Any]] = {}
        for i, f in enumerate(items):
            ev = []
            for c in f.citations[:3]:
                ev.append({"location": f"{c.file}:{c.start_line}-{c.end_line}",
                           "snippet": (c.snippet or c.quote or "")[:2500]})
            state_items.append({"id": f"i{i}", "kind": f.kind, "claim": f.claim,
                                "detail": f.detail[:600], "commits": f.commits[:5], "evidence": ev})
            questions[f"rel_{i}"] = noul(
                f"Consider item i{i} in state.items. Is it directly required to answer or fix the task?",
                "Direct dependency, caller, invariant, test or edit target for the task",
                "Tangential, generic or unrelated to the task")
            questions[f"sup_{i}"] = noul(
                f"Consider item i{i} in state.items. Does its quoted evidence actually support its claim?",
                "The verbatim evidence substantiates the claim",
                "The evidence is missing, unrelated, or contradicts the claim")
            if score_severity:
                questions[f"sev_{i}"] = score(
                    f"Consider item i{i} in state.items. How severe is this invariant risk if shipped?",
                    SEVERITY_LEVELS)
        questions["sufficient_evidence"] = noul(
            "Taken together, do the verified items provide sufficient evidence to answer the task?",
            "Sufficient grounded evidence to act on",
            "Evidence is insufficient; the repository may not contain what the task asks about")
        state = compact_state({"task": task, "primitive": primitive, "items": state_items})
        t0 = time.perf_counter()
        try:
            resp = self.snap.decide(state, questions, tag=f"adjudicate:{primitive}")
        except Exception as e:
            return AdjudicationOutcome(findings, [], Adjudication(adjudicated=False, kept_findings=len(findings),
                                                                  note=f"Snap error; Gate 2 skipped: {e}"[:300]))
        kept, dropped = [], []
        for i, f in enumerate(items):
            rel = resp.noul(f"rel_{i}")
            sup = resp.noul(f"sup_{i}")
            f.relevance = round(rel, 4) if rel is not None else None
            f.support = round(sup, 4) if sup is not None else None
            sev = resp.answers.get(f"sev_{i}")
            if isinstance(sev, ScoreAnswer):
                f.severity_score = round(sev.score, 3)
                f.severity = sev.label if sev.legend else SEVERITY_LEVELS[
                    max(0, min(len(SEVERITY_LEVELS) - 1, int(round(sev.score))))]
            if (rel is not None and rel < self.relevance_min) or (sup is not None and sup < self.support_min):
                dropped.append(f)
            else:
                kept.append(f)
        kept += overflow  # beyond one Snap batch: keep (already Gate-1 verified)
        sufficient = resp.noul("sufficient_evidence")
        max_rel = max((f.relevance for f in kept if f.relevance is not None), default=0.0)
        strong_findings = sum(
            1 for f in kept
            if f.relevance is not None and f.relevance >= 0.60
            and f.support is not None and f.support >= 0.60
        )
        low_sufficient = sufficient is not None and sufficient < self.sufficient_min
        abstain = len(kept) == 0 or (low_sufficient and max_rel < 0.70 and strong_findings < 2)
        info = Adjudication(adjudicated=True, sufficient_evidence=round(sufficient, 4) if sufficient is not None
                            else None, dropped_findings=len(dropped), kept_findings=len(kept),
                            snap_latency_s=round(time.perf_counter() - t0, 4), snap_cost_usd=resp.cost_usd)
        if not abstain:
            reason = ""
        elif len(kept) == 0:
            reason = (
                f"no grounded findings survived adjudication (Snap 1.3 sufficient_evidence={sufficient:.2f} < {self.sufficient_min})"
                if low_sufficient and sufficient is not None
                else "no grounded findings survived Snap 1.3 adjudication"
            )
        else:
            reason = (
                f"Snap 1.3 sufficient_evidence={sufficient:.2f} < {self.sufficient_min} "
                f"(max_rel={max_rel:.2f}, strong={strong_findings})"
            )
        return AdjudicationOutcome(kept, dropped, info, abstain=abstain, abstain_reason=reason,
                                   raw={k: v.model_dump() for k, v in resp.answers.items()})

    def abstention_check(self, task: str, answer_summary: str, evidence: list[dict[str, Any]]) -> float | None:
        """Standalone `sufficient_evidence` probability (used by the Pillar-2 abstention ablation)."""
        if self.snap is None:
            return None
        q = {"sufficient_evidence": noul(
            "Does the evidence show the repository genuinely contains what the task asks about?",
            "The repository contains grounded evidence for the task",
            "The task refers to something absent from this repository")}
        resp = self.snap.decide(compact_state({"task": task, "answer": answer_summary[:4000],
                                               "evidence": evidence[:40]}), q, tag="abstention")
        return resp.noul("sufficient_evidence")
