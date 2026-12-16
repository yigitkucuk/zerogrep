from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from zerogrep.config import Settings

APP_PY = '''"""Tiny app used by the ZeroGrep test-suite."""

import os

MAX_ITEMS = 50


class Router:
    def __init__(self, prefix: str = "") -> None:
        self.prefix = prefix
        self.routes = []

    def add_route(self, path: str, handler) -> None:
        if not path.startswith("/"):
            raise ValueError("paths must start with /")
        self.routes.append((self.prefix + path, handler))

    def dispatch(self, path: str):
        for p, h in self.routes:
            if p == path:
                return h()
        return None


def helper(x: int) -> int:
    return x * 2
'''

UTIL_PY = '''def slugify(text: str) -> str:
    return text.strip().lower().replace(" ", "-")


def clamp(value: int, lo: int = 0, hi: int = 100) -> int:
    return max(lo, min(hi, value))
'''

TEST_PY = '''from pkg.app import Router, helper


def test_helper():
    assert helper(2) == 4


def test_router():
    r = Router()
    r.add_route("/a", lambda: 1)
    assert r.dispatch("/a") == 1
'''


def git(root: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
           "GIT_AUTHOR_DATE": "2024-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2024-01-01T00:00:00Z"}
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True, env=env).stdout


def write(root: Path, rel: str, text: str | bytes) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        p.write_bytes(text)
    else:
        p.write_text(text)
    return p


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A small git repository with source, tests, docs, history and some hygiene traps."""
    root = tmp_path / "demo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    write(root, "README.md", "# Demo\n\nA tiny demo app.\n")
    write(root, "pyproject.toml", "[project]\nname='demo'\n")
    write(root, "pkg/__init__.py", "")
    write(root, "pkg/app.py", APP_PY)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "Initial router", "-m", "Adds Router.add_route validation.")
    write(root, "pkg/util.py", UTIL_PY)
    write(root, "tests/test_app.py", TEST_PY)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "Add util helpers and tests")
    write(root, "docs/guide.md", "# Guide\n\nUse Router.add_route.\n")
    write(root, "docs/notes.md", "# Notes\n" + "Long prose line about the design.\n" * 80)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "Docs only change")
    # Hygiene traps (untracked but not ignored -> must still be filtered by rules).
    write(root, ".gitignore", "ignored_dir/\n*.log\n")
    write(root, "ignored_dir/secret.py", "x = 1\n")
    write(root, "debug.log", "noise\n")
    write(root, ".env", "SUBQ_API_KEY=sk-live-should-never-be-packed-123456\n")
    write(root, ".env.example", "SUBQ_API_KEY=\n")
    write(root, "uv.lock", "lock\n")
    write(root, "pkg/blob.bin", b"\x00\x01\x02binary")
    write(root, "pkg/config.py", 'API_KEY = "sk-abcdefghijklmnop1234567890abcd"\nTIMEOUT = 30\n')
    write(root, "static/app.min.js", "var a=1;" * 600)
    return root


@pytest.fixture
def settings() -> Settings:
    return Settings(api_key="test-key", base_url="https://api.subq.test/v1")


def chat_completion(content: str | None, *, prompt_tokens: int = 1000, cached: int | None = 0,
                    completion: int = 50, reasoning: int = 20, finish: str = "stop") -> dict[str, Any]:
    usage: dict[str, Any] = {"prompt_tokens": prompt_tokens, "completion_tokens": completion,
                             "completion_tokens_details": {"reasoning_tokens": reasoning}}
    if cached is not None:
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    return {"id": "x", "model": "subq-savant-1.4", "usage": usage,
            "choices": [{"index": 0, "finish_reason": finish,
                         "message": {"role": "assistant", "content": content, "reasoning": "thinking..."}}]}


class Recorder:
    """httpx MockTransport handler that replays queued responses and records requests."""

    def __init__(self, responses: list[Any] | Callable[[httpx.Request], httpx.Response]) -> None:
        self.responses = responses
        self.requests: list[httpx.Request] = []

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if callable(self.responses):
            return self.responses(request)
        item = self.responses.pop(0)
        if isinstance(item, httpx.Response):
            return item
        status, body = item
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)


@pytest.fixture
def no_sleep() -> list[float]:
    return []
