"""What each repository imports, read from its source files.

Why not reuse graphify's import edges: measured on graphify 0.9.55, a Python
``from acme_auth.session import validate_token`` whose target lives in another repo
produces **no edge at all** -- unresolved imports are dropped. JavaScript imports do
survive as ``ref_*`` concept nodes, but relying on that would give each ecosystem a
different, upstream-dependent code path. Reading imports directly is deterministic, uses
only the standard library, and does not move when graphify does.

Python goes through ``ast``, so it is exact. JS/TS and Go use anchored regexes over the
import grammar, which is simple enough for that to be reliable; dynamic imports built
from variables are invisible, and that limit is stated rather than papered over.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

__all__ = ["ImportSite", "go_sites", "js_sites", "python_sites", "sites"]

_SKIP_PARTS = frozenset(
    {"node_modules", "vendor", ".venv", "venv", "site-packages", "dist", "build", ".git"}
)
_MAX_BYTES = 1_000_000
_JS_SUFFIXES = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"})

_JS_FROM = re.compile(
    r"""^[ \t]*(?:import|export)\s+(?P<clause>[^'";]*?)\s*from\s*['"](?P<mod>[^'"]+)['"]""", re.M
)
_JS_BARE = re.compile(r"""^[ \t]*import\s*['"](?P<mod>[^'"]+)['"]""", re.M)
_JS_CALL = re.compile(r"""\b(?:require|import)\(\s*['"](?P<mod>[^'"]+)['"]\s*\)""")
_JS_NAMED = re.compile(r"\{([^}]*)\}")

_GO_BLOCK = re.compile(r"^import\s*\((?P<body>.*?)\)", re.M | re.S)
_GO_SINGLE = re.compile(r'^import\s+(?:[\w.]+\s+)?"(?P<mod>[^"]+)"', re.M)
_GO_PATH = re.compile(r'"([^"]+)"')


@dataclass(frozen=True)
class ImportSite:
    repo_id: str
    ecosystem: str  # python | npm | go
    file: str  # repo-relative posix
    line: int
    module: str  # as written: acme_auth.session, @acme/ui/button, github.com/acme/auth
    names: tuple[str, ...] = ()  # symbols imported by name
    #: (imported name, symbol in this file that references it). Python only: it lets an
    #: impact walk reach ``charge()`` rather than stopping at ``charge.py``.
    used_by: tuple[tuple[str, str], ...] = ()


def _readable(root: Path, rel: str) -> str | None:
    if _SKIP_PARTS & set(PurePosixPath(rel).parts):
        return None
    path = Path(root) / rel
    try:
        if path.stat().st_size > _MAX_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


# ------------------------------------------------------------------------------ Python


def _names_referenced(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def python_sites(root: Path, repo_id: str, files: Iterable[str]) -> list[ImportSite]:
    out: list[ImportSite] = []
    for rel in files:
        if not rel.endswith(".py"):
            continue
        text = _readable(root, rel)
        if text is None:
            continue
        try:
            tree = ast.parse(text, filename=rel)
        except (SyntaxError, ValueError):
            continue

        # Which top-level function or class mentions each name. Labels follow graphify:
        # callables get "()", classes do not.
        users: list[tuple[str, set[str]]] = []
        for node in tree.body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                users.append((f"{node.name}()", _names_referenced(node)))
            elif isinstance(node, ast.ClassDef):
                users.append((node.name, _names_referenced(node)))

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bound = alias.asname or alias.name.split(".")[0]
                    used = tuple((alias.name, u) for u, refs in users if bound in refs)
                    out.append(
                        ImportSite(repo_id, "python", rel, node.lineno, alias.name, (), used)
                    )
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                # Relative imports (level > 0) are internal to the repo by definition.
                names = tuple(a.name for a in node.names if a.name != "*")
                used = tuple(
                    (alias.name, user)
                    for alias in node.names
                    if alias.name != "*"
                    for user, refs in users
                    if (alias.asname or alias.name) in refs
                )
                out.append(
                    ImportSite(repo_id, "python", rel, node.lineno, node.module, names, used)
                )
    return out


# ------------------------------------------------------------------------------ JS / TS


def _external_js(module: str) -> bool:
    return not module.startswith((".", "/", "node:", "data:", "http:", "https:"))


def js_sites(root: Path, repo_id: str, files: Iterable[str]) -> list[ImportSite]:
    out: list[ImportSite] = []
    for rel in files:
        if PurePosixPath(rel).suffix not in _JS_SUFFIXES:
            continue
        text = _readable(root, rel)
        if text is None:
            continue
        found: list[tuple[str, int, tuple[str, ...]]] = []
        for match in _JS_FROM.finditer(text):
            names: list[str] = []
            named = _JS_NAMED.search(match.group("clause"))
            if named:
                for part in named.group(1).split(","):
                    # `type Foo` (TS type-only import) still names a symbol the file
                    # depends on; `Foo as Bar` is looked up by its exported name.
                    name = part.strip().removeprefix("type ").split(" as ")[0].strip()
                    if name:
                        names.append(name)
            found.append((match.group("mod"), match.start(), tuple(names)))
        found += [(m.group("mod"), m.start(), ()) for m in _JS_BARE.finditer(text)]
        found += [(m.group("mod"), m.start(), ()) for m in _JS_CALL.finditer(text)]

        seen: set[tuple[int, str]] = set()
        for module, start, names in found:
            line = text.count("\n", 0, start) + 1
            if _external_js(module) and (line, module) not in seen:
                seen.add((line, module))
                out.append(ImportSite(repo_id, "npm", rel, line, module, names))
    return out


# ---------------------------------------------------------------------------------- Go


def go_sites(root: Path, repo_id: str, files: Iterable[str]) -> list[ImportSite]:
    out: list[ImportSite] = []
    for rel in files:
        if not rel.endswith(".go"):
            continue
        text = _readable(root, rel)
        if text is None:
            continue
        found: list[tuple[str, int]] = []
        for block in _GO_BLOCK.finditer(text):
            offset = block.start("body")
            for path in _GO_PATH.finditer(block.group("body")):
                found.append((path.group(1), offset + path.start()))
        for single in _GO_SINGLE.finditer(text):
            found.append((single.group("mod"), single.start()))
        for module, start in found:
            # Standard-library paths have no domain in their first segment ("fmt",
            # "net/http"); anything that could live in another repo does.
            if "." not in module.split("/")[0]:
                continue
            out.append(ImportSite(repo_id, "go", rel, text.count("\n", 0, start) + 1, module))
    return out


def sites(root: Path, repo_id: str, files: Iterable[str]) -> list[ImportSite]:
    tracked = [f.replace("\\", "/") for f in files]
    return (
        python_sites(root, repo_id, tracked)
        + js_sites(root, repo_id, tracked)
        + go_sites(root, repo_id, tracked)
    )
