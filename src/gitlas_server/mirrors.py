"""Server-managed clones: one working tree per (repository, branch).

The worker clones and fetches; the vault then indexes the clone exactly as it indexes a
developer's checkout, so ``sync.py``, branch seeding and identity are reused unchanged.

Every git call runs with a locked-down environment:

* ``GIT_ALLOW_PROTOCOL=https:ssh:file:git`` -- no ``ext::`` transport, which executes an
  arbitrary command and would turn "add a repository" into remote code execution.
* ``GIT_TERMINAL_PROMPT=0`` -- a private repo without credentials fails fast instead of
  hanging the worker on a password prompt nobody will answer.
* No user or system git config, so a host-level ``core.hooksPath`` or credential helper
  cannot leak into the managed clones.

Credentials never go in the URL. A URL carrying ``user:password@`` is refused outright,
because git would write it into the clone's config in clear text. Private repositories
get credentials from an encrypted secret in G2.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from gitlas.config import slug_for_repo, slugify

__all__ = [
    "MirrorError",
    "checkout_path",
    "ensure_checkout",
    "remove_tree",
    "repo_id_for",
    "validate_source",
]

_SCP_LIKE = re.compile(r"^[\w.-]+@[\w.-]+:[\w./~-]+$")
_TIMEOUT = 900


class MirrorError(RuntimeError):
    """Cloning or fetching failed. The message is safe to show an admin."""


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_ALLOW_PROTOCOL="https:ssh:file:git",
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ASKPASS="",
        SSH_ASKPASS="",
    )
    return env


def _git(*args: str, cwd: Path | None = None) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            env=_env(),
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise MirrorError(f"git {args[0]} timed out after {_TIMEOUT}s") from exc
    if proc.returncode != 0:
        raise MirrorError(f"git {args[0]} failed: {proc.stderr.strip()[-500:]}")
    return proc.stdout


def validate_source(url: str, branch: str) -> None:
    """Refuse anything that is not a plain repository location and branch name."""
    if not url or url.startswith("-") or any(ch in url for ch in "\n\r\0"):
        raise MirrorError("invalid repository location")
    if "::" in url:
        raise MirrorError("git remote helpers (`transport::address`) are not allowed")
    if "://" in url:
        parts = urlsplit(url)
        if parts.scheme not in {"https", "ssh", "git", "file"}:
            raise MirrorError(f"unsupported scheme {parts.scheme!r}; use https or ssh")
        if parts.password is not None or (parts.scheme == "https" and parts.username):
            raise MirrorError(
                "credentials must not be embedded in the URL - store them as a secret"
            )
    elif not _SCP_LIKE.match(url) and not Path(url).is_absolute():
        raise MirrorError("use an https/ssh URL, user@host:path, or an absolute local path")
    if not branch or branch.startswith("-"):
        raise MirrorError("invalid branch name")
    _git("check-ref-format", "--branch", branch)


def repo_id_for(url: str) -> str:
    """The vault id the clone will be registered under (the vault derives it the same way)."""
    return slug_for_repo(url)


def checkout_path(checkouts_dir: Path, repo_id: str, branch: str) -> Path:
    return checkouts_dir / repo_id / slugify(branch)


def ensure_checkout(url: str, branch: str, dest: Path) -> str:
    """Clone `branch` of `url` into `dest`, or fast-forward an existing clone to the
    remote tip. Returns the checked-out commit.

    The clone is managed: nobody edits it, so the update is a hard reset to whatever the
    remote says, including after a force-push.
    """
    validate_source(url, branch)
    if not (dest / ".git").exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        _git("clone", "--quiet", "--single-branch", "--no-tags", "--branch", branch,
             "--", url, str(dest))
    else:
        _git("fetch", "--quiet", "--prune", "--no-tags", "origin",
             f"+refs/heads/{branch}:refs/remotes/origin/{branch}", cwd=dest)
        _git("checkout", "--quiet", "-B", branch, f"refs/remotes/origin/{branch}", cwd=dest)
        _git("reset", "--quiet", "--hard", f"refs/remotes/origin/{branch}", cwd=dest)
    return _git("rev-parse", "HEAD", cwd=dest).strip()


def remove_tree(path: Path) -> None:
    """Delete a clone completely, or raise.

    git marks object files read-only, and on Windows that makes ``rmtree`` fail on every
    one of them; ``ignore_errors=True`` would then report success while leaving the whole
    repository on disk. A removal that silently keeps the code is not a removal.
    """
    if not path.exists():
        return

    def _retry(func, target, *_):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_retry)
    else:  # pragma: no cover - 3.11
        shutil.rmtree(path, onerror=_retry)
