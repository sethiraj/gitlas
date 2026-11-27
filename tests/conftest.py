"""Shared fixtures.

Tests build real git repositories in ``tmp_path`` rather than mocking git. The parsing
this project depends on -- NUL-separated fields, rename records, porcelain v2 -- is
exactly the kind of thing a mock gets subtly wrong while staying green, and the cost of
a real repo is a few milliseconds.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


class Repo:
    """A throwaway git repository with a deliberately boring commit API."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def git(self, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(self.root),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout

    def write(self, rel: str, content: str) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message)
        return self.head

    @property
    def head(self) -> str:
        return self.git("rev-parse", "HEAD").strip()


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    """An initialised repo with one commit of small, real Python modules."""
    root = tmp_path / "sample"
    root.mkdir()
    r = Repo(root)
    r.git("init", "-q", "-b", "main")
    r.git("config", "user.name", "t")
    r.git("config", "user.email", "t@t")
    r.git("config", "commit.gpgsign", "false")

    r.write(
        "src/auth/session.py",
        "def validate_token(token):\n"
        "    return bool(token)\n\n\n"
        "def login(user, token):\n"
        "    return validate_token(token)\n",
    )
    r.write(
        "src/auth/__init__.py",
        "from .session import login, validate_token\n",
    )
    r.write(
        "src/billing/charge.py",
        "from src.auth.session import validate_token\n\n\n"
        "def charge(user, token, amount):\n"
        "    if not validate_token(token):\n"
        "        raise ValueError('bad token')\n"
        "    return amount\n",
    )
    r.write("docs/requirements/REQ-1.md", "# REQ-1 Users must authenticate\n")
    r.write("README.md", "# sample\n")
    r.commit("initial")
    return r
