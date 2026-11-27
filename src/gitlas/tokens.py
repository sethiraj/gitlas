"""Token counting that admits when it is guessing.

graphify budgets with ``char_budget = token_budget * 3``. That is roughly right for
English prose and wrong for source code, where identifiers, punctuation and indentation
push the ratio around considerably -- so a "2000 token" pack can land anywhere from 1400
to 2600. When the whole product claim is "fewer tokens", the measurement cannot be a
guess wearing a precise number's clothing.

Every count therefore carries ``exact``. A modelled number is still useful; silently
presenting it as measured is not.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache

__all__ = ["Count", "count_text", "counter"]

#: Fitted against tokenised source text. Only used when no tokeniser is installed.
_HEURISTIC_CHARS_PER_TOKEN = 3.6


@dataclass(frozen=True)
class Count:
    tokens: int
    exact: bool
    encoder: str

    def __int__(self) -> int:
        return self.tokens


@cache
def _tiktoken_encoding():
    try:
        import tiktoken

        return tiktoken.get_encoding("cl100k_base")
    except Exception:
        return None


def count_text(text: str) -> Count:
    """Count tokens in `text`, exactly where possible."""
    if not text:
        return Count(0, True, "empty")
    enc = _tiktoken_encoding()
    if enc is not None:
        return Count(len(enc.encode(text, disallowed_special=())), True, "cl100k_base")
    return Count(int(len(text) / _HEURISTIC_CHARS_PER_TOKEN) + 1, False, "heuristic")


def counter():
    """Return a callable for hot loops, resolved once."""
    enc = _tiktoken_encoding()
    if enc is not None:
        return lambda s: len(enc.encode(s, disallowed_special=()))
    return lambda s: int(len(s) / _HEURISTIC_CHARS_PER_TOKEN) + 1
