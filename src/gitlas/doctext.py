"""Pull the prose that describes a symbol out of its source file.

The M1 benchmark exposed why architecture questions were failing: scoring saw only node
labels and file paths. That is an extremely thin document representation. A question like
"how do we know if the index is out of date" has no lexical overlap with the label
``for_repo()`` or the path ``freshness.py`` -- but it overlaps heavily with that module's
own first line, *"How far behind the graph is, reported on every answer."*

The richest text in a repository is the text developers already wrote to explain
themselves, and we were discarding all of it. This module recovers it.

Deliberately shallow: docstrings, leading comments, and the declaration line. No parsing
of prose, no LLM, no inference. Extraction happens once per sync, not per query.
"""

from __future__ import annotations

import re
from pathlib import Path

__all__ = ["MAX_DOC_CHARS", "extract_docs", "for_node"]

#: Enough to carry a summary sentence or two. Whole docstrings would let one verbose
#: module dominate the IDF table and drown out everything else.
MAX_DOC_CHARS = 400

_TRIPLE = re.compile(r'^\s*(?:[rRbBuUfF]{0,2})("""|\'\'\')')
_COMMENT_PREFIXES = ("#", "//", "*", "///", "--", ";")
_BLOCK_OPEN = re.compile(r"^\s*(/\*\*?|\"\"\"|''')")

#: Files whose prose is the point, not an aside. Their whole leading block is worth more
#: than a code file's, because for a spec or an ADR the text *is* the artifact.
_PROSE_SUFFIXES = {".md", ".mdx", ".rst", ".txt", ".adoc", ".feature"}


def _clean(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text[:MAX_DOC_CHARS]


def _line_number(location: str | None) -> int | None:
    """graphify writes ``"L42"``; tolerate a bare number or nothing at all."""
    if not location:
        return None
    match = re.search(r"(\d+)", str(location))
    return int(match.group(1)) if match else None


def _python_docstring(lines: list[str], start: int) -> str:
    """The triple-quoted string immediately after a declaration, if there is one."""
    for index in range(start, min(start + 4, len(lines))):
        match = _TRIPLE.match(lines[index])
        if not match:
            # Skip continuation lines of a multi-line signature, but stop at real code.
            if lines[index].rstrip().endswith((":", ",", "(")) or not lines[index].strip():
                continue
            return ""
        quote = match.group(1)
        rest = lines[index].split(quote, 1)[1]
        if quote in rest:  # single-line docstring
            return rest.split(quote, 1)[0]
        collected = [rest]
        for tail in lines[index + 1 : index + 25]:
            if quote in tail:
                collected.append(tail.split(quote, 1)[0])
                break
            collected.append(tail)
        return " ".join(collected)
    return ""


def _leading_comments(lines: list[str], start: int) -> str:
    """Comment lines directly above a declaration -- the C/JS/Go convention."""
    collected: list[str] = []
    index = start - 1
    while index >= 0 and len(collected) < 12:
        stripped = lines[index].strip()
        if not stripped:
            if collected:
                break
            index -= 1
            continue
        if stripped.startswith(_COMMENT_PREFIXES) or stripped.endswith("*/"):
            collected.append(stripped.lstrip("/*#-; ").rstrip("*/").strip())
            index -= 1
            continue
        break
    return " ".join(reversed(collected))


def _leading_block(lines: list[str]) -> str:
    """A file's opening docstring or comment banner -- what the module is *for*."""
    head = lines[:40]
    for index, line in enumerate(head):
        if not line.strip():
            continue
        if _BLOCK_OPEN.match(line):
            return _python_docstring(head, index) or " ".join(head[index : index + 8])
        if line.strip().startswith(_COMMENT_PREFIXES):
            collected = []
            for tail in head[index:]:
                if not tail.strip().startswith(_COMMENT_PREFIXES):
                    break
                collected.append(tail.strip().lstrip("/*#-; ").strip())
            return " ".join(collected)
        break
    return ""


def for_node(
    root: Path,
    source_file: str | None,
    source_location: str | None,
    label: str = "",
    *,
    cache: dict[str, list[str]] | None = None,
) -> str:
    """Best-effort descriptive text for one node. Empty string when there is none."""
    if not source_file:
        return ""
    path = Path(root) / source_file
    try:
        if cache is not None and source_file in cache:
            lines = cache[source_file]
        else:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            if cache is not None:
                cache[source_file] = lines
    except OSError:
        return ""
    if not lines:
        return ""

    suffix = path.suffix.lower()
    line_no = _line_number(source_location)

    # A prose artifact (spec, ADR, README) is described by its own opening, not by a
    # declaration -- there isn't one.
    if suffix in _PROSE_SUFFIXES:
        heading = next((ln for ln in lines[:20] if ln.strip()), "")
        body = " ".join(ln for ln in lines[:25] if ln.strip())
        return _clean(f"{heading} {body}")

    # A file node: describe the module.
    is_file_node = bool(label) and source_file.replace("\\", "/").endswith(label)
    # Only a genuine file node describes the whole module. A declaration that happens
    # to sit on line 1 is still a declaration: treating it as the file used to throw
    # its docstring away, and with it any requirement id written there.
    if is_file_node or line_no is None:
        return _clean(_leading_block(lines))

    start = min(max(line_no - 1, 0), len(lines) - 1)
    declaration = lines[start].strip()
    doc = _python_docstring(lines, start + 1) if suffix in (".py", ".pyi") else ""
    if not doc:
        doc = _leading_comments(lines, start)
    if not doc:
        # Even the declaration is worth something: parameter and type names are
        # vocabulary the label alone does not carry.
        doc = declaration
    return _clean(f"{declaration} {doc}" if doc != declaration else declaration)


def extract_docs(root: Path, graph) -> dict[str, str]:
    """Doc text for every node in a graph, keyed by graphify node id."""
    cache: dict[str, list[str]] = {}
    docs: dict[str, str] = {}
    for node_id, attrs in graph.nodes(data=True):
        text = for_node(
            root,
            attrs.get("source_file"),
            attrs.get("source_location"),
            str(attrs.get("label", "")),
            cache=cache,
        )
        if text:
            docs[str(node_id)] = text

    # graphify already knows which prose belongs to which symbol: a docstring becomes a
    # `rationale` node with a `rationale_for` edge to its declaration. Folding that text
    # into the target makes attribution independent of our line arithmetic -- the
    # rationale node itself has a prose label and is rightly never attributable.
    for source, target, attrs in graph.edges(data=True):
        if attrs.get("relation") != "rationale_for":
            continue
        rationale = str(graph.nodes[source].get("label") or "").strip()
        existing = docs.get(str(target), "")
        if rationale and rationale not in existing:
            docs[str(target)] = _clean(f"{existing} {rationale}")
    return docs
