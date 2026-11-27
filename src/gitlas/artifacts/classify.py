"""What kind of SDLC artifact is this file?

Every code-graph tool in this space sees exactly one artifact kind: source. The whole
point of Gitlas is that a requirement, the decision that shaped it, the code that
implements it and the test that covers it are one connected story -- and you cannot
connect them without first knowing which is which.

Classification is deliberately **deterministic**: path conventions and front-matter, no
LLM, no guessing. A wrong artifact kind propagates into every traceability edge built on
top of it, and a wrong edge is worse than a missing one because the reader cannot tell.
When nothing matches, the answer is ``code`` or ``other``, never a guess.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

__all__ = ["ArtifactKind", "classify", "front_matter", "is_test_path"]

ArtifactKind = Literal[
    "requirement", "adr", "design", "test", "runbook", "incident", "code", "doc", "other"
]

#: Directory names that identify a kind regardless of depth. Ordered: the first match
#: wins, so the more specific conventions come first.
_DIR_SIGNALS: tuple[tuple[str, ArtifactKind], ...] = (
    ("requirements", "requirement"),
    ("specs", "requirement"),
    ("spec", "requirement"),
    ("stories", "requirement"),
    ("features", "requirement"),
    ("adr", "adr"),
    ("adrs", "adr"),
    ("decisions", "adr"),
    ("rfcs", "design"),
    ("rfc", "design"),
    ("design", "design"),
    ("designs", "design"),
    ("architecture", "design"),
    ("runbooks", "runbook"),
    ("runbook", "runbook"),
    ("postmortems", "incident"),
    ("postmortem", "incident"),
    ("incidents", "incident"),
    ("tests", "test"),
    ("test", "test"),
    ("spec_tests", "test"),
)

#: ADRs are conventionally numbered files: 0007-use-sqlite.md
_ADR_FILENAME = re.compile(r"^\d{3,4}[-_]")

_TEST_FILENAME = re.compile(r"(^test_|_test$|\.test$|\.spec$|^spec_)", re.IGNORECASE)

_DOC_SUFFIXES = {".md", ".mdx", ".rst", ".txt", ".adoc"}
_DESIGN_SUFFIXES = {".puml", ".drawio", ".plantuml", ".mmd"}
_CODE_SUFFIXES = {
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".java",
    ".kt", ".kts", ".scala", ".rb", ".cs", ".c", ".h", ".cpp", ".cc", ".hpp", ".php",
    ".swift", ".lua", ".sh", ".bash", ".sql", ".vue", ".svelte", ".dart", ".ex", ".exs",
}

_FRONT_MATTER = re.compile(r"^---\s*\n(.*?)\n---\s*(\n|$)", re.DOTALL)

#: Front-matter `type:` values we honour verbatim. An explicit declaration by the author
#: beats any path heuristic, because they know and we are inferring.
_DECLARED_KINDS: dict[str, ArtifactKind] = {
    "requirement": "requirement",
    "requirements": "requirement",
    "story": "requirement",
    "user-story": "requirement",
    "spec": "requirement",
    "adr": "adr",
    "decision": "adr",
    "design": "design",
    "rfc": "design",
    "runbook": "runbook",
    "incident": "incident",
    "postmortem": "incident",
    "test": "test",
}


@dataclass(frozen=True)
class Classification:
    kind: ArtifactKind
    #: Why we decided. Surfaced in `gitlas trace` so a wrong call is debuggable rather
    #: than mysterious.
    reason: str
    title: str | None = None


def front_matter(text: str) -> dict[str, str]:
    """Parse a leading YAML-ish front-matter block.

    A deliberately tiny parser: flat ``key: value`` pairs only. Pulling in a YAML
    dependency to read two keys, and inheriting its arbitrary-object surface, is a poor
    trade for a tool that reads files from repositories it did not write.
    """
    match = _FRONT_MATTER.match(text or "")
    if not match:
        return {}
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition(":")
        if not sep:
            continue
        fields[key.strip().lower()] = value.strip().strip("\"'")
    return fields


def is_test_path(path: str) -> bool:
    """Whether this path looks like a test, by directory or by filename convention."""
    posix = PurePosixPath(str(path).replace("\\", "/"))
    parts = {p.lower() for p in posix.parts[:-1]}
    if parts & {"tests", "test", "__tests__", "spec", "specs"} and posix.suffix in _CODE_SUFFIXES:
        return True
    return bool(_TEST_FILENAME.search(posix.stem))


def _first_heading(text: str) -> str | None:
    for line in (text or "").splitlines()[:40]:
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip() or None
        if stripped.lower().startswith("feature:"):
            return stripped.split(":", 1)[1].strip() or None
    return None


def classify(path: str, text: str | None = None) -> Classification:
    """Decide what `path` is. `text` is optional but sharpens the answer.

    Precedence, strongest evidence first:
    1. an explicit ``type:`` in front-matter -- the author told us;
    2. filename and directory conventions;
    3. file extension.
    """
    posix = PurePosixPath(str(path).replace("\\", "/"))
    suffix = posix.suffix.lower()
    lowered_parts = [p.lower() for p in posix.parts]
    title = None

    if text and suffix in _DOC_SUFFIXES:
        fields = front_matter(text)
        title = fields.get("title") or _first_heading(text)
        declared = _DECLARED_KINDS.get(fields.get("type", "").lower())
        if declared:
            return Classification(declared, f"front-matter type: {fields['type']}", title)
        if fields.get("status", "").lower() in ("accepted", "superseded", "proposed", "rejected"):
            # The ADR lifecycle vocabulary is distinctive enough to be a signal on its own.
            return Classification("adr", f"front-matter status: {fields['status']}", title)

    # Gherkin is unambiguous: the format exists only to express requirements.
    if suffix == ".feature":
        return Classification("requirement", "gherkin feature file", title or posix.stem)

    if is_test_path(str(path)):
        return Classification("test", "test path convention", title)

    for part in lowered_parts[:-1]:
        for directory, kind in _DIR_SIGNALS:
            if part == directory:
                return Classification(kind, f"directory '{part}'", title)

    if suffix in _DOC_SUFFIXES and _ADR_FILENAME.match(posix.stem):
        return Classification("adr", "numbered ADR filename", title or posix.stem)

    if suffix in _DESIGN_SUFFIXES:
        return Classification("design", f"diagram file ({suffix})", title)
    if suffix in _CODE_SUFFIXES:
        return Classification("code", f"source file ({suffix})", title)
    if suffix in _DOC_SUFFIXES:
        return Classification("doc", f"document ({suffix})", title)
    return Classification("other", "unrecognised", title)
