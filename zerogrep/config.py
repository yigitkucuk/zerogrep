"""Pinned models, list prices, ceilings and environment configuration.

Every constant here mirrors the SubQ API contract ZeroGrep was built against.
Change them only if SubQ changes the contract; the tests assert several of them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# --------------------------------------------------------------------------------------
# Endpoints & pinned models
# --------------------------------------------------------------------------------------
SUBQ_BASE_URL = "https://api.subq.ai/v1"
SAVANT_MODEL = "subq-savant-1.4"  # NEVER "subq-savant-latest" (shared rate-limit pool)
SNAP_MODEL = "subq-snap-1.3"
SNAP_PATH = "/systemone"
FORBIDDEN_MODEL_ALIASES = frozenset({"subq-savant-latest", "subq-snap-latest"})

# --------------------------------------------------------------------------------------
# Savant 1.4 request rules (violations return HTTP 400 server-side; we refuse client-side)
# --------------------------------------------------------------------------------------
VALID_REASONING_EFFORTS = ("low", "high", "max")
DEFAULT_REASONING_EFFORT = "high"
MIN_MAX_TOKENS = 20_000  # reasoning shares max_tokens with visible output
DEFAULT_MAX_TOKENS = 24_000
MAX_TRUNCATION_RETRY_TOKENS = 96_000
SAVANT_MAX_N = 8
PROMPT_CACHE_KEY_MIN_CHARS = 2_048
FORBIDDEN_SAVANT_PARAMS = frozenset(
    {
        "logprobs",
        "top_logprobs",
        "logit_bias",
        "functions",
        "function_call",
        "web_search_options",
        "max_completion_tokens",
    }
)

# --------------------------------------------------------------------------------------
# Context ceilings (free-tier keys hit the 5M input-TPM cap at ~3.85M tokens)
# --------------------------------------------------------------------------------------
DEFAULT_MAX_CONTEXT_TOKENS = 3_200_000
HARD_MAX_CONTEXT_TOKENS = 3_350_000
SNAP_MAX_CONTEXT_TOKENS = 384_000
SNAP_MAX_QUESTIONS = 256
SNAP_MAX_OPTIONS = 2_500

# --------------------------------------------------------------------------------------
# Rate limits (dedicated pools) and client-side pacing
# --------------------------------------------------------------------------------------
SAVANT_RPM = 250
SAVANT_INPUT_TPM = 5_000_000
SAVANT_OUTPUT_TPM = 500_000
SAVANT_MAX_CONCURRENCY = 10
CLIENT_MAX_INPUT_TPM = 4_200_000  # stay comfortably under the 5M/min server cap
TPM_WINDOW_S = 65.0

SNAP_RPM = 1_200
SNAP_INPUT_TPM = 6_000_000
SNAP_MAX_CONCURRENCY = 100

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504, 529})
NON_RETRYABLE_STATUS = frozenset({400, 401, 403, 404, 422})
RETRY_BASE_S = 4.0
RETRY_MAX_S = 90.0
RETRY_MAX_ATTEMPTS = 6
# SubQ caps input tokens in flight per account (5M for Savant 1.4 by default). Calls whose
# estimated input exceeds BIG_CALL_TOKENS take a machine-wide file lock, so two full-corpus calls
# from different processes never overlap; a 429 for this limit is waited out, not counted as a retry.
SAVANT_CONCURRENT_INPUT_LIMIT = 5_000_000
BIG_CALL_TOKENS = 2_200_000
CONCURRENT_LIMIT_MAX_WAIT_S = 1_800.0
BUSY_LIMIT_MAX_WAIT_S = 600.0

# --------------------------------------------------------------------------------------
# List prices (USD per 1M tokens) - used for reproducible cost accounting even when the
# API is in a free period.
# --------------------------------------------------------------------------------------
SAVANT_PRICE_UNCACHED_INPUT = 0.10
SAVANT_PRICE_CACHED_INPUT = 0.01
SAVANT_PRICE_OUTPUT = 0.50
SNAP_PRICE_INPUT = 0.04
SNAP_PRICE_OUTPUT = 0.00

# Modeled "Sonnet-class" executor list prices (Claude Sonnet 5.5, USD per 1M tokens).
SONNET_PRICE_INPUT = 2.00
SONNET_PRICE_CACHED_INPUT = 0.10
SONNET_PRICE_OUTPUT = 10.00
DEFAULT_ANTHROPIC_EXECUTOR_MODEL = "claude-sonnet-5-5"
DEFAULT_OPENAI_EXECUTOR_MODEL = "gpt-5"

# --------------------------------------------------------------------------------------
# Tokenizer calibration
# --------------------------------------------------------------------------------------
TOKENIZER_ENCODING = "o200k_base"
DEFAULT_TOKEN_MULTIPLIER = 1.08  # offline fallback: savant_tokens ~= 1.08 x o200k_base
CALIBRATION_SMALL_TOKENS = 500
CALIBRATION_LARGE_TOKENS = 8_000

# --------------------------------------------------------------------------------------
# Delta tail / compaction
# --------------------------------------------------------------------------------------
COMPACTION_THRESHOLD_TOKENS = 60_000
COMPACTION_MAX_DELTAS = 30

# --------------------------------------------------------------------------------------
# Packer defaults
# --------------------------------------------------------------------------------------
DEFAULT_MAX_COMMITS = 400
MAX_FILE_BYTES = 1 << 20  # 1 MiB
MINIFIED_MEAN_LINE_LEN = 400
MAX_DIFF_LINES_PER_COMMIT = 40
MAX_DIFF_LINE_CHARS = 200

# --------------------------------------------------------------------------------------
# Verification gates
# --------------------------------------------------------------------------------------
GROUNDING_SHIFT_WINDOW = 25
GROUNDING_CONTEXT_LINES = 20
GROUNDING_MAX_SNIPPET_LINES = 120
BRIEF_MAX_SNIPPET_TOKENS = 6_000
ROUTER_LOCAL_CONFIDENCE = 0.50
ADJ_RELEVANCE_MIN = 0.45
ADJ_SUPPORT_MIN = 0.50
ADJ_SUFFICIENT_MIN = 0.40

STATE_DIR_NAME = ".zerogrep"


def savant_cost_usd(prompt_tokens: int, cached_tokens: int, completion_tokens: int) -> float:
    """Savant 1.4 list-price cost. Reasoning tokens are already inside completion_tokens."""
    cached = max(0, min(cached_tokens, prompt_tokens))
    uncached = max(0, prompt_tokens - cached)
    return (
        uncached * SAVANT_PRICE_UNCACHED_INPUT
        + cached * SAVANT_PRICE_CACHED_INPUT
        + completion_tokens * SAVANT_PRICE_OUTPUT
    ) / 1_000_000


def savant_uncached_equivalent_usd(prompt_tokens: int, completion_tokens: int) -> float:
    """What the same call would cost with a 0% prefix-cache hit."""
    return savant_cost_usd(prompt_tokens, 0, completion_tokens)


def snap_cost_usd(input_tokens: int, output_tokens: int = 0) -> float:
    return (input_tokens * SNAP_PRICE_INPUT + output_tokens * SNAP_PRICE_OUTPUT) / 1_000_000


def sonnet_cost_usd(input_tokens: int, output_tokens: int, cached_input_tokens: int = 0) -> float:
    uncached = max(0, input_tokens - cached_input_tokens)
    return (
        uncached * SONNET_PRICE_INPUT
        + cached_input_tokens * SONNET_PRICE_CACHED_INPUT
        + output_tokens * SONNET_PRICE_OUTPUT
    ) / 1_000_000


def _load_dotenv(path: Path) -> dict[str, str]:
    """Minimal .env reader (KEY=VALUE lines). Values never override the real environment."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            out[key] = value
    return out


@dataclass
class Settings:
    """Runtime settings resolved from the environment (and an optional local .env)."""

    api_key: str | None = None
    base_url: str = SUBQ_BASE_URL
    savant_model: str = SAVANT_MODEL
    snap_model: str = SNAP_MODEL
    max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS
    request_timeout_s: float = 900.0
    max_input_tpm: int = CLIENT_MAX_INPUT_TPM
    executor_provider: str | None = None
    executor_model: str | None = None
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    extra: dict[str, str] = field(default_factory=dict)

    @property
    def has_subq(self) -> bool:
        return bool(self.api_key)

    @classmethod
    def from_env(cls, dotenv_dir: Path | str | None = None) -> Settings:
        base = Path(dotenv_dir) if dotenv_dir is not None else Path.cwd()
        env = dict(_load_dotenv(base / ".env"))
        for k, v in os.environ.items():
            # An empty exported variable (e.g. `--env SUBQ_API_KEY=$SUBQ_API_KEY` when unset)
            # must not clobber a non-empty value in `.env`.
            if v:
                env[k] = v

        def get(name: str) -> str | None:
            v = env.get(name)
            return v if v else None

        max_ctx = int(get("ZEROGREP_MAX_CONTEXT_TOKENS") or DEFAULT_MAX_CONTEXT_TOKENS)
        max_ctx = min(max_ctx, HARD_MAX_CONTEXT_TOKENS)
        return cls(
            api_key=get("SUBQ_API_KEY"),
            base_url=(get("SUBQ_BASE_URL") or SUBQ_BASE_URL).rstrip("/"),
            savant_model=get("ZEROGREP_SAVANT_MODEL") or SAVANT_MODEL,
            snap_model=get("ZEROGREP_SNAP_MODEL") or SNAP_MODEL,
            max_context_tokens=max_ctx,
            request_timeout_s=float(get("ZEROGREP_TIMEOUT_S") or 900.0),
            max_input_tpm=int(get("ZEROGREP_MAX_INPUT_TPM") or CLIENT_MAX_INPUT_TPM),
            executor_provider=get("EXECUTOR_PROVIDER"),
            executor_model=get("EXECUTOR_MODEL"),
            anthropic_api_key=get("ANTHROPIC_API_KEY"),
            openai_api_key=get("OPENAI_API_KEY"),
        )
