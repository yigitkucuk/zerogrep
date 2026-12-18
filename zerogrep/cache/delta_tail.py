"""KV-Stable Append-Only Diff Tail.

The canonical base snapshot is frozen (SHA-256) and sent byte-identically as
`messages[0]` (system prompt) + `messages[1]` (base snapshot) on every call. Edits never
mutate that prefix; instead each working-tree change appends a compact
`<delta rev="k">` unified diff to the tail (`messages[2]`), and the system prompt's
Last-Write-Wins rule tells Savant that the highest rev supersedes earlier versions.

Result: 98%+ of every request is a server-side prefix-cache hit ($0.01/1M instead of
$0.10/1M), even mid-session, while the model still sees every edit.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import threading
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from zerogrep.config import (
    COMPACTION_MAX_DELTAS,
    COMPACTION_THRESHOLD_TOKENS,
    STATE_DIR_NAME,
    savant_cost_usd,
    savant_uncached_equivalent_usd,
)
from zerogrep.packer.canonical import (
    PackConfig,
    PackManifest,
    PackResult,
    content_sha,
    pack,
    parse_snapshot_files,
    scan_tree,
    wrap_base_snapshot,
)
from zerogrep.packer.secrets import to_lines
from zerogrep.tokens import TokenCounter

SYSTEM_PROMPT = """You are ZeroGrep Repo-RAM, a read-only analysis co-processor that holds an entire codebase in context for a coding agent.

# Context layout
1. The user's first message is <base_snapshot sha256="...">: a frozen, canonical snapshot of the repository (and optional sibling repositories under <T5_EXTRA_REPOS>, whose file paths are prefixed with the repo name). Tiers: T1_MANIFEST_DOCS (directory tree, docs, manifests, CI), T2_SOURCE, T3_TESTS, T4_GIT_HISTORY (oldest -> newest commits with stat and key diff lines), T5_EXTRA_REPOS.
2. Every file is rendered as <file path="..." tier="..." lines="N"> with each line prefixed by its 1-based line number and "| ". The prefix is NOT part of the file.
3. The final user message may contain <deltas> followed by exactly one <query>.

# Last-Write-Wins delta precedence rule
<delta rev="k"> blocks contain unified diffs of the CURRENT working tree against the base snapshot. If a file appears in one or more <delta rev="k"> blocks after the base snapshot, the highest rev supersedes all earlier versions and the base snapshot: apply that highest-rev diff to the base version of the file to obtain the file's current content. A delta that marks a file as reverted means the file is identical to the base snapshot again. A delta that deletes a file means it no longer exists. Always reason about, and cite line numbers from, the CURRENT version of each file.

# Grounding & abstention
- Never fabricate file paths, symbols, commit hashes or line numbers. Every citation must point at text that exists in the current version of a file.
- In citations, `quote` must be one or more lines copied verbatim from the file WITHOUT the "N| " line-number prefix; `start_line`/`end_line` are the 1-based line numbers of the quoted lines in the current file.
- If the repository lacks sufficient evidence to answer, set `abstain: true` and explain precisely what is missing instead of guessing.
- Respond only with JSON that matches the requested schema.

# Pace
Keep internal reasoning concise and decisive. Verify the exact files and lines needed for `<query>`, and emit JSON promptly once the evidence is clear — do not endlessly re-read unchanged boilerplate."""


@dataclass
class Delta:
    rev: int
    changed_files: list[str]
    diff_text: str
    tokens: int
    file_hashes: dict[str, str | None]  # path -> content sha (None = deleted / reverted-to-base marker)

    def render(self) -> str:
        files = ",".join(self.changed_files)
        return (f'<delta rev="{self.rev}" changed_files="{files}">\n<unified_diff>\n'
                f"{self.diff_text}\n</unified_diff>\n</delta>")


@dataclass
class SessionStats:
    calls: int = 0
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    uncached_equivalent_usd: float = 0.0
    snap_cost_usd: float = 0.0

    @property
    def cache_hit_rate(self) -> float:
        return self.cached_tokens / self.prompt_tokens if self.prompt_tokens else 0.0


def _norm_sha(text: str) -> str:
    return content_sha("\n".join(to_lines(text)))


def unified_file_diff(path: str, base: str | None, current: str | None) -> str:
    a = to_lines(base) if base is not None else []
    b = to_lines(current) if current is not None else []
    fromfile = f"a/{path}" if base is not None else "/dev/null"
    tofile = f"b/{path}" if current is not None else "/dev/null"
    lines = list(difflib.unified_diff(a, b, fromfile=fromfile, tofile=tofile, lineterm="", n=3))
    return "\n".join(lines)


class RepoRAMSession:
    """Owns the immutable prefix, the append-only delta tail and session telemetry."""

    VERSION = 1

    def __init__(self, config: PackConfig, state_dir: Path | None = None,
                 counter: TokenCounter | None = None,
                 compaction_threshold: int = COMPACTION_THRESHOLD_TOKENS,
                 max_deltas: int = COMPACTION_MAX_DELTAS) -> None:
        self.config = config
        self.state_dir = Path(state_dir) if state_dir else config.root / STATE_DIR_NAME
        self.counter = counter or TokenCounter()
        self.compaction_threshold = compaction_threshold
        self.max_deltas = max_deltas
        self.system_prompt = SYSTEM_PROMPT
        self.base_body: str = ""
        self.base_sha256: str = ""
        self.manifest: PackManifest | None = None
        self.deltas: list[Delta] = []
        self.stats = SessionStats()
        self._base_files: dict[str, str] | None = None
        self._excluded: set[str] = set()
        self._excluded_baseline_hashes: dict[str, str] = {}
        self._last_hashes: dict[str, str | None] = {}  # path -> latest known state hash (None = deleted)
        self._base_message: str | None = None
        self._base_hashes: dict[str, str] | None = None
        self._saved_base_sha: str | None = None
        self._session_mtime_ns: int = 0
        self._lock = threading.RLock()

    # ---------------------------------------------------------------- construction
    @classmethod
    def create(cls, config: PackConfig, state_dir: Path | None = None,
               counter: TokenCounter | None = None, persist: bool = True, **kw: Any) -> RepoRAMSession:
        s = cls(config, state_dir, counter, **kw)
        s._install_pack(pack(config, s.counter))
        if persist:
            s.save()
        return s

    @classmethod
    def load(cls, state_dir: Path, counter: TokenCounter | None = None, **kw: Any) -> RepoRAMSession:
        state_dir = Path(state_dir)
        meta = json.loads((state_dir / "session.json").read_text(encoding="utf-8"))
        body = (state_dir / "base_snapshot.txt").read_text(encoding="utf-8")
        if content_sha(body) != meta["base_sha256"]:
            raise RuntimeError("persisted base snapshot does not match its recorded sha256")
        s = cls(PackConfig.from_dict(meta["pack_config"]), state_dir, counter, **kw)
        s.base_body = body
        s.base_sha256 = meta["base_sha256"]
        s._saved_base_sha = s.base_sha256
        s.manifest = PackManifest.model_validate(meta["manifest"])
        s._excluded = set(s.manifest.excluded_paths)
        s._excluded_baseline_hashes = dict(meta.get("excluded_baseline_hashes") or {})
        try:
            s._session_mtime_ns = (state_dir / "session.json").stat().st_mtime_ns
        except OSError:
            s._session_mtime_ns = 0
        s.deltas = [Delta(**d) for d in meta.get("deltas", [])]
        s.stats = SessionStats(**meta.get("stats", {}))
        s._last_hashes = {}
        for d in s.deltas:
            s._last_hashes.update(d.file_hashes)
        return s

    @staticmethod
    def _norm_cfg(cfg_dict: dict[str, Any]) -> dict[str, Any]:
        out = dict(cfg_dict)
        if isinstance(out.get("exclude_globs"), (list, tuple)):
            out["exclude_globs"] = sorted(str(x) for x in out["exclude_globs"])
        return out

    @classmethod
    def open_or_create(cls, config: PackConfig, state_dir: Path | None = None,
                       counter: TokenCounter | None = None, **kw: Any) -> RepoRAMSession:
        sd = Path(state_dir) if state_dir else config.root / STATE_DIR_NAME
        if (sd / "session.json").is_file() and (sd / "base_snapshot.txt").is_file():
            try:
                loaded = cls.load(sd, counter, **kw)
                if cls._norm_cfg(loaded.config.to_dict()) == cls._norm_cfg(config.to_dict()):
                    return loaded
            except Exception:
                pass
        return cls.create(config, sd, counter, **kw)

    def _install_pack(self, result: PackResult) -> None:
        self.base_body = result.body
        self.base_sha256 = result.sha256
        self.manifest = result.manifest
        self._base_files = dict(result.files)
        self._excluded = set(result.manifest.excluded_paths)
        self._excluded_baseline_hashes = {}
        self._base_message = None
        self._base_hashes = None
        self.deltas = []
        self._last_hashes = {}

    def save(self) -> None:
        with self._lock:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            gi = self.state_dir / ".gitignore"
            if not gi.exists():
                gi.write_text("*\n")
            suffix = f".{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
            snap = self.state_dir / "base_snapshot.txt"
            if not snap.exists() or self._saved_base_sha != self.base_sha256:
                snap_tmp = self.state_dir / f"base_snapshot.txt{suffix}"
                snap_tmp.write_text(self.base_body, encoding="utf-8")
                snap_tmp.replace(snap)
                self._saved_base_sha = self.base_sha256
            meta = {
                "version": self.VERSION,
                "base_sha256": self.base_sha256,
                "pack_config": self.config.to_dict(),
                "manifest": self.manifest.model_dump() if self.manifest else None,
                "deltas": [asdict(d) for d in self.deltas],
                "stats": asdict(self.stats),
                "excluded_baseline_hashes": self._excluded_baseline_hashes,
            }
            tmp = self.state_dir / f"session.json{suffix}"
            tmp.write_text(json.dumps(meta, indent=1, sort_keys=True), encoding="utf-8")
            dest = self.state_dir / "session.json"
            tmp.replace(dest)
            try:
                self._session_mtime_ns = dest.stat().st_mtime_ns
            except OSError:
                pass

    # ---------------------------------------------------------------- prefix
    @property
    def base_files(self) -> dict[str, str]:
        if self._base_files is None:
            self._base_files = parse_snapshot_files(self.base_body)
        return self._base_files

    @property
    def base_hashes(self) -> dict[str, str]:
        if self._base_hashes is None:
            self._base_hashes = {p: _norm_sha(t) for p, t in self.base_files.items()}
        return self._base_hashes

    @property
    def base_message(self) -> str:
        if self._base_message is None:
            self._base_message = wrap_base_snapshot(self.base_body, self.base_sha256)
        return self._base_message

    def prefix_messages(self) -> list[dict[str, str]]:
        """messages[0..1] - NEVER mutated by edits."""
        return [{"role": "system", "content": self.system_prompt},
                {"role": "user", "content": self.base_message}]

    def prefix_sha256(self) -> str:
        h = hashlib.sha256()
        for m in self.prefix_messages():
            h.update(m["role"].encode())
            h.update(b"\x00")
            h.update(m["content"].encode("utf-8"))
            h.update(b"\x00")
        return h.hexdigest()

    @property
    def base_tokens(self) -> int:
        return self.manifest.est_tokens if self.manifest else 0

    # ---------------------------------------------------------------- deltas
    def _current_state(self, overrides: dict[str, str | None] | None) -> dict[str, str]:
        files, _ = scan_tree(self.config)
        for path, content in (overrides or {}).items():
            if content is None:
                files.pop(path, None)
            else:
                files[path] = content
        return files

    def refresh(self, overrides: dict[str, str | None] | None = None,
                current_files: dict[str, str] | None = None) -> Delta | None:
        """Scan the working tree; append a new <delta> if anything changed since the last rev."""
        with self._lock:
            # Reload if another process (e.g. CLI `zerogrep compact` / `warm`) replaced session.json on disk.
            sess_file = self.state_dir / "session.json"
            try:
                if sess_file.is_file() and self._session_mtime_ns:
                    mt = sess_file.stat().st_mtime_ns
                    if mt != self._session_mtime_ns:
                        reloaded = self.load(self.state_dir, self.counter)
                        self.base_body = reloaded.base_body
                        self.base_sha256 = reloaded.base_sha256
                        self._saved_base_sha = reloaded._saved_base_sha
                        self.manifest = reloaded.manifest
                        self._excluded = reloaded._excluded
                        self._excluded_baseline_hashes = reloaded._excluded_baseline_hashes
                        self.deltas = reloaded.deltas
                        self.stats = reloaded.stats
                        self._last_hashes = reloaded._last_hashes
                        self._base_files = None
                        self._base_message = None
                        self._base_hashes = None
                        self._session_mtime_ns = mt
            except Exception:
                pass
            current = current_files if current_files is not None else self._current_state(overrides)
            base = self.base_files
            base_hashes = self.base_hashes
            changed: list[str] = []
            new_hashes: dict[str, str | None] = {}
            for path in sorted(set(base) | set(current)):
                cur = current.get(path)
                cur_hash = _norm_sha(cur) if cur is not None else None
                if path in self._excluded:
                    # Skip unchanged files trimmed during initial pack, but DO emit a delta if edited mid-session!
                    if cur_hash is None:
                        continue
                    prev_ex = self._excluded_baseline_hashes.get(path)
                    if prev_ex is None:
                        self._excluded_baseline_hashes[path] = cur_hash
                        continue
                    if cur_hash == prev_ex:
                        continue
                base_hash = base_hashes.get(path)
                last = self._last_hashes.get(path, base_hash)
                if cur_hash != last:
                    changed.append(path)
                    new_hashes[path] = cur_hash
            if not changed:
                return None
            chunks = []
            for path in changed:
                b, c = base.get(path), current.get(path)
                if b is not None and c is not None and base_hashes.get(path) == new_hashes[path]:
                    chunks.append(f"--- a/{path}\n+++ b/{path}\n@@ reverted: file is identical to the base snapshot @@")
                else:
                    chunks.append(unified_file_diff(path, b, c))
            diff_text = "\n".join(chunks)
            rev = (self.deltas[-1].rev + 1) if self.deltas else 1
            delta = Delta(rev=rev, changed_files=changed, diff_text=diff_text, tokens=0, file_hashes=new_hashes)
            delta.tokens = self.counter.count(delta.render())
            self.deltas.append(delta)
            self._last_hashes.update(new_hashes)
            return delta

    @property
    def delta_rev(self) -> int:
        return self.deltas[-1].rev if self.deltas else 0

    @property
    def delta_tokens(self) -> int:
        return sum(d.tokens for d in self.deltas)

    @property
    def needs_compaction(self) -> bool:
        return self.delta_tokens > self.compaction_threshold or len(self.deltas) > self.max_deltas

    def render_tail(self, query_block: str) -> str:
        parts = []
        if self.deltas:
            parts.append("<deltas>\n" + "\n".join(d.render() for d in self.deltas) + "\n</deltas>")
        else:
            parts.append("<deltas/>")
        parts.append(query_block)
        return "\n\n".join(parts)

    def build_messages(self, query_block: str) -> list[dict[str, str]]:
        """[system, base_snapshot, deltas + query]. Deltas precede the query so that
        consecutive queries over the same deltas are prefix-cached too."""
        with self._lock:
            return [*self.prefix_messages(), {"role": "user", "content": self.render_tail(query_block)}]

    def estimate_request_tokens(self, query_block: str) -> int:
        return (self.base_tokens + self.counter.count(self.system_prompt) + self.delta_tokens
                + self.counter.count(query_block) + 64)

    def compact_snapshot(self) -> PackResult:
        """Bake all deltas into a fresh canonical base (one deliberate cache bust)."""
        with self._lock:
            result = pack(self.config, self.counter)
            self._install_pack(result)
            self.save()
            return result

    # ---------------------------------------------------------------- telemetry
    def record_usage(self, prompt_tokens: int, cached_tokens: int, completion_tokens: int,
                     snap_cost_usd: float = 0.0) -> None:
        with self._lock:
            st = self.stats
            st.calls += 1
            st.prompt_tokens += prompt_tokens
            st.cached_tokens += cached_tokens
            st.completion_tokens += completion_tokens
            st.cost_usd += savant_cost_usd(prompt_tokens, cached_tokens, completion_tokens) + snap_cost_usd
            st.uncached_equivalent_usd += savant_uncached_equivalent_usd(prompt_tokens, completion_tokens)
            st.snap_cost_usd += snap_cost_usd

    def status(self) -> dict[str, Any]:
        st = self.stats
        return {
            "repo": self.config.repo_name,
            "base_sha256": self.base_sha256,
            "prefix_sha256": self.prefix_sha256(),
            "base_commit": self.manifest.base_commit if self.manifest else None,
            "base_tokens": self.base_tokens,
            "delta_rev": self.delta_rev,
            "delta_count": len(self.deltas),
            "delta_tokens": self.delta_tokens,
            "needs_compaction": self.needs_compaction,
            "session_calls": st.calls,
            "warmed": st.calls > 0,
            "session_cache_hit_rate": round(st.cache_hit_rate, 4),
            "session_cost_usd": round(st.cost_usd, 6),
            "estimated_savings_usd": round(max(0.0, st.uncached_equivalent_usd - (st.cost_usd - st.snap_cost_usd)), 6),
            "extra_repos": [e.name for e in self.config.extra_repos],
            "tiers": self.manifest.tiers if self.manifest else {},
            "dropped": {k: v for k, v in (self.manifest.dropped if self.manifest else {}).items() if k != "paths"},
        }


__all__ = ["SYSTEM_PROMPT", "Delta", "RepoRAMSession", "SessionStats", "unified_file_diff"]
