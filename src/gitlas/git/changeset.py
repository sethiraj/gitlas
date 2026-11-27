"""Turn a commit range into the two lists graphify's incremental path wants.

``ChangeSet.rebuild_paths()`` feeds ``_rebuild_code(changed_paths=...)`` and
``ChangeSet.prune_sources()`` feeds ``build_merge(prune_sources=...)``. Those are the
existing upstream contracts; nothing here reinvents them, it just derives them from git
instead of from a filesystem walk.

Rename handling is the reason this file is more than a split() call. Git reports a rename
as one record with an old and a new path; treated naively it looks like a delete plus an
add, which destroys node identity. Keeping ``old_path`` lets the sync layer carry a
stable id across ``git mv``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from gitlas.git import plumbing

__all__ = ["Change", "ChangeSet", "SyncKind", "parse_name_status", "parse_worktree_status"]

SyncKind = Literal["initial", "fastforward", "divergent", "dirty", "noop"]

#: Statuses whose post-change path must be re-extracted.
_REBUILD_STATUSES = frozenset({"A", "M", "R", "C", "T"})


@dataclass(frozen=True)
class Change:
    status: str  # A | M | D | R | C | T (rename/copy scores stripped)
    path: str  # repo-relative posix, post-change
    old_path: str | None = None  # set for R and C
    score: int | None = None  # similarity 0-100, for R and C

    @property
    def is_rename(self) -> bool:
        return self.status == "R" and self.old_path is not None


@dataclass(frozen=True)
class ChangeSet:
    head: str
    kind: SyncKind
    base: str | None = None
    branch: str | None = None
    changes: list[Change] = field(default_factory=list)

    def rebuild_paths(self, root: Path) -> list[Path]:
        """Absolute paths to re-extract. Empty means 'nothing changed'.

        A full rebuild is signalled by passing None to the adapter, not by an empty list
        here -- the distinction matters, because an empty ``changed_paths`` would make
        graphify re-walk everything.
        """
        root = Path(root)
        return [
            root / c.path for c in self.changes if c.status in _REBUILD_STATUSES
        ]

    def prune_sources(self) -> list[str]:
        """Repo-relative posix paths whose nodes must be dropped.

        Deletions, plus the *old* side of every rename -- otherwise the pre-rename
        symbols linger and the graph accumulates ghosts of every moved file.
        """
        out: list[str] = []
        for c in self.changes:
            if c.status == "D":
                out.append(c.path)
            elif c.old_path is not None and c.status == "R":
                out.append(c.old_path)
        return out

    def renames(self) -> list[tuple[str, str]]:
        return [(c.old_path, c.path) for c in self.changes if c.is_rename and c.old_path]

    def __len__(self) -> int:
        return len(self.changes)


def _split_status(raw: str) -> tuple[str, int | None]:
    """``"R100"`` -> ``("R", 100)``; ``"M"`` -> ``("M", None)``."""
    letter = raw[:1]
    digits = raw[1:]
    if digits.isdigit():
        return letter, int(digits)
    return letter, None


def parse_name_status(fields: Iterable[str]) -> list[Change]:
    """Parse the NUL-separated field stream from ``diff --name-status -z``.

    The stream is positional, not line-based: most statuses consume one following path,
    but R and C consume two (old then new). Getting this wrong silently shifts every
    subsequent record, so it is parsed as an explicit cursor rather than by zipping.
    """
    items = list(fields)
    changes: list[Change] = []
    i = 0
    while i < len(items):
        raw_status = items[i]
        i += 1
        if not raw_status:
            continue
        status, score = _split_status(raw_status)

        if status in ("R", "C"):
            if i + 1 >= len(items):
                break  # truncated stream; drop the partial record
            old_path, new_path = items[i], items[i + 1]
            i += 2
            changes.append(
                Change(status=status, path=new_path, old_path=old_path, score=score)
            )
        else:
            if i >= len(items):
                break
            changes.append(Change(status=status, path=items[i], score=score))
            i += 1
    return changes


def parse_worktree_status(fields: Iterable[str]) -> list[Change]:
    """Parse ``git status --porcelain=v2 -z`` into changes for uncommitted work.

    Only the record kinds that carry a path are handled: ``1`` (ordinary change),
    ``2`` (rename/copy, whose original path follows in its own NUL field), and ``?``
    (untracked). Headers (``#``) and unmerged entries (``u``) are skipped -- a conflicted
    file has no single content to extract.
    """
    items = list(fields)
    changes: list[Change] = []
    i = 0
    while i < len(items):
        record = items[i]
        i += 1
        if not record or record[0] == "#":
            continue

        kind = record[0]
        if kind == "?":
            changes.append(Change(status="A", path=record[2:]))
            continue
        if kind == "u":
            continue
        if kind not in ("1", "2"):
            continue

        parts = record.split(" ")
        if len(parts) < 9:
            continue
        xy = parts[1]
        path = " ".join(parts[8:]) if kind == "1" else " ".join(parts[9:])

        if kind == "2":
            # porcelain v2 puts the original path in the NEXT NUL-separated field.
            old_path = items[i] if i < len(items) else None
            i += 1
            changes.append(Change(status="R", path=path, old_path=old_path))
            continue

        status = "D" if "D" in xy else ("A" if "A" in xy else "M")
        changes.append(Change(status=status, path=path))
    return changes


def between(root: Path | str, base: str, head: str) -> list[Change]:
    """Changes between two commits, with rename detection on."""
    return parse_name_status(plumbing.diff_name_status_raw(root, base, head))


def worktree(root: Path | str) -> list[Change]:
    """Uncommitted changes in the worktree."""
    return parse_worktree_status(plumbing.diff_worktree_raw(root))
