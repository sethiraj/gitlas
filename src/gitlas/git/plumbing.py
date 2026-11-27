"""Typed wrappers over git plumbing. No business logic lives here.

Everything runs with ``-c core.quotepath=false`` and ``-z`` where git supports it, so
paths arrive raw and NUL-separated rather than C-quoted. Output is decoded as UTF-8 with
``surrogateescape``: git stores bytes, Windows checkouts routinely contain paths that are
not valid UTF-8, and losing them silently is worse than carrying surrogates through.

The reason this module exists at all: graphify detects changes by walking the whole
worktree and MD5-hashing anything whose mtime moved. Inside a git repo that work is
already done -- the blob object name *is* a content hash, computed at checkout and
indexed. Reading it back is one process spawn instead of tens of thousands of stats.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "Commit",
    "GitError",
    "branch",
    "default_branch",
    "diff_name_status_raw",
    "diff_worktree_raw",
    "head_sha",
    "is_ancestor",
    "is_dirty",
    "is_repo",
    "log_range",
    "ls_tree_blobs",
    "merge_base",
    "object_exists",
    "run_git",
    "tree_size",
]

_BASE_ARGS = ("-c", "core.quotepath=false")


class GitError(RuntimeError):
    """A git command failed."""

    def __init__(self, args: list[str], returncode: int, stderr: str) -> None:
        self.args_run = args
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"git {' '.join(args)} failed ({returncode}): {stderr.strip()[:400]}")


def run_git(
    root: Path | str,
    *args: str,
    check: bool = True,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    """Run a git command in `root`, returning text decoded with surrogateescape."""
    cmd = ["git", *_BASE_ARGS, *args]
    proc = subprocess.run(
        cmd,
        cwd=str(root),
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    stdout = proc.stdout.decode("utf-8", errors="surrogateescape")
    stderr = proc.stderr.decode("utf-8", errors="surrogateescape")
    if check and proc.returncode != 0:
        raise GitError(list(args), proc.returncode, stderr)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


# ------------------------------------------------------------------ repo interrogation


def is_repo(root: Path | str) -> bool:
    p = run_git(root, "rev-parse", "--git-dir", check=False)
    return p.returncode == 0


def head_sha(root: Path | str) -> str | None:
    """Current commit, or None for an unborn HEAD (a repo with no commits yet)."""
    p = run_git(root, "rev-parse", "HEAD", check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def branch(root: Path | str) -> str | None:
    """Current branch name, or None when detached."""
    p = run_git(root, "rev-parse", "--abbrev-ref", "HEAD", check=False)
    if p.returncode != 0:
        return None
    name = p.stdout.strip()
    return None if name == "HEAD" else name


def object_exists(root: Path | str, sha: str) -> bool:
    """Whether `sha` still names a commit here.

    False after a force-push, a rebase that orphaned it, or a gc. Callers treat that as
    'fall back to a full index', never as an error.
    """
    if not sha:
        return False
    return run_git(root, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0


def is_ancestor(root: Path | str, ancestor: str, descendant: str) -> bool:
    """True when `descendant` is a fast-forward from `ancestor`."""
    return (
        run_git(
            root, "merge-base", "--is-ancestor", ancestor, descendant, check=False
        ).returncode
        == 0
    )


def merge_base(root: Path | str, a: str, b: str) -> str | None:
    p = run_git(root, "merge-base", a, b, check=False)
    return p.stdout.strip() or None if p.returncode == 0 else None


def default_branch(root: Path | str) -> str | None:
    """The remote's default branch, falling back to a local main/master."""
    p = run_git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    if p.returncode == 0 and p.stdout.strip():
        return p.stdout.strip().partition("/")[2] or None
    for candidate in ("main", "master"):
        if (
            run_git(
                root, "rev-parse", "--verify", f"refs/heads/{candidate}", check=False
            ).returncode
            == 0
        ):
            return candidate
    return None


def is_dirty(root: Path | str) -> bool:
    """Whether the worktree has uncommitted tracked changes."""
    return bool(run_git(root, "status", "--porcelain", "-uno", check=False).stdout.strip())


def commit_count(root: Path | str, base: str, head: str = "HEAD") -> int:
    """How many commits `head` is ahead of `base`.

    Powers the ``commits_behind`` an agent uses to judge how much it can trust a pack.
    Returns 0 rather than raising when either ref is gone -- a staleness number is a
    hint, and must never be the thing that fails a query.
    """
    if not base:
        return 0
    p = run_git(root, "rev-list", "--count", f"{base}..{head}", check=False)
    if p.returncode != 0:
        return 0
    try:
        return int(p.stdout.strip())
    except ValueError:
        return 0


def tree_size(root: Path | str, sha: str = "HEAD") -> int:
    """Number of tracked files at `sha` -- the denominator for the escalation guard."""
    p = run_git(root, "ls-tree", "-r", "--name-only", sha, check=False)
    return sum(1 for line in p.stdout.splitlines() if line.strip()) if p.returncode == 0 else 0


# ------------------------------------------------------------------------- tree + diff


def ls_tree_blobs(root: Path | str, sha: str = "HEAD") -> dict[str, str]:
    """Map repo-relative posix path -> blob object id at `sha`.

    The blob id is git's own content hash. It makes an independent MD5/SHA pass over the
    worktree redundant, and it is stable across clones and machines.
    """
    p = run_git(
        root,
        "ls-tree",
        "-r",
        "-z",
        "--format=%(objectname) %(path)",
        sha,
        check=False,
    )
    if p.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for record in p.stdout.split("\0"):
        if not record.strip():
            continue
        oid, _, path = record.partition(" ")
        if path:
            out[path] = oid
    return out


def diff_name_status_raw(root: Path | str, base: str, head: str) -> list[str]:
    """NUL-separated fields of ``git diff --name-status -M -C base..head``.

    Returned unparsed; ``gitlas.git.changeset`` owns interpretation. Rename and copy
    detection is on, which is what lets node identity survive ``git mv``.
    """
    p = run_git(
        root,
        "diff",
        "--name-status",
        "-z",
        "-M90%",
        "-C90%",
        "--find-renames",
        f"{base}..{head}",
        check=False,
    )
    if p.returncode != 0:
        raise GitError(["diff", "--name-status", f"{base}..{head}"], p.returncode, p.stderr)
    return [f for f in p.stdout.split("\0") if f != ""]


def diff_worktree_raw(root: Path | str) -> list[str]:
    """NUL-separated records from ``git status --porcelain=v2 -z`` (uncommitted work)."""
    p = run_git(root, "status", "--porcelain=v2", "-z", check=False)
    return [f for f in p.stdout.split("\0") if f != ""] if p.returncode == 0 else []


# ----------------------------------------------------------------------------- history


@dataclass(frozen=True)
class Commit:
    sha: str
    author: str
    authored_at: str
    subject: str


_LOG_FORMAT = "%H%x00%an%x00%aI%x00%s"


def log_range(root: Path | str, base: str | None, head: str = "HEAD") -> list[Commit]:
    """Commits in ``base..head`` (or all of `head` when base is None), newest first.

    Merges are excluded: their file lists are the union of their parents' and would
    attribute the same change to two commits.
    """
    rev = f"{base}..{head}" if base else head
    p = run_git(root, "log", "--no-merges", f"--format={_LOG_FORMAT}", rev, check=False)
    if p.returncode != 0:
        return []
    commits: list[Commit] = []
    for line in p.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\0")
        if len(parts) >= 4:
            commits.append(Commit(parts[0], parts[1], parts[2], parts[3]))
    return commits
