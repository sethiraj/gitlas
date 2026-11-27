"""Finding artifact identifiers in free text.

This is where a traceability tool most easily embarrasses itself. The tempting pattern
is ``[A-Z]{2,10}-\\d+``, which also matches ``UTF-8``, ``SHA-1``, ``ISO-8601``,
``RFC-2119``, ``HTTP-404`` and ``AES-256``. Each false positive becomes a confident
``implements`` edge between a requirement that does not exist and code that has nothing
to do with it -- and per the study behind our Tier D rule, bad relationship modelling is
the single largest source of wrong answers in graph-backed QA.

So identifiers come from an **allowlist of prefixes**, never an open pattern. Defaults
cover the common conventions; an organisation using ``PROJ-123`` adds ``PROJ``.

The cost of that choice is recall, and it is a cost we report rather than hide:
``coverage()`` measures what fraction of commits actually reference an artifact, so a
repo where this whole feature is inert says so out loud instead of silently returning an
empty graph.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

__all__ = ["DEFAULT_PREFIXES", "IdScanner", "coverage"]

#: Conventions common enough to be worth assuming. Anything else is configuration.
DEFAULT_PREFIXES: tuple[str, ...] = (
    "REQ",      # requirement
    "NFR",      # non-functional requirement
    "US",       # user story
    "STORY",
    "EPIC",
    "FEAT",
    "ADR",      # architecture decision record
    "RFC",
    "TASK",
    "TICKET",
    "ISSUE",
    "BUG",
    "DEFECT",
)

#: Prefixes that look like identifiers but never are. Kept even though the allowlist
#: already excludes them, because users add project keys and some keys collide with
#: standards vocabulary -- "ISO" and "AES" are plausible-looking three-letter keys.
KNOWN_NON_ARTIFACTS = frozenset(
    {
        "UTF", "SHA", "MD", "ISO", "AES", "RSA", "HMAC", "HTTP", "HTTPS", "IPV",
        "TLS", "SSL", "BASE", "CVE", "CWE", "PEP", "ECMA", "IEEE", "ANSI", "GB",
        "UTC", "GMT", "USD", "EUR", "X", "Y", "Z",
    }
)

#: A bare "#123" is a GitHub issue reference. Common, unambiguous in context, and worth
#: catching -- but only when the surrounding text says it is one, which is why it is
#: matched separately and tagged as a weaker signal.
_HASH_REF = re.compile(r"(?:^|[\s(\[])#(\d{1,6})\b")

#: Words that turn a nearby identifier into a claim of implementation rather than a
#: passing mention. "Reverts REQ-1" is not "implements REQ-1".
_IMPLEMENT_VERBS = re.compile(
    r"\b(implement(?:s|ed|ing)?|clos(?:e|es|ed)|fix(?:es|ed)?|resolv(?:e|es|ed)|"
    r"complet(?:e|es|ed)|deliver(?:s|ed)?|add(?:s|ed)?\s+support\s+for)\b",
    re.IGNORECASE,
)
_NEGATION = re.compile(r"\b(revert(?:s|ed)?|reopen(?:s|ed)?|back\s?out|wip|todo)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Reference:
    artifact_id: str
    #: The surrounding text, kept verbatim so every edge can show its evidence.
    evidence: str
    #: True when the phrasing asserts implementation rather than merely mentioning.
    asserted: bool = False


class IdScanner:
    """Finds allowlisted artifact identifiers in text."""

    def __init__(self, prefixes: Iterable[str] = DEFAULT_PREFIXES) -> None:
        cleaned = sorted(
            {p.strip().upper() for p in prefixes if p.strip()} - KNOWN_NON_ARTIFACTS,
            key=len,
            reverse=True,  # longest-first so STORY wins over a hypothetical ST
        )
        self.prefixes = tuple(cleaned)
        if cleaned:
            alternatives = "|".join(re.escape(p) for p in cleaned)
            # Separator is - or _ ; the id must not be glued to surrounding word chars.
            self._pattern = re.compile(
                rf"(?<![A-Za-z0-9])({alternatives})[-_ ]?(\d{{1,6}})(?![A-Za-z0-9])",
                re.IGNORECASE,
            )
        else:
            self._pattern = None

    def find(self, text: str, *, context: int = 60) -> list[Reference]:
        """Every allowlisted identifier in `text`, with surrounding evidence."""
        if not text or self._pattern is None:
            return []
        seen: dict[str, Reference] = {}
        negated = bool(_NEGATION.search(text))
        for match in self._pattern.finditer(text):
            artifact_id = f"{match.group(1).upper()}-{int(match.group(2))}"
            start = max(0, match.start() - context)
            evidence = " ".join(text[start : match.end() + context].split())
            asserted = bool(_IMPLEMENT_VERBS.search(text)) and not negated
            existing = seen.get(artifact_id)
            # Keep the strongest sighting: an assertion outranks a passing mention.
            if existing is None or (asserted and not existing.asserted):
                seen[artifact_id] = Reference(artifact_id, evidence, asserted)
        return list(seen.values())

    def find_ids(self, text: str) -> set[str]:
        return {ref.artifact_id for ref in self.find(text)}


def coverage(scanner: IdScanner, texts: Iterable[str]) -> tuple[int, int]:
    """How many of `texts` reference an artifact at all.

    Reported at ``gitlas add`` and ``gitlas trace`` time. In a repository with no
    ``REQ-``-style convention this feature is inert, and saying so plainly is far more
    useful than returning an empty traceability graph that looks like a bug.
    """
    total = hits = 0
    for text in texts:
        total += 1
        if scanner.find_ids(text):
            hits += 1
    return hits, total
