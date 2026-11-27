"""Manifest and import extraction. No graphify involved: both sides are read directly."""

from __future__ import annotations

from pathlib import Path

import pytest

from gitlas.crossrepo import imports, manifests


def _write(root: Path, rel: str, text: str) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return rel


# ---------------------------------------------------------------------------- manifests


def test_python_src_layout_publishes_its_package_roots(tmp_path):
    files = [
        _write(tmp_path, "pyproject.toml", '[project]\nname = "acme-auth"\n'),
        _write(tmp_path, "src/acme_auth/__init__.py", ""),
        _write(tmp_path, "src/acme_auth/session.py", "x = 1\n"),
        _write(tmp_path, "tests/__init__.py", ""),
    ]
    (found,) = manifests.discover(tmp_path, "r", files)
    assert found.ecosystem == "python"
    assert found.name == "acme-auth"
    assert "acme_auth" in found.import_roots
    assert "tests" not in found.import_roots
    assert found.source_base == "src"


def test_python_flat_layout_and_poetry_name(tmp_path):
    files = [
        _write(tmp_path, "pyproject.toml", '[tool.poetry]\nname = "Billing.Core"\n'),
        _write(tmp_path, "billing/__init__.py", ""),
    ]
    (found,) = manifests.discover(tmp_path, "r", files)
    assert set(found.import_roots) >= {"billing", "billing_core"}
    assert found.source_base == ""


def test_npm_scoped_name_is_published(tmp_path):
    files = [_write(tmp_path, "package.json", '{"name": "@acme/ui", "version": "1.0.0"}')]
    (found,) = manifests.discover(tmp_path, "r", files)
    assert found.import_roots == ("@acme/ui",)


def test_private_unscoped_npm_app_publishes_nothing(tmp_path):
    files = [_write(tmp_path, "package.json", '{"name": "shop", "private": true}')]
    assert manifests.discover(tmp_path, "r", files) == []


def test_go_and_cargo(tmp_path):
    files = [
        _write(tmp_path, "go.mod", "module github.com/acme/auth\n\ngo 1.22\n"),
        _write(tmp_path, "Cargo.toml", '[package]\nname = "acme-core"\n'),
    ]
    by_eco = {p.ecosystem: p for p in manifests.discover(tmp_path, "r", files)}
    assert by_eco["go"].import_roots == ("github.com/acme/auth",)
    assert by_eco["cargo"].import_roots == ("acme_core",)


def test_vendored_and_broken_manifests_are_ignored(tmp_path):
    """A copy of a library inside node_modules does not make this repo its provider."""
    files = [
        _write(tmp_path, "node_modules/lodash/package.json", '{"name": "lodash"}'),
        _write(tmp_path, "pyproject.toml", "[project\nname = broken"),
    ]
    assert manifests.discover(tmp_path, "r", files) == []


@pytest.mark.parametrize(
    ("raw", "normal"), [("acme-auth", "acme_auth"), ("Acme.Auth", "acme_auth"), ("a__b", "a_b")]
)
def test_python_name_normalisation(raw, normal):
    assert manifests.norm_python(raw) == normal


# ------------------------------------------------------------------------------ Python


def test_python_from_import_records_names_and_the_functions_using_them(tmp_path):
    rel = _write(
        tmp_path,
        "src/billing/charge.py",
        "import requests\n"
        "from acme_auth.session import validate_token as vt, refresh\n\n\n"
        "def charge(token):\n    return vt(token)\n\n\n"
        "def unrelated():\n    return 1\n",
    )
    found = {s.module: s for s in imports.python_sites(tmp_path, "billing", [rel])}
    site = found["acme_auth.session"]
    assert site.line == 2
    assert site.names == ("validate_token", "refresh")
    # The alias is what the function body uses; the provider lookup needs the real name.
    assert ("validate_token", "charge()") in site.used_by
    assert not any(user == "unrelated()" for _, user in site.used_by)
    assert "requests" in found


def test_python_relative_imports_are_internal(tmp_path):
    rel = _write(tmp_path, "pkg/a.py", "from .b import thing\nfrom . import c\n")
    assert imports.python_sites(tmp_path, "r", [rel]) == []


def test_python_syntax_errors_are_skipped_not_fatal(tmp_path):
    rel = _write(tmp_path, "broken.py", "def (:\n")
    assert imports.python_sites(tmp_path, "r", [rel]) == []


def test_python_import_inside_a_function_counts(tmp_path):
    rel = _write(tmp_path, "m.py", "def f():\n    import acme_auth\n    return acme_auth\n")
    (site,) = imports.python_sites(tmp_path, "r", [rel])
    assert site.module == "acme_auth"
    assert ("acme_auth", "f()") in site.used_by


# ------------------------------------------------------------------------------ JS/TS


def test_js_named_imports_require_and_subpaths(tmp_path):
    rel = _write(
        tmp_path,
        "src/app.ts",
        "import { Button, Card as C } from '@acme/ui';\n"
        "import theme from '@acme/ui/theme';\n"
        "import './styles.css';\n"
        "import local from './local';\n"
        "const _ = require('lodash');\n"
        "import 'node:fs';\n",
    )
    found = {s.module: s for s in imports.js_sites(tmp_path, "shop", [rel])}
    assert found["@acme/ui"].names == ("Button", "Card")
    assert found["@acme/ui"].line == 1
    assert "@acme/ui/theme" in found
    assert "lodash" in found
    assert not any(m.startswith((".", "node:")) for m in found)


def test_js_ignores_node_modules(tmp_path):
    rel = _write(tmp_path, "node_modules/x/index.js", "import y from 'y';\n")
    assert imports.js_sites(tmp_path, "r", [rel]) == []


# ---------------------------------------------------------------------------------- Go


def test_go_block_and_single_imports_skip_the_standard_library(tmp_path):
    rel = _write(
        tmp_path,
        "main.go",
        'package main\n\nimport (\n    "fmt"\n    auth "github.com/acme/auth/session"\n)\n\n'
        'import "net/http"\n',
    )
    found = [s.module for s in imports.go_sites(tmp_path, "r", [rel])]
    assert found == ["github.com/acme/auth/session"]
