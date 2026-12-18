"""Repository hygiene: which files may enter the packed context, and secret redaction.

Rules (applied in order):
  1. `.gitignore` (root + nested) via `git ls-files --exclude-standard`, or pathspec when
     the directory is not a git work tree.
  2. Always-skipped directories (.git, node_modules, .venv, dist, build, target, ...).
  3. Lockfiles, secret-bearing filenames, binary files (NUL byte), files > 1 MiB and
     minified files (mean line length > 400 chars).
  4. Inline credentials are redacted in place (line count preserved, so line numbers and
     grounding stay exact).
"""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import pathspec

from zerogrep.config import MAX_FILE_BYTES, MINIFIED_MEAN_LINE_LEN, STATE_DIR_NAME

ALWAYS_SKIP_DIRS = frozenset(
    {
        ".git", "node_modules", ".venv", "venv", "dist", "build", "target", "__pycache__",
        ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".nox", ".idea", ".vscode",
        ".bench_cache", STATE_DIR_NAME, "site-packages", ".eggs", ".next", ".turbo", ".cache",
        "coverage", "htmlcov",
    }
)

LOCKFILES = frozenset(
    {
        "package-lock.json", "uv.lock", "yarn.lock", "poetry.lock", "Cargo.lock", "pnpm-lock.yaml",
        "Pipfile.lock", "composer.lock", "Gemfile.lock", "go.sum", "pdm.lock", "bun.lockb",
        "npm-shrinkwrap.json", "flake.lock",
    }
)

SECRET_NAME_GLOBS = (
    ".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*",
    "*.tfstate", "*.tfstate.*", ".npmrc", "kubeconfig", "*.kubeconfig", "*.p12", "*.pfx",
    ".pypirc", ".netrc", "*.keystore", "*.jks",
)
SECRET_NAME_ALLOW = frozenset({".env.example", ".env.sample", ".env.template", ".env.dist"})

BINARY_EXTS = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".svgz", ".pdf", ".zip", ".gz",
        ".tgz", ".bz2", ".xz", ".7z", ".rar", ".jar", ".war", ".class", ".so", ".dylib", ".dll",
        ".exe", ".bin", ".o", ".a", ".pyc", ".pyo", ".whl", ".egg", ".woff", ".woff2", ".ttf",
        ".otf", ".eot", ".mp3", ".mp4", ".mov", ".avi", ".wav", ".flac", ".ogg", ".webm",
        ".sqlite", ".db", ".parquet", ".npy", ".npz", ".pkl", ".pt", ".onnx", ".h5", ".psd",
    }
)

# (kind, pattern). Patterns are deliberately specific to avoid redacting ordinary code.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("subq_api_key", re.compile(r"\bsk-subq-[A-Za-z0-9_\-]{16,}")),
    ("openai_or_anthropic_key", re.compile(r"\bsk-(?:ant-|proj-|live-)?(?=[A-Za-z0-9_\-]*\d)[A-Za-z0-9_\-]{20,}")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("stripe_key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}")),
    ("slack_webhook", re.compile(r"https://hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]+")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
)
PRIVATE_KEY_BEGIN = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
PRIVATE_KEY_END = re.compile(r"-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
PRIVATE_KEY_INLINE = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----.*?-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
)


@dataclass
class ScanReport:
    """Out-of-band record of what was skipped and why (never enters the prompt prefix)."""

    included: list[str] = field(default_factory=list)
    skipped: Counter = field(default_factory=Counter)
    redactions: Counter = field(default_factory=Counter)

    def to_dict(self) -> dict:
        return {"included": len(self.included), "skipped": dict(sorted(self.skipped.items())),
                "redactions": dict(sorted(self.redactions.items()))}


def is_secret_filename(name: str) -> bool:
    if name in SECRET_NAME_ALLOW:
        return False
    return any(fnmatch.fnmatchcase(name, g) for g in SECRET_NAME_GLOBS)


def skip_reason_for_path(rel: str) -> str | None:
    p = PurePosixPath(rel)
    if any(part in ALWAYS_SKIP_DIRS for part in p.parts[:-1]):
        return "skip_dir"
    name = p.name
    if name in LOCKFILES:
        return "lockfile"
    if is_secret_filename(name):
        return "secret_filename"
    if p.suffix.lower() in BINARY_EXTS:
        return "binary_ext"
    if name.endswith((".min.js", ".min.css", ".map")):
        return "minified"
    return None


def normalize_text(text: str) -> str:
    """Canonical newline form used everywhere (packer, delta tail, grounding)."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def to_lines(text: str) -> list[str]:
    lines = normalize_text(text).split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def read_text_file(path: Path, root: Path | None = None) -> tuple[str | None, str | None]:
    """Read a candidate file. Returns (text, skip_reason)."""
    if root is not None:
        try:
            path.resolve().relative_to(root.resolve())
        except (ValueError, OSError):
            return None, "outside_root"
    try:
        st = path.stat()
    except OSError:
        return None, "unreadable"
    if not path.is_file():
        return None, "not_file"
    if st.st_size > MAX_FILE_BYTES:
        return None, "too_large"
    try:
        data = path.read_bytes()
    except OSError:
        return None, "unreadable"
    return decode_text(data)


def decode_text(data: bytes) -> tuple[str | None, str | None]:
    """The content rules of `read_text_file`, for bytes that did not come from disk (a git blob, say)."""
    if len(data) > MAX_FILE_BYTES:
        return None, "too_large"
    if b"\x00" in data[:8192]:
        return None, "binary"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, "binary"
    text = normalize_text(text)
    lines = text.split("\n")
    if lines and len(text) > 2000 and (len(text) / max(1, len(lines))) > MINIFIED_MEAN_LINE_LEN:
        return None, "minified"
    return text, None


def redact_secrets(text: str) -> tuple[str, Counter]:
    """Redact inline credentials while preserving the number of lines."""
    counts: Counter = Counter()
    if not text:
        return text, counts
    lines = text.split("\n")
    in_key = False
    for i, line in enumerate(lines):
        if in_key:
            if PRIVATE_KEY_END.search(line):
                in_key = False
                continue
            lines[i] = "[REDACTED:private_key]"
            continue
        if PRIVATE_KEY_BEGIN.search(line):
            if PRIVATE_KEY_END.search(line):
                redacted, n = PRIVATE_KEY_INLINE.subn("[REDACTED:private_key]", line)
                if n:
                    line = redacted
                    counts["private_key"] += n
                else:
                    lines[i] = "[REDACTED:private_key]"
                    counts["private_key"] += 1
                    continue
            else:
                counts["private_key"] += 1
                in_key = True
                continue
        for kind, pat in SECRET_PATTERNS:
            if pat.search(line):
                line, n = pat.subn(f"[REDACTED:{kind}]", line)
                counts[kind] += n
        lines[i] = line
    return "\n".join(lines), counts


def _git_list_files(root: Path) -> list[str] | None:
    try:
        out = subprocess.run(
            ["git", "-c", "core.quotepath=off", "ls-files", "-co", "--exclude-standard", "-z"],
            cwd=root, capture_output=True, check=True, timeout=120,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    files = [f for f in out.decode("utf-8", errors="replace").split("\x00") if f]
    return sorted(set(files))


def _walk_with_gitignore(root: Path) -> list[str]:
    """Fallback for non-git directories: honour root and nested .gitignore files."""
    specs: list[tuple[str, pathspec.PathSpec]] = []
    results: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        if ".gitignore" in filenames:
            try:
                lines = (Path(dirpath) / ".gitignore").read_text(errors="replace").splitlines()
                specs.append((rel_dir, pathspec.GitIgnoreSpec.from_lines(lines)))
            except OSError:
                pass

        def ignored(rel: str, is_dir: bool) -> bool:
            for base, spec in specs:
                if base and not (rel == base or rel.startswith(base + "/")):
                    continue
                sub = rel[len(base) + 1 :] if base else rel
                if spec.match_file(sub + ("/" if is_dir else "")):
                    return True
            return False

        keep = []
        for d in sorted(dirnames):
            rel = f"{rel_dir}/{d}" if rel_dir else d
            if d in ALWAYS_SKIP_DIRS or ignored(rel, True):
                continue
            keep.append(d)
        dirnames[:] = keep
        for f in filenames:
            rel = f"{rel_dir}/{f}" if rel_dir else f
            if not ignored(rel, False):
                results.append(rel)
    return sorted(results)


def list_repo_files(root: Path, exclude_globs: tuple[str, ...] = ()) -> tuple[list[str], Counter]:
    """Deterministically list candidate files (POSIX relative paths, sorted)."""
    root = Path(root)
    skipped: Counter = Counter()
    files = _git_list_files(root) if (root / ".git").exists() else None
    if files is None:
        files = _walk_with_gitignore(root)
    exclude = pathspec.GitIgnoreSpec.from_lines(list(exclude_globs)) if exclude_globs else None
    out = []
    for rel in files:
        reason = skip_reason_for_path(rel)
        if reason is None and exclude is not None and exclude.match_file(rel):
            reason = "excluded_glob"
        if reason:
            skipped[reason] += 1
            continue
        out.append(rel)
    return out, skipped
