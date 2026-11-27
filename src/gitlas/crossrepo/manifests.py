"""What each repository publishes, read from its package manifest.

Cross-repo links in Gitlas are *declarative* on both sides: a consumer writes an import,
a provider declares the name it publishes. Joining the two needs no inference, which is
why this is Tier 1 and why it ships before any heuristic (route matching, shared type
names) is attempted.

Only the standard library is used: ``tomllib`` for TOML and ``json`` for npm. Manifests
under vendored or installed trees are skipped -- a copy of ``requests`` inside
``.venv`` does not make this repo the provider of ``requests``.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

__all__ = ["Provided", "discover", "norm_python"]

_SKIP_PARTS = frozenset(
    {"node_modules", "vendor", ".venv", "venv", "site-packages", "dist", "build", ".git"}
)
_GO_MODULE = re.compile(r"^\s*module\s+(\S+)", re.M)


@dataclass(frozen=True)
class Provided:
    repo_id: str
    ecosystem: str  # python | npm | go | cargo
    name: str  # as declared: acme-auth, @acme/ui, github.com/acme/auth
    import_roots: tuple[str, ...]  # what a consumer writes in an import
    manifest: str  # repo-relative path of the manifest
    #: Directory (repo-relative, posix) that import paths are relative to. For a Python
    #: src-layout package this is "src"; it lets `acme_auth.session` find its file.
    source_base: str = ""


def norm_python(name: str) -> str:
    """PEP 503-ish normalisation: acme-auth, Acme.Auth and acme_auth are one name."""
    return re.sub(r"[-_.]+", "_", name).lower()


def _skipped(rel: str) -> bool:
    return bool(_SKIP_PARTS & set(PurePosixPath(rel).parts))


def _python(root: Path, repo_id: str, rel: str, files: list[str]) -> Provided | None:
    try:
        data = tomllib.loads((root / rel).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None
    project = data.get("project") or {}
    poetry = (data.get("tool") or {}).get("poetry") or {}
    name = project.get("name") or poetry.get("name")
    if not isinstance(name, str) or not name:
        return None

    base = PurePosixPath(rel).parent
    roots: set[str] = set()
    source_base = str(base) if str(base) != "." else ""
    for candidate in files:
        path = PurePosixPath(candidate)
        if path.name != "__init__.py" or _skipped(candidate):
            continue
        parent = path.parent
        for layout in (base, base / "src"):
            if parent.parent == layout and parent.name not in ("tests", "test"):
                roots.add(parent.name)
                if layout.name == "src":
                    source_base = str(layout) if str(layout) != "." else "src"
    # The distribution name is a fallback import root for single-module packages.
    roots.add(norm_python(name))
    return Provided(repo_id, "python", name, tuple(sorted(roots)), rel, source_base)


def _npm(root: Path, repo_id: str, rel: str) -> Provided | None:
    try:
        data = json.loads((root / rel).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    name = data.get("name") if isinstance(data, dict) else None
    if not isinstance(name, str) or not name or (data.get("private") is True and "/" not in name):
        # A private, unscoped package.json is almost always an app, not a library.
        return None
    base = str(PurePosixPath(rel).parent)
    return Provided(repo_id, "npm", name, (name,), rel, "" if base == "." else base)


def _go(root: Path, repo_id: str, rel: str) -> Provided | None:
    try:
        match = _GO_MODULE.search((root / rel).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    if not match:
        return None
    module = match.group(1)
    return Provided(repo_id, "go", module, (module,), rel)


def _cargo(root: Path, repo_id: str, rel: str) -> Provided | None:
    try:
        data = tomllib.loads((root / rel).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return None
    name = (data.get("package") or {}).get("name")
    if not isinstance(name, str) or not name:
        return None
    return Provided(repo_id, "cargo", name, (name.replace("-", "_"),), rel)


def discover(root: Path, repo_id: str, files: Iterable[str]) -> list[Provided]:
    """Every package this repository publishes, one entry per manifest."""
    tracked = [f.replace("\\", "/") for f in files]
    found: list[Provided] = []
    for rel in tracked:
        if _skipped(rel):
            continue
        name = PurePosixPath(rel).name
        provided = None
        if name == "pyproject.toml":
            provided = _python(Path(root), repo_id, rel, tracked)
        elif name == "package.json":
            provided = _npm(Path(root), repo_id, rel)
        elif name == "go.mod":
            provided = _go(Path(root), repo_id, rel)
        elif name == "Cargo.toml":
            provided = _cargo(Path(root), repo_id, rel)
        if provided is not None:
            found.append(provided)
    return found
