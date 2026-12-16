"""Local token estimation calibrated against Savant's authoritative `usage.prompt_tokens`.

Naive chars/4 undercounts code and JSON by up to 2x, so ZeroGrep counts with tiktoken's
`o200k_base` and scales by a multiplier fitted from two live probes (marginal slope, which
cancels the chat-template overhead). Offline, the multiplier defaults to 1.08.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from zerogrep.config import DEFAULT_TOKEN_MULTIPLIER, TOKENIZER_ENCODING

_CAL_LOCK = threading.Lock()


@lru_cache(maxsize=1)
def _encoding():
    try:
        import tiktoken

        return tiktoken.get_encoding(TOKENIZER_ENCODING)
    except Exception:  # offline without a cached BPE file
        return None


def raw_token_count(text: str) -> int:
    """o200k_base token count (or a conservative chars/3.2 fallback when tiktoken is unavailable)."""
    if not text:
        return 0
    enc = _encoding()
    if enc is None:
        return int(len(text) / 3.2) + 1
    return len(enc.encode_ordinary(text))


def calibration_path() -> Path:
    base = os.environ.get("ZEROGREP_CACHE_DIR") or os.path.join(Path.home(), ".cache", "zerogrep")
    return Path(base) / "calibration.json"


@dataclass
class Calibration:
    multiplier: float = DEFAULT_TOKEN_MULTIPLIER
    source: str = "default"
    points: list[dict] | None = None

    def to_dict(self) -> dict:
        return {"multiplier": self.multiplier, "source": self.source, "points": self.points or []}


def load_calibration() -> Calibration:
    if os.environ.get("ZEROGREP_TOKEN_MULTIPLIER"):
        return Calibration(float(os.environ["ZEROGREP_TOKEN_MULTIPLIER"]), "env")
    p = calibration_path()
    try:
        data = json.loads(p.read_text())
        m = float(data["multiplier"])
        if 0.5 <= m <= 3.0:
            return Calibration(m, data.get("source", "cached"), data.get("points"))
    except Exception:
        pass
    return Calibration()


def save_calibration(cal: Calibration) -> Path:
    p = calibration_path()
    with _CAL_LOCK:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cal.to_dict(), indent=2, sort_keys=True))
    return p


def fit_marginal_slope(local_small: int, api_small: int, local_large: int, api_large: int) -> float:
    """Two-point marginal slope d(api_tokens)/d(local_tokens); cancels fixed template overhead."""
    if local_large <= local_small:
        raise ValueError("calibration points must have distinct, increasing local token counts")
    slope = (api_large - api_small) / (local_large - local_small)
    if not (0.5 <= slope <= 3.0):
        raise ValueError(f"implausible calibration slope {slope:.3f}")
    return slope


class TokenCounter:
    """Calibrated token estimator used by the packer, delta tail and TPM pacer."""

    def __init__(self, multiplier: float | None = None) -> None:
        self.calibration = Calibration(multiplier, "explicit") if multiplier else load_calibration()

    @property
    def multiplier(self) -> float:
        return self.calibration.multiplier

    def raw(self, text: str) -> int:
        return raw_token_count(text)

    def count(self, text: str) -> int:
        return int(round(raw_token_count(text) * self.multiplier))

    def from_raw(self, raw: int) -> int:
        return int(round(raw * self.multiplier))
