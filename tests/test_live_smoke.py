"""Live SubQ smoke test. Run with:  pytest -m live -s   (requires SUBQ_API_KEY)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.live

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(not os.environ.get("SUBQ_API_KEY"), reason="SUBQ_API_KEY not set")
def test_live_smoke(tmp_path: Path) -> None:
    from zerogrep.smoke import run_smoke

    checks = run_smoke(ROOT, state_dir=tmp_path / "smoke-state")
    for c in checks:
        print(f"[{'PASS' if c.ok else 'FAIL'}] {c.name}: {c.error or json.dumps(c.detail, default=str)[:400]}")
    failed = [c.name for c in checks if not c.ok]
    assert not failed, f"live smoke checks failed: {failed}"
