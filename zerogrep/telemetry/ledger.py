"""Append-only JSONL telemetry ledger: one line per API call (Savant, Snap, executor)."""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from collections.abc import Iterator
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()


class Ledger:
    """Thread-safe append-only JSONL log. `path=None` keeps records in memory only."""

    def __init__(self, path: Path | str | None = None, max_memory: int = 10_000) -> None:
        self.path = Path(path) if path else None
        self._memory: deque[dict[str, Any]] | list[dict[str, Any]] = deque(maxlen=max_memory) if self.path else []
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, kind: str, **fields: Any) -> dict[str, Any]:
        entry: dict[str, Any] = {"ts": round(time.time(), 3), "kind": kind}
        entry.update({k: v for k, v in fields.items() if v is not None})
        with _LOCK:
            self._memory.append(entry)
            if self.path:
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
        return entry

    @property
    def entries(self) -> list[dict[str, Any]]:
        return list(self._memory)

    def iter_file(self) -> Iterator[dict[str, Any]]:
        if not self.path or not self.path.is_file():
            return
        with self.path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        continue

    def summary(self) -> dict[str, Any]:
        """Aggregate the persisted ledger (or in-memory records when no file)."""
        rows = list(self.iter_file()) if self.path else self._memory
        out: dict[str, Any] = {"calls": 0, "savant_calls": 0, "snap_calls": 0, "prompt_tokens": 0,
                               "cached_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0}
        for r in rows:
            out["calls"] += 1
            if r.get("kind") == "savant":
                out["savant_calls"] += 1
                out["prompt_tokens"] += int(r.get("prompt_tokens") or 0)
                out["cached_tokens"] += int(r.get("cached_tokens") or 0)
                out["completion_tokens"] += int(r.get("completion_tokens") or 0)
            elif r.get("kind") == "snap":
                out["snap_calls"] += 1
            out["cost_usd"] += float(r.get("cost_usd") or 0.0)
        pt = out["prompt_tokens"]
        out["cache_hit_rate"] = (out["cached_tokens"] / pt) if pt else 0.0
        out["cost_usd"] = round(out["cost_usd"], 6)
        return out
