"""Deterministic 5-tier canonical packer.

Produces a byte-stable snapshot of one or more repositories:

    T1_MANIFEST_DOCS  directory tree + README/docs/CI/manifest files
    T2_SOURCE         source files (lexicographic POSIX paths)
    T3_TESTS          test files (lexicographic)
    T4_GIT_HISTORY    last N non-merge commits, oldest -> newest, with stat + key diff lines
    T5_EXTRA_REPOS    sibling/dependency repositories under <repo name="..."> prefixes

Zero non-determinism: no timestamps, random IDs or absolute paths ever enter the snapshot,
so the same tree always yields the same `base_sha256`. Budget trimming is deterministic too
(oldest commits -> largest tests -> largest prose docs -> largest extra-repo files) and is
recorded out-of-band in the PackManifest.
"""

from __future__ import annotations

import hashlib
import html
import re
import subprocess
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, Field

from zerogrep.config import (
    DEFAULT_MAX_COMMITS,
    DEFAULT_MAX_CONTEXT_TOKENS,
    HARD_MAX_CONTEXT_TOKENS,
    MAX_DIFF_LINE_CHARS,
    MAX_DIFF_LINES_PER_COMMIT,
)
from zerogrep.packer.secrets import (
    ScanReport,
    list_repo_files,
    read_text_file,
    redact_secrets,
    to_lines,
)
from zerogrep.tokens import TokenCounter

T1, T2, T3, T4, T5 = "T1_MANIFEST_DOCS", "T2_SOURCE", "T3_TESTS", "T4_GIT_HISTORY", "T5_EXTRA_REPOS"
TIERS = (T1, T2, T3, T4, T5)

DOC_EXTS = frozenset({".md", ".rst", ".txt", ".adoc", ".markdown", ".mdx"})
MANIFEST_NAMES = frozenset(
    {
        "pyproject.toml", "setup.py", "setup.cfg", "package.json", "Cargo.toml", "go.mod", "Makefile",
        "Dockerfile", "tox.ini", "noxfile.py", "mkdocs.yml", "mkdocs.yaml", "tsconfig.json",
        ".pre-commit-config.yaml", "pom.xml", "build.gradle", "Gemfile", "requirements.txt",
        "CMakeLists.txt", "justfile", "pdm.toml", "hatch.toml", "MANIFEST.in", "codecov.yml",
    }
)
TEST_DIRS = frozenset({"tests", "test", "__tests__", "spec", "specs"})
TEST_FILE_RE = re.compile(
    r"^(test_.*\.py|.*_test\.py|conftest\.py|.*_test\.go|.*\.(test|spec)\.[cm]?[jt]sx?|.*Test\.java|.*_spec\.rb)$"
)
CODE_EXTS = frozenset(
    {
        ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".go", ".rs",
        ".java", ".kt", ".scala", ".rb", ".php", ".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp",
        ".hxx", ".cs", ".swift", ".m", ".sh", ".sql", ".lua", ".pyx", ".pxd", ".vue", ".svelte",
        ".astro", ".zig", ".ex", ".exs", ".erl", ".hs", ".sol", ".tf", ".tfvars", ".proto",
        ".graphql", ".gql",
    }
)
DATA_EXTS = frozenset({".json", ".jsonl", ".ndjson", ".csv", ".tsv", ".svg", ".geojson", ".har"})
DEFAULT_MAX_DATA_FILE_BYTES = 32_768


# --------------------------------------------------------------------------------------
# Config & manifest
# --------------------------------------------------------------------------------------
@dataclass
class ExtraRepo:
    name: str
    path: Path
    max_commits: int = 0
    exclude_globs: tuple[str, ...] = ()


@dataclass
class PackConfig:
    root: Path
    repo_name: str | None = None
    max_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS
    max_commits: int = DEFAULT_MAX_COMMITS
    exclude_globs: tuple[str, ...] = ()
    extra_repos: list[ExtraRepo] = field(default_factory=list)
    include_git_history: bool = True
    history_code_commits_only: bool = True
    max_diff_lines_per_commit: int = MAX_DIFF_LINES_PER_COMMIT
    max_diff_line_chars: int = MAX_DIFF_LINE_CHARS
    max_data_file_bytes: int = DEFAULT_MAX_DATA_FILE_BYTES

    def __post_init__(self) -> None:
        self.root = Path(self.root).resolve()
        self.max_tokens = min(int(self.max_tokens), HARD_MAX_CONTEXT_TOKENS)
        if not self.repo_name:
            self.repo_name = self.root.name

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": str(self.root), "repo_name": self.repo_name, "max_tokens": self.max_tokens,
            "max_commits": self.max_commits, "exclude_globs": list(self.exclude_globs),
            "include_git_history": self.include_git_history,
            "history_code_commits_only": self.history_code_commits_only,
            "max_data_file_bytes": self.max_data_file_bytes,
            "extra_repos": [{"name": e.name, "path": str(e.path), "max_commits": e.max_commits,
                             "exclude_globs": list(e.exclude_globs)} for e in self.extra_repos],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> PackConfig:
        return cls(
            root=Path(d["root"]), repo_name=d.get("repo_name"),
            max_tokens=d.get("max_tokens", DEFAULT_MAX_CONTEXT_TOKENS),
            max_commits=d.get("max_commits", DEFAULT_MAX_COMMITS),
            exclude_globs=tuple(d.get("exclude_globs", ())),
            include_git_history=d.get("include_git_history", True),
            history_code_commits_only=d.get("history_code_commits_only", True),
            max_data_file_bytes=d.get("max_data_file_bytes", DEFAULT_MAX_DATA_FILE_BYTES),
            extra_repos=[ExtraRepo(e["name"], Path(e["path"]), e.get("max_commits", 0),
                                   tuple(e.get("exclude_globs", ()))) for e in d.get("extra_repos", [])],
        )


class PackManifest(BaseModel):
    """Out-of-band description of a pack. Never embedded in the prompt prefix."""

    repo_name: str
    base_commit: str | None = None
    sha256: str
    est_tokens: int
    raw_tokens: int
    multiplier: float
    max_tokens: int
    tiers: dict[str, dict[str, int]] = Field(default_factory=dict)
    commits_included: int = 0
    dropped: dict[str, Any] = Field(default_factory=dict)
    scan: dict[str, Any] = Field(default_factory=dict)
    extra_repos: dict[str, dict[str, Any]] = Field(default_factory=dict)
    excluded_paths: list[str] = Field(default_factory=list)


@dataclass
class PackResult:
    body: str
    sha256: str
    manifest: PackManifest
    files: dict[str, str]  # snapshot path -> processed (redacted, normalized) content

    @property
    def base_message(self) -> str:
        return wrap_base_snapshot(self.body, self.sha256)


class PackBudgetError(RuntimeError):
    pass


# --------------------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------------------
def classify(rel: str) -> str:
    p = PurePosixPath(rel)
    name = p.name
    parts = [x.lower() for x in p.parts[:-1]]
    if TEST_FILE_RE.match(name) or any(x in TEST_DIRS for x in parts):
        return T3
    if name in MANIFEST_NAMES or name.startswith(("requirements", "README", "CHANGELOG", "CONTRIBUTING",
                                                  "ARCHITECTURE", "SECURITY", "LICENSE")):
        return T1
    if parts and parts[0] in (".github", ".circleci", ".gitlab") or name in (".gitlab-ci.yml", ".travis.yml"):
        return T1
    if p.suffix.lower() in DOC_EXTS:
        return T1
    if parts and parts[0] in ("docs", "doc") and p.suffix.lower() not in CODE_EXTS:
        return T1
    return T2


def is_prose_doc(rel: str) -> bool:
    return PurePosixPath(rel).suffix.lower() in DOC_EXTS


def is_code(rel: str) -> bool:
    return PurePosixPath(rel).suffix.lower() in CODE_EXTS


# --------------------------------------------------------------------------------------
# Rendering helpers
# --------------------------------------------------------------------------------------
def _attr(v: str) -> str:
    return html.escape(v, quote=True)


def render_file(path: str, tier_label: str, content: str) -> str:
    lines = to_lines(content)
    body = "\n".join(f"{i}| {line}" for i, line in enumerate(lines, 1))
    sep = "\n" if body else ""
    return f'<file path="{_attr(path)}" tier="{tier_label}" lines="{len(lines)}">\n{body}{sep}</file>\n'


def render_tree(paths: list[str]) -> str:
    """Compact deterministic directory listing: one line per directory."""
    by_dir: dict[str, list[str]] = defaultdict(list)
    for p in paths:
        pp = PurePosixPath(p)
        by_dir[pp.parent.as_posix()].append(pp.name)
    out = ["<directory_tree>"]
    for d in sorted(by_dir):
        names = sorted(by_dir[d])
        label = "./" if d == "." else d + "/"
        out.append(f"{label} ({len(names)}): " + ", ".join(names))
    out.append("</directory_tree>\n")
    return "\n".join(out)


def wrap_base_snapshot(body: str, sha: str) -> str:
    return f'<base_snapshot sha256="{sha}">\n{body}</base_snapshot>'


_FILE_OPEN = re.compile(r'^<file path="([^"]*)" tier="[^"]*" lines="\d+">$')
_NUM_LINE = re.compile(r"^\d+\| ?(.*)$", re.S)


def parse_snapshot_files(text: str) -> dict[str, str]:
    """Recover {path: content} from a rendered snapshot (inverse of render_file)."""
    files: dict[str, str] = {}
    cur: str | None = None
    buf: list[str] = []
    in_history = False
    for line in text.split("\n"):
        if cur is None:
            if line in (f"<{T4}>", "<repo_history>"):
                in_history = True
                continue
            if line in (f"</{T4}>", "</repo_history>"):
                in_history = False
                continue
            if in_history:
                continue
            m = _FILE_OPEN.match(line)
            if m:
                cur = html.unescape(m.group(1))
                buf = []
            continue
        if line == "</file>":
            files[cur] = "\n".join(buf)
            cur = None
            continue
        m = _NUM_LINE.match(line)
        buf.append(m.group(1) if m else line)
    return files


def content_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------------------
# Scanning
# --------------------------------------------------------------------------------------
def scan_repo(root: Path, exclude_globs: tuple[str, ...] = (), prefix: str = "",
              max_data_file_bytes: int = DEFAULT_MAX_DATA_FILE_BYTES) -> tuple[dict[str, str], ScanReport]:
    """Read every packable file under `root` -> {prefix+relpath: processed text}."""
    report = ScanReport()
    resolved_root = Path(root).resolve()
    rels, skipped = list_repo_files(resolved_root, exclude_globs)
    report.skipped.update(skipped)
    files: dict[str, str] = {}
    for rel in rels:
        text, reason = read_text_file(resolved_root / rel, root=resolved_root)
        if reason:
            report.skipped[reason] += 1
            continue
        assert text is not None
        pp = PurePosixPath(rel)
        if (max_data_file_bytes > 0 and pp.suffix.lower() in DATA_EXTS and pp.name not in MANIFEST_NAMES
                and len(text.encode("utf-8")) > max_data_file_bytes):
            report.skipped["bulk_data"] += 1
            continue
        text, red = redact_secrets(text)
        report.redactions.update(red)
        key = f"{prefix}{rel}"
        files[key] = text
        report.included.append(key)
    return files, report


def scan_tree(config: PackConfig) -> tuple[dict[str, str], dict[str, ScanReport]]:
    """Scan the primary repo and all extra repos with identical rules (used by the delta tail)."""
    files, rep = scan_repo(config.root, config.exclude_globs, max_data_file_bytes=config.max_data_file_bytes)
    reports = {config.repo_name or "primary": rep}
    for extra in config.extra_repos:
        ef, er = scan_repo(Path(extra.path), extra.exclude_globs, prefix=f"{extra.name}/",
                           max_data_file_bytes=config.max_data_file_bytes)
        files.update(ef)
        reports[extra.name] = er
    return files, reports


# --------------------------------------------------------------------------------------
# Git history
# --------------------------------------------------------------------------------------
def git_head(root: Path) -> str | None:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True,
                              text=True, check=True, timeout=30).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _git(root: Path, args: list[str], timeout: int = 600) -> str:
    return subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=root, capture_output=True,
                          check=True, timeout=timeout).stdout.decode("utf-8", errors="replace")


def collect_commits(root: Path, max_commits: int, code_only: bool = True,
                    max_diff_lines: int = MAX_DIFF_LINES_PER_COMMIT,
                    max_line_chars: int = MAX_DIFF_LINE_CHARS) -> list[dict[str, Any]]:
    """Last `max_commits` non-merge commits (oldest -> newest) with numstat + key diff lines."""
    if max_commits <= 0 or not (root / ".git").exists():
        return []
    try:
        scan_n = max_commits * (8 if code_only else 1)
        log = _git(root, ["log", "--no-merges", f"-n{scan_n}", "--date=short", "--no-color",
                          "--format=%x1e%H%x1f%ad%x1f%s%x1f%b%x1f", "--numstat"])
    except (OSError, subprocess.SubprocessError):
        return []
    commits: list[dict[str, Any]] = []
    for rec in log.split("\x1e"):
        if not rec.strip():
            continue
        parts = rec.split("\x1f")
        if len(parts) < 5:
            continue
        h, date, subject, body, rest = parts[0].strip(), parts[1], parts[2], parts[3], parts[4]
        stat = []
        for line in rest.strip().splitlines():
            cols = line.split("\t")
            if len(cols) == 3:
                stat.append((cols[2], cols[0], cols[1]))
        if code_only and stat and all(is_prose_doc(p) or classify(p) == T1 for p, _, _ in stat):
            continue
        commits.append({"hash": h, "date": date, "subject": subject.strip(), "body": body.strip(),
                        "stat": stat})
        if len(commits) >= max_commits:
            break
    commits.reverse()  # oldest -> newest
    _attach_key_diffs(root, commits, max_diff_lines, max_line_chars)
    return commits


def _attach_key_diffs(root: Path, commits: list[dict[str, Any]], max_lines: int, max_chars: int) -> None:
    if not commits or max_lines <= 0:
        return
    by_hash = {c["hash"]: c for c in commits}
    pathspec = [".", ":(exclude,glob)**/*.md", ":(exclude,glob)**/*.rst", ":(exclude,glob)**/*.txt",
                ":(exclude,glob)**/*.lock", ":(exclude,glob)**/*.svg", ":(exclude,glob)**/*.json",
                ":(exclude,glob)**/.env", ":(exclude,glob)**/.env.*", ":(exclude,glob)**/*.pem",
                ":(exclude,glob)**/*.key", ":(exclude,glob)**/*.tfstate", ":(exclude,glob)**/*.tfstate.*",
                ":(exclude,glob)**/*.p12", ":(exclude,glob)**/*.pfx", ":(exclude,glob)**/*.keystore",
                ":(exclude,glob)**/*.jks", ":(exclude,glob)**/id_rsa*", ":(exclude,glob)**/id_ed25519*",
                ":(exclude,glob)**/.npmrc", ":(exclude,glob)**/.pypirc", ":(exclude,glob)**/.netrc"]
    hashes = [c["hash"] for c in commits]
    for i in range(0, len(hashes), 100):
        try:
            out = _git(root, ["show", "--no-color", "--no-ext-diff", "--unified=0", "--format=%x1e%H",
                              *hashes[i : i + 100], "--", *pathspec])
        except (OSError, subprocess.SubprocessError):
            continue
        for rec in out.split("\x1e"):
            if not rec.strip():
                continue
            h, _, patch = rec.partition("\n")
            c = by_hash.get(h.strip())
            if c is None:
                continue
            per_file: list[tuple[int, str, list[str]]] = []
            cur_file, cur_lines = None, []
            for line in patch.split("\n"):
                if line.startswith("diff --git "):
                    if cur_file is not None:
                        per_file.append((_diff_priority(cur_file), cur_file, cur_lines))
                    m = re.match(r"diff --git a/(.*) b/(.*)$", line)
                    cur_file, cur_lines = (m.group(2) if m else line[11:]), []
                elif (cur_file is not None and line[:1] in "+-" and not line.startswith(("+++", "---"))
                      and line[1:].strip()):
                    cur_lines.append(line[:max_chars] + ("…" if len(line) > max_chars else ""))
            if cur_file is not None:
                per_file.append((_diff_priority(cur_file), cur_file, cur_lines))
            per_file.sort(key=lambda t: (t[0], t[1]))
            budget = max_lines
            chunks = []
            for _, fname, lines in per_file:
                if budget <= 0 or not lines:
                    continue
                take = lines[:budget]
                budget -= len(take)
                chunks.append(f"@ {fname}\n" + "\n".join(take))
            c["key_diff"] = "\n".join(chunks)


def _diff_priority(path: str) -> int:
    t = classify(path)
    return {T2: 0, T3: 1, T1: 2}.get(t, 3)


def render_commit(c: dict[str, Any]) -> str:
    subject, _ = redact_secrets(c["subject"])
    body = c["body"]
    if len(body) > 1200:
        body = body[:1200] + "…"
    body, _ = redact_secrets(body)
    stat_lines = []
    for path, add, rem in c["stat"][:40]:
        stat_lines.append(f" {path} +{add} -{rem}")
    if len(c["stat"]) > 40:
        stat_lines.append(f" … {len(c['stat']) - 40} more files")
    parts = [f'<commit hash="{c["hash"][:12]}" date="{c["date"]}">', subject]
    if body:
        parts.append(body)
    if stat_lines:
        parts.append("stat:\n" + "\n".join(stat_lines))
    if c.get("key_diff"):
        key_diff, _ = redact_secrets(c["key_diff"])
        parts.append("key_diff:\n" + key_diff)
    parts.append("</commit>\n")
    return "\n".join(parts)


# --------------------------------------------------------------------------------------
# Packing
# --------------------------------------------------------------------------------------
@dataclass
class _Unit:
    tier: str
    key: str
    text: str
    raw: int
    kind: str  # "file" | "commit" | "frame"
    order: int = 0
    group: str = ""  # repo name for T5


def pack(config: PackConfig, counter: TokenCounter | None = None) -> PackResult:
    counter = counter or TokenCounter()
    primary_files, primary_report = scan_repo(config.root, config.exclude_globs,
                                              max_data_file_bytes=config.max_data_file_bytes)
    extra_scans = []
    for extra in config.extra_repos:
        ef, er = scan_repo(Path(extra.path), extra.exclude_globs, prefix=f"{extra.name}/",
                           max_data_file_bytes=config.max_data_file_bytes)
        extra_scans.append((extra, ef, er))

    units: list[_Unit] = []
    tiers_files: dict[str, list[str]] = {T1: [], T2: [], T3: []}
    for path in sorted(primary_files):
        tiers_files[classify(path)].append(path)
    label = {T1: "docs", T2: "source", T3: "test"}
    for tier in (T1, T2, T3):
        for path in tiers_files[tier]:
            text = render_file(path, label[tier], primary_files[path])
            units.append(_Unit(tier, path, text, counter.raw(text), "file"))

    commits = collect_commits(config.root, config.max_commits, config.history_code_commits_only,
                              config.max_diff_lines_per_commit, config.max_diff_line_chars) \
        if config.include_git_history else []
    for i, c in enumerate(commits):
        text = render_commit(c)
        units.append(_Unit(T4, c["hash"], text, counter.raw(text), "commit", order=i))

    extra_meta: dict[str, dict[str, Any]] = {}
    for extra, ef, er in extra_scans:
        head = git_head(Path(extra.path))
        extra_meta[extra.name] = {"commit": head, "files": len(ef), "scan": er.to_dict()}
        for path in sorted(ef):
            rel = path[len(extra.name) + 1 :]
            t = classify(rel)
            lab = {T1: "extra-docs", T2: "extra-source", T3: "extra-test"}[t]
            text = render_file(path, lab, ef[path])
            units.append(_Unit(T5, path, text, counter.raw(text), "file", group=extra.name))
        ecommits = collect_commits(Path(extra.path), extra.max_commits, True,
                                   config.max_diff_lines_per_commit, config.max_diff_line_chars)
        for i, c in enumerate(ecommits):
            text = render_commit(c)
            units.append(_Unit(T5, f"{extra.name}@{c['hash']}", text, counter.raw(text), "commit",
                               order=i, group=extra.name))

    # Fixed framing (tree + tier wrappers) is always kept.
    primary_tree = render_tree(sorted(primary_files))
    extra_trees = {e.name: render_tree(sorted(p[len(e.name) + 1 :] for p in ef)) for e, ef, _ in extra_scans}
    head = git_head(config.root)
    frame_raw = counter.raw(primary_tree) + sum(counter.raw(t) for t in extra_trees.values()) + 400

    # ---------------------------------------------------------------- budget trimming
    kept = {id(u) for u in units}
    total_raw = frame_raw + sum(u.raw for u in units)
    dropped: dict[str, Any] = {"commits": 0, "tests": [], "docs": [], "data_files": [], "extra_files": [], "extra_commits": 0}

    def est(raw: int) -> int:
        return counter.from_raw(raw)

    if est(total_raw) > config.max_tokens:
        drop_order: list[tuple[str, _Unit]] = []
        drop_order += [("commits", u) for u in sorted((u for u in units if u.tier == T4), key=lambda u: u.order)]
        drop_order += [("extra_commits", u) for u in sorted((u for u in units if u.tier == T5 and u.kind == "commit"),
                                                            key=lambda u: u.order)]
        drop_order += [("tests", u) for u in sorted((u for u in units if u.tier == T3), key=lambda u: (-u.raw, u.key))]
        drop_order += [("docs", u) for u in sorted((u for u in units if u.tier == T1 and is_prose_doc(u.key)),
                                                   key=lambda u: (-u.raw, u.key))]
        drop_order += [("data_files", u) for u in sorted(
            (u for u in units if u.tier == T2 and not is_code(u.key) and PurePosixPath(u.key).name not in MANIFEST_NAMES),
            key=lambda u: (-u.raw, u.key))]
        drop_order += [("extra_files", u) for u in sorted(
            (u for u in units if u.tier == T5 and u.kind == "file"),
            key=lambda u: (0 if not is_code(u.key) else 1 if classify(u.key.split("/", 1)[1]) == T3 else 2,
                           -u.raw, u.key))]
        for bucket, u in drop_order:
            if est(total_raw) <= config.max_tokens:
                break
            kept.discard(id(u))
            total_raw -= u.raw
            if isinstance(dropped[bucket], list):
                dropped[bucket].append(u.key)
            else:
                dropped[bucket] += 1
        if est(total_raw) > config.max_tokens:
            raise PackBudgetError(
                f"source tier alone needs ~{est(total_raw):,} tokens > max_tokens={config.max_tokens:,}; "
                "narrow the pack with --exclude globs")

    # ---------------------------------------------------------------- assemble
    kept_units = [u for u in units if id(u) in kept]
    out: list[str] = [f'<repository name="{_attr(config.repo_name or "")}" head="{(head or "unknown")[:12]}">\n']
    out.append(f"<{T1}>\n")
    out.append(primary_tree)
    out += [u.text for u in kept_units if u.tier == T1]
    out.append(f"</{T1}>\n<{T2}>\n")
    out += [u.text for u in kept_units if u.tier == T2]
    out.append(f"</{T2}>\n<{T3}>\n")
    out += [u.text for u in kept_units if u.tier == T3]
    out.append(f"</{T3}>\n<{T4}>\n")
    out += [u.text for u in kept_units if u.tier == T4]
    out.append(f"</{T4}>\n")
    if extra_scans:
        out.append(f"<{T5}>\n")
        for extra, _, _ in extra_scans:
            ehead = extra_meta[extra.name]["commit"]
            out.append(f'<repo name="{_attr(extra.name)}" head="{(ehead or "unknown")[:12]}" '
                       f'path_prefix="{_attr(extra.name)}/">\n')
            out.append(extra_trees[extra.name])
            out += [u.text for u in kept_units if u.tier == T5 and u.group == extra.name and u.kind == "file"]
            ec = [u.text for u in kept_units if u.tier == T5 and u.group == extra.name and u.kind == "commit"]
            if ec:
                out.append("<repo_history>\n")
                out += ec
                out.append("</repo_history>\n")
            out.append("</repo>\n")
        out.append(f"</{T5}>\n")
    out.append("</repository>\n")
    body = "".join(out)
    sha = content_sha(body)
    raw_total = counter.raw(body)

    files_in_pack: dict[str, str] = {}
    excluded: list[str] = []
    all_files = dict(primary_files)
    for _, ef, _ in extra_scans:
        all_files.update(ef)
    kept_keys = {u.key for u in kept_units if u.kind == "file"}
    for path, content in all_files.items():
        if path in kept_keys:
            files_in_pack[path] = content
        else:
            excluded.append(path)

    tier_stats: dict[str, dict[str, int]] = {}
    for t in TIERS:
        us = [u for u in kept_units if u.tier == t]
        tier_stats[t] = {"units": len(us), "est_tokens": counter.from_raw(sum(u.raw for u in us))}

    manifest = PackManifest(
        repo_name=config.repo_name or "", base_commit=head, sha256=sha,
        est_tokens=counter.from_raw(raw_total), raw_tokens=raw_total, multiplier=counter.multiplier,
        max_tokens=config.max_tokens, tiers=tier_stats,
        commits_included=sum(1 for u in kept_units if u.tier == T4),
        dropped={k: (len(v) if isinstance(v, list) else v) for k, v in dropped.items()}
        | {"paths": sorted(dropped["tests"] + dropped["docs"] + dropped["data_files"] + dropped["extra_files"])},
        scan={"primary": primary_report.to_dict()}, extra_repos=extra_meta,
        excluded_paths=sorted(excluded),
    )
    return PackResult(body=body, sha256=sha, manifest=manifest, files=files_in_pack)
