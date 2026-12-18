"""Strict JSON Schemas (SubQ structured outputs) + Pydantic models for ZeroGrep's primitives.

SubQ strict-mode rules: every object sets `additionalProperties: false` and lists every
property in `required`. Optional values are expressed as empty strings / empty arrays.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from zerogrep.verify.grounding import GroundingStats, VerifiedCitation


def _obj(props: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def _str(desc: str = "") -> dict[str, Any]:
    return {"type": "string", "description": desc} if desc else {"type": "string"}


def _enum(values: list[str], desc: str = "") -> dict[str, Any]:
    d: dict[str, Any] = {"type": "string", "enum": values}
    if desc:
        d["description"] = desc
    return d


CITATION_SCHEMA = _obj(
    {
        "file": _str("Path exactly as shown in <file path=...> (extra repos keep their name prefix)."),
        "start_line": {"type": "integer", "description": "1-based first line in the CURRENT file."},
        "end_line": {"type": "integer", "description": "1-based last line in the CURRENT file."},
        "symbol": _str("Enclosing function/class/constant name, or empty string."),
        "quote": _str("One or more lines copied verbatim from the file, WITHOUT the 'N| ' prefix."),
        "why": _str("One sentence: why this location matters."),
    }
)


def _finding(kinds: list[str], extra: dict[str, Any] | None = None) -> dict[str, Any]:
    props: dict[str, Any] = {
        "kind": _enum(kinds),
        "claim": _str("Concrete, falsifiable statement."),
        "detail": _str("Supporting reasoning; may be empty."),
        "commits": {"type": "array", "items": _str("Commit hash from T4_GIT_HISTORY.")},
        "citations": {"type": "array", "items": CITATION_SCHEMA},
    }
    props.update(extra or {})
    return _obj(props)


def _brief_schema(kinds: list[str], finding_extra: dict[str, Any] | None = None,
                  top_extra: dict[str, Any] | None = None) -> dict[str, Any]:
    props: dict[str, Any] = {
        "abstain": {"type": "boolean"},
        "abstain_reason": _str("Why the repository lacks sufficient evidence; empty if not abstaining."),
        "summary": _str("3-6 sentence answer for a coding agent."),
        "findings": {"type": "array", "items": _finding(kinds, finding_extra)},
        "plan_steps": {"type": "array", "items": _str()},
    }
    props.update(top_extra or {})
    return _obj(props)


SURGICAL_BRIEF_SCHEMA = _brief_schema(
    ["edit_target", "preserve", "test", "caller", "callee", "invariant", "config", "doc", "history"]
)
VERIFY_CHANGE_SCHEMA = _brief_schema(
    ["overreach", "parity_gap", "invariant_risk", "missing_test", "ok"],
    top_extra={"verdict": _enum(["pass", "revise"]), "recommended_tests": {"type": "array", "items": _str()}},
)
BLAST_RADIUS_SCHEMA = _brief_schema(
    ["caller", "contract", "schema", "config", "doc", "test", "cross_repo", "other"],
    finding_extra={"likely_breaks": {"type": "boolean"}},
    top_extra={"risk_level": _enum(["low", "medium", "high", "critical"])},
)
INVARIANTS_SCHEMA = _brief_schema(
    ["invariant"],
    finding_extra={
        "invariant": _str("The unwritten rule the rest of the codebase obeys."),
        "status": _enum(["violated", "omitted", "satisfied"]),
    },
)
ARCHAEOLOGY_SCHEMA = _brief_schema(["origin", "bugfix", "workaround", "regression_risk", "rationale"])

SCHEMAS: dict[str, tuple[str, dict[str, Any]]] = {
    "surgical_brief": ("zerogrep_surgical_brief", SURGICAL_BRIEF_SCHEMA),
    "blast_radius": ("zerogrep_blast_radius", BLAST_RADIUS_SCHEMA),
    "check_invariants": ("zerogrep_check_invariants", INVARIANTS_SCHEMA),
    "git_archaeology": ("zerogrep_git_archaeology", ARCHAEOLOGY_SCHEMA),
    "verify_change": ("zerogrep_verify_change", VERIFY_CHANGE_SCHEMA),
}

# Shared by every Pillar-2 arm so localization is compared on identical output contracts.
LOCALIZATION_SCHEMA = _obj(
    {
        "abstain": {"type": "boolean"},
        "abstain_reason": _str(),
        "files": {
            "type": "array",
            "items": _obj(
                {
                    "file": _str("Repository-relative path of a file that must change."),
                    "role": _enum(["source", "test", "doc", "config", "other"]),
                    "why": _str(),
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                    "quote": _str("Verbatim line(s) from the current file at that location."),
                }
            ),
        },
    }
)


# --------------------------------------------------------------------------------------
# Output models (what MCP clients / the CLI receive)
# --------------------------------------------------------------------------------------
class VerifiedFinding(BaseModel):
    kind: str
    claim: str
    detail: str = ""
    citations: list[VerifiedCitation] = Field(default_factory=list)
    commits: list[str] = Field(default_factory=list)
    status: str | None = None
    invariant: str | None = None
    likely_breaks: bool | None = None
    relevance: float | None = None
    support: float | None = None
    severity: str | None = None
    severity_score: float | None = None


class RouteInfo(BaseModel):
    route: str
    fallback: str = "savant_ram"  # where to go next if this route comes back empty-handed
    confidence: float | None = None
    probabilities: dict[str, float] = Field(default_factory=dict)
    used_snap: bool = False
    latency_s: float = 0.0
    reason: str = ""
    primitive: str | None = None  # optional specialized Savant primitive when route == "savant_ram"


class Adjudication(BaseModel):
    adjudicated: bool = False
    sufficient_evidence: float | None = None
    dropped_findings: int = 0
    kept_findings: int = 0
    snap_latency_s: float = 0.0
    snap_cost_usd: float = 0.0
    note: str = ""


class CallUsage(BaseModel):
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cache_hit_pct: float = 0.0
    latency_s: float = 0.0
    ttft_s: float | None = None
    cost_usd: float = 0.0
    uncached_equivalent_usd: float = 0.0


class OmniscientBrief(BaseModel):
    primitive: str
    task: str
    abstained: bool = False
    abstain_reason: str = ""
    summary: str = ""
    risk_level: str | None = None
    verdict: str | None = None
    findings: list[VerifiedFinding] = Field(default_factory=list)
    plan_steps: list[str] = Field(default_factory=list)
    related_tests: list[str] = Field(default_factory=list)
    quarantined: list[VerifiedCitation] = Field(default_factory=list)
    grounding: GroundingStats = Field(default_factory=GroundingStats)
    adjudication: Adjudication = Field(default_factory=Adjudication)
    route: RouteInfo | None = None
    usage: CallUsage = Field(default_factory=CallUsage)
    cache: dict[str, Any] = Field(default_factory=dict)
    local_matches: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def citations(self) -> list[VerifiedCitation]:
        return [c for f in self.findings for c in f.citations]

    def to_markdown(self, max_chars: int = 32_000) -> str:
        out: list[str] = [f"## ZeroGrep · {self.primitive}"]
        if self.route:
            conf = f" (p={self.route.confidence:.2f})" if self.route.confidence is not None else ""
            out.append(f"_route: {self.route.route}{conf}_")
        if self.local_matches:
            tool = "ast-grep" if self.route and self.route.route == "ast_grep" else "rg"
            out.append(f"### Local `{tool}` matches")
            for m in self.local_matches[:40]:
                out.append(f"- `{m['path']}:{m['line']}` {m['text'][:160]}")
            return "\n".join(out)
        if self.abstained:
            out.append(f"**ABSTAINED** - {self.abstain_reason or 'insufficient evidence in repository'}")
        if self.summary:
            out.append(self.summary)
        if self.risk_level:
            out.append(f"**Risk level:** {self.risk_level}")
        if self.verdict:
            out.append(f"**Verdict:** {self.verdict}")
        for i, f in enumerate(self.findings, 1):
            tags = [f.kind]
            if f.status:
                tags.append(f.status)
            if f.severity:
                tags.append(f"severity={f.severity}")
            if f.likely_breaks:
                tags.append("likely-breaks")
            if f.relevance is not None:
                tags.append(f"rel={f.relevance:.2f}")
            out.append(f"\n### {i}. [{', '.join(tags)}] {f.claim}")
            if f.invariant:
                out.append(f"_Invariant:_ {f.invariant}")
            if f.detail:
                out.append(f.detail)
            if f.commits:
                out.append("Commits: " + ", ".join(f"`{h[:12]}`" for h in f.commits))
            for c in f.citations:
                mark = "" if c.status == "EXACT" else f" ({c.status.lower()} from {c.original_start})"
                sym = f" `{c.symbol}`" if c.symbol else ""
                out.append(f"- `{c.file}:{c.start_line}-{c.end_line}`{sym}{mark} - {c.why}")
                if c.snippet:
                    out.append("```\n" + c.snippet + "\n```")
        if self.plan_steps:
            out.append("\n### Plan")
            out += [f"{i}. {s}" for i, s in enumerate(self.plan_steps, 1)]
        if self.related_tests:
            out.append("\n### Existing tests to run")
            out += [f"- `{t}`" for t in self.related_tests]
        if self.primitive == "surgical_brief" and not self.abstained:
            out.append(
                "\n_Workflow: edit directly from the verbatim disk snippets above (do not re-read lines already shown) "
                "-> run the listed existing tests -> call `zerogrep_verify_change` before finishing._"
            )
        g = self.grounding
        out.append(
            f"\n_Gate 1: {g.exact} exact, {g.shifted} re-anchored, {g.stripped} ungrounded citations stripped"
            f" · Gate 2: {'Snap-adjudicated' if self.adjudication.adjudicated else 'not adjudicated'}"
            f" · cache hit {self.usage.cache_hit_pct:.1f}% · ${self.usage.cost_usd:.4f}_"
        )
        text = "\n".join(out)
        return text if len(text) <= max_chars else text[: max_chars - 20] + "\n…[truncated]"
