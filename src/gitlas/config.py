"""Vault location and settings.

One vault holds many repos. It lives outside any of them, because a graph that spans
repositories cannot belong to one of its members, and because indexing artefacts should
never end up in a working tree the user commits from.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

__all__ = ["Settings", "default_home", "slug_for_repo"]

ENV_HOME = "GITLAS_HOME"


def default_home() -> Path:
    """``$GITLAS_HOME``, else ``~/.gitlas``."""
    override = os.environ.get(ENV_HOME)
    return Path(override).expanduser() if override else Path.home() / ".gitlas"


@dataclass(frozen=True)
class Settings:
    home: Path

    @classmethod
    def resolve(cls, home: Path | str | None = None) -> Settings:
        return cls(home=Path(home).expanduser() if home else default_home())

    @property
    def db_path(self) -> Path:
        return self.home / "vault.db"

    @property
    def repos_dir(self) -> Path:
        return self.home / "repos"

    @property
    def queue_path(self) -> Path:
        """Drop-box the post-commit hook appends to. Drained by the refresher."""
        return self.home / "queue.jsonl"

    @property
    def composite_dir(self) -> Path:
        return self.home / "composite"

    def repo_dir(self, repo_id: str) -> Path:
        return self.repos_dir / repo_id

    def graph_dir(self, repo_id: str, branch: str) -> Path:
        """Output directory for one (repo, branch).

        Kept per-branch so switching branches is a delta rather than the destructive
        full rebuild graphify's own post-checkout hook performs. The trailing
        ``graphify-out`` keeps the layout recognisable to anyone who knows graphify.
        """
        return self.repo_dir(repo_id) / "graphs" / slugify(branch) / "graphify-out"


def slugify(value: str) -> str:
    """Filesystem-safe form of a branch or repo name.

    Branch names legally contain ``/`` (``feature/x``), which would otherwise silently
    create nested directories and make two different branches collide with a third.
    """
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in value)
    return safe.strip("-") or "unnamed"


def slug_for_repo(url_or_path: str) -> str:
    """A stable id for a repo: ``host_owner_name`` for URLs, directory name otherwise.

    Deliberately includes the owner: ``acme/api`` and ``contrib/api`` are different
    repositories and must not share a graph.
    """
    text = url_or_path.rstrip("/")
    if text.endswith(".git"):
        text = text[:-4]

    if "://" in text or text.startswith("git@"):
        remainder = text.split("://", 1)[-1] if "://" in text else text.split("@", 1)[-1]
        remainder = remainder.replace(":", "/")
        parts = [p for p in remainder.split("/") if p]
        if len(parts) >= 3:
            host, owner, name = parts[0], parts[-2], parts[-1]
            return slugify(f"{host}_{owner}_{name}")
        return slugify("_".join(parts))

    return slugify(Path(text).name)
