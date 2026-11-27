"""M3-B acceptance: two real repositories, one importing a package the other publishes.

The questions that must now work are the ones a single-repo graph cannot answer: "what in
billing breaks if validate_token changes in acme-auth?", and a pack that cites both.
"""

from __future__ import annotations

import pytest

from gitlas import compose as _compose
from gitlas import sync as _sync
from gitlas.surfaces.sdk import Gitlas
from tests.conftest import Repo

pytestmark = pytest.mark.contract

AUTH_SESSION = (
    '"""Session handling."""\n\n\n'
    "def validate_token(token):\n"
    '    """Validate a bearer token. Implements REQ-1."""\n'
    "    return bool(token)\n"
)
BILLING_CHARGE = (
    "from acme_auth.session import validate_token\n\n\n"
    "def charge(token, amount):\n"
    "    if not validate_token(token):\n"
    "        raise ValueError('bad token')\n"
    "    return amount\n\n\n"
    "def refund(amount):\n"
    "    return -amount\n"
)


def _make(tmp_path, name: str, files: dict[str, str], message: str) -> Repo:
    root = tmp_path / name
    root.mkdir()
    repo = Repo(root)
    repo.git("init", "-q", "-b", "main")
    for key, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
        repo.git("config", key, value)
    for rel, text in files.items():
        repo.write(rel, text)
    repo.commit(message)
    return repo


@pytest.fixture
def vault(tmp_path):
    auth = _make(
        tmp_path,
        "acme-auth",
        {
            "pyproject.toml": '[project]\nname = "acme-auth"\n',
            "src/acme_auth/__init__.py": "",
            "src/acme_auth/session.py": AUTH_SESSION,
            "docs/requirements/REQ-1.md": "---\ntype: requirement\nid: REQ-1\n"
            "title: Users must authenticate\n---\n# REQ-1\n",
        },
        "REQ-1: token validation",
    )
    billing = _make(
        tmp_path,
        "billing",
        {
            "pyproject.toml": '[project]\nname = "billing"\ndependencies = ["acme-auth"]\n',
            "src/billing/__init__.py": "",
            "src/billing/charge.py": BILLING_CHARGE,
        },
        "charge using acme-auth",
    )
    g = Gitlas(tmp_path / "home")
    for repo in (auth, billing):
        record = g.vault.add_repo(repo.root)
        _sync.sync_repo(g.vault, record.repo_id)
    g.link()
    yield g, auth, billing
    g.close()


def _label_ids(graph, label: str) -> list[str]:
    return [n for n, d in graph.nodes(data=True) if d.get("label") == label]


def test_repository_dependency_is_found_with_evidence(vault):
    g, _, _ = vault
    deps = g.dependencies()
    assert [(src, dst) for src, dst, _ in deps] == [("billing", "acme-auth")]
    evidence = deps[0][2]
    assert "src/billing/charge.py:L1" in evidence
    assert "acme-auth" in evidence and "pyproject.toml" in evidence


def test_symbol_link_reaches_the_function_that_uses_the_import(vault):
    """charge() uses validate_token; refund() does not, so only charge() is linked."""
    g, _, _ = vault
    rows = g.vault.conn.execute(
        "SELECT s.label AS src, d.label AS dst, x.confidence AS c FROM xrepo_edges x "
        "JOIN node_identity s ON s.stable_uid = x.src_uid "
        "JOIN node_identity d ON d.stable_uid = x.dst_uid "
        "WHERE x.relation = 'references'"
    ).fetchall()
    pairs = {(r["src"], r["dst"]) for r in rows}
    assert ("charge()", "validate_token()") in pairs
    assert not any(src == "refund()" for src, _ in pairs)
    assert all(r["c"] == 1.0 for r in rows), "a module-path match is exact"


def test_composite_keeps_edge_direction(vault):
    g, _, _ = vault
    graph, _, freshness = g._composite_view()
    assert graph.is_directed()
    (charge,) = _label_ids(graph, "charge()")
    (validate,) = _label_ids(graph, "validate_token()")
    assert _compose.split_id(charge)[0] == "billing"
    assert graph.has_edge(charge, validate)
    assert not graph.has_edge(validate, charge), "direction is the point of composing ourselves"
    assert set(freshness["repos"]) == {"acme-auth", "billing"}


def test_pack_without_repo_cites_both_repositories(vault):
    g, _, _ = vault
    pack = g.pack("charge validate token")
    roots = {ref.source_file.split("/")[0] for ref in pack.refs if ref.source_file}
    assert {"billing", "acme-auth"} <= roots, pack.render()
    assert "billing/src/billing/charge.py" in pack.render()


def test_impact_crosses_the_repository_boundary(vault):
    """The question a per-repo graph cannot answer."""
    g, _, _ = vault
    report = g.impact("validate_token")
    affected = {(h.label, (h.source_file or "").split("/")[0]) for h in report.affected}
    assert ("charge()", "billing") in affected, report.render()
    assert not any(label == "refund()" for label, _ in affected)
    assert "REQ-1" in {aid for aid, _ in report.requirements}


def test_source_follows_a_composite_handle_into_the_right_repository(vault):
    g, _, _ = vault
    pack = g.pack("charge validate token")
    handle = next(r.handle for r in pack.refs if r.label == "charge()")
    snip = g.source([handle]).snippets[0]
    assert snip.error is None, snip.error
    assert "def charge" in snip.text and "def refund" not in snip.text


def test_source_path_ref_can_name_its_repository(vault):
    g, _, _ = vault
    snip = g.source(["acme-auth/src/acme_auth/session.py:L4"]).snippets[0]
    assert snip.error is None, snip.error
    assert "def validate_token" in snip.text


def test_trace_without_repo_searches_every_repository(vault):
    g, _, _ = vault
    view = g.trace("REQ-1")
    assert any(h.label == "validate_token()" for h in view.implementations)


def test_repo_listing_shows_the_dependency(vault):
    g, _, _ = vault
    billing = next(s for s in g.repos() if s.repo_id == "billing")
    assert billing.depends_on == ["acme-auth"]
    assert "depends on: acme-auth" in billing.render()


def test_dependency_disappears_when_the_import_is_removed(vault):
    g, _, billing = vault
    billing.write("src/billing/charge.py", "def charge(token, amount):\n    return amount\n")
    billing.commit("drop acme-auth")
    message = g.sync(wait=True)
    assert "cross-repo:" in message, "sync must relink once repos changed"
    assert g.dependencies() == []


def test_two_publishers_of_one_import_root_are_not_linked(vault, tmp_path):
    """Picking one would be a guess; a wrong cross-repo edge misleads an impact report."""
    g, _, _ = vault
    fork = _make(
        tmp_path,
        "auth-fork",
        {
            "pyproject.toml": '[project]\nname = "auth-fork"\n',
            "src/acme_auth/__init__.py": "",
            "src/acme_auth/session.py": AUTH_SESSION,
        },
        "fork",
    )
    record = g.vault.add_repo(fork.root)
    _sync.sync_repo(g.vault, record.repo_id)
    result = g.link()
    assert "acme_auth" in result.ambiguous
    assert g.dependencies() == []
