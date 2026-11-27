"""The layering rule, enforced.

CONTEXT.md section 2: only ``gitlas.compat`` may import graphify. This is the single
structural defence against an upstream that ships every one to two days -- if graphify
imports spread through the codebase, a breaking release becomes a week of archaeology
instead of one file to fix.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "gitlas"
ALLOWED_DIR = SRC / "compat"


def _imports_graphify(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(a.name == "graphify" or a.name.startswith("graphify.") for a in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "graphify" or mod.startswith("graphify."):
                return True
    return False


def test_only_compat_imports_graphify():
    offenders = []
    for path in SRC.rglob("*.py"):
        if ALLOWED_DIR in path.parents or path.parent == ALLOWED_DIR:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if _imports_graphify(tree):
            offenders.append(str(path.relative_to(SRC)))

    assert not offenders, (
        "these modules import graphify directly; route them through "
        f"gitlas.compat.adapter instead: {offenders}"
    )


def test_compat_actually_covers_what_we_use():
    """The adapter must expose every capability it declares, so `doctor` stays honest."""
    from gitlas.compat import adapter

    for name in adapter._SPEC:
        assert name in adapter.capabilities()


SERVER = SRC.parent / "gitlas_server"


def _imports(tree: ast.AST, package: str) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(a.name == package or a.name.startswith(package + ".") for a in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == package or mod.startswith(package + "."):
                return True
    return False


def test_core_never_imports_the_server():
    """The core stays an embeddable library: no web framework, no database server."""
    offenders = [
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if _imports(ast.parse(p.read_text(encoding="utf-8")), "gitlas_server")
    ]
    assert not offenders, f"gitlas must not import gitlas_server: {offenders}"


def test_server_never_imports_graphify():
    offenders = [
        str(p.relative_to(SERVER))
        for p in SERVER.rglob("*.py")
        if _imports_graphify(ast.parse(p.read_text(encoding="utf-8")))
    ]
    assert not offenders, f"route graphify through gitlas.compat.adapter: {offenders}"
