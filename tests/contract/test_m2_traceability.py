"""M2 acceptance: requirement -> code -> test, end to end through a real rebuild.

These are the questions no incumbent code graph can answer, so they are the ones that
have to work. Everything drives the installed graphify against a real repository.
"""

from __future__ import annotations

import pytest

from gitlas import sync as _sync
from gitlas import tracequery
from gitlas.config import Settings
from gitlas.vault import Vault

pytestmark = pytest.mark.contract


@pytest.fixture
def sdlc(tmp_path):
    """A repo with requirements, an ADR, implementation, tests and tagged commits."""
    from tests.conftest import Repo

    root = tmp_path / "sdlc"
    root.mkdir()
    repo = Repo(root)
    repo.git("init", "-q", "-b", "main")
    repo.git("config", "user.name", "t")
    repo.git("config", "user.email", "t@t")
    repo.git("config", "commit.gpgsign", "false")

    repo.write(
        "docs/requirements/REQ-1.md",
        "---\ntype: requirement\nid: REQ-1\ntitle: Users must authenticate\n---\n"
        "# REQ-1 Users must authenticate\n",
    )
    repo.write(
        "docs/requirements/REQ-2.md",
        "---\ntype: requirement\nid: REQ-2\ntitle: Tokens expire\n---\n# REQ-2 Tokens expire\n",
    )
    # Deliberately never implemented: the coverage report has to notice.
    repo.write(
        "docs/requirements/REQ-3.md",
        "---\ntype: requirement\nid: REQ-3\ntitle: Remote revocation\n---\n"
        "# REQ-3 Remote revocation\n",
    )
    repo.write(
        "docs/adr/0001-use-jwt.md",
        "---\nstatus: accepted\ntitle: Use JWT\n---\n# ADR-1 Use JWT\n\n"
        "Implemented in src/auth/session.py.\n",
    )
    repo.write(
        "src/auth/session.py",
        '"""Session handling."""\n\n\n'
        "def validate_token(token):\n"
        '    """Validate a bearer token. Implements REQ-1."""\n'
        "    return bool(token)\n\n\n"
        "def token_expired(token, now):\n"
        '    """Expiry window. Implements REQ-2."""\n'
        "    return now > 1800\n",
    )
    # Covers token_expired structurally but never names REQ-2 -- the transitive case.
    repo.write(
        "tests/test_session.py",
        "from src.auth.session import token_expired, validate_token\n\n\n"
        "def test_validate_token():\n"
        '    """Covers REQ-1."""\n'
        "    assert not validate_token('')\n\n\n"
        "def test_token_expires():\n"
        "    assert token_expired('t', 2000)\n",
    )
    repo.commit("REQ-1: implement bearer token validation")
    return repo


@pytest.fixture
def vault(tmp_path):
    return Vault(Settings.resolve(tmp_path / "home"))


def _indexed(vault: Vault, repo) -> str:
    record = vault.add_repo(repo.root)
    _sync.sync_repo(vault, record.repo_id)
    return record.repo_id


def test_artifacts_are_discovered_from_documents(vault, sdlc):
    repo_id = _indexed(vault, sdlc)
    artifacts = {a["artifact_id"]: a for a in vault.artifacts(repo_id)}

    assert {"REQ-1", "REQ-2", "REQ-3"} <= set(artifacts)
    assert artifacts["REQ-1"]["kind"] == "requirement"
    assert artifacts["REQ-1"]["title"] == "Users must authenticate"
    assert artifacts["REQ-1"]["source_file"] == "docs/requirements/REQ-1.md"


def test_forward_trace_reaches_code_and_tests(vault, sdlc):
    """The headline query: REQ-1 -> what implements it, what covers it."""
    repo_id = _indexed(vault, sdlc)
    view = tracequery.forward(vault.conn, repo_id, "REQ-1")

    assert view.resolved is not None
    implementers = {h.label for h in view.implementations}
    assert "validate_token()" in implementers, f"got {implementers}"

    covering = {h.label for h in view.tests}
    assert "test_validate_token()" in covering, f"got {covering}"

    for hop in view.implementations + view.tests:
        assert hop.evidence, "every edge must carry checkable evidence"
        assert hop.tier in ("A", "B")


def test_a_requirement_document_does_not_implement_itself(vault, sdlc):
    """Circular attribution: REQ-1.md mentions REQ-1, but it is not an implementation."""
    repo_id = _indexed(vault, sdlc)
    view = tracequery.forward(vault.conn, repo_id, "REQ-1")
    sources = {h.source_file for h in view.implementations if h.source_file}
    assert not any("docs/requirements" in s for s in sources), (
        f"an artifact document was reported as implementing itself: {sources}"
    )


def test_prose_nodes_are_not_reported_as_implementations(vault, sdlc):
    """graphify emits docstring-labelled nodes; they are sentences, not symbols."""
    repo_id = _indexed(vault, sdlc)
    view = tracequery.forward(vault.conn, repo_id, "REQ-1")
    for hop in view.implementations:
        assert " " not in hop.label, f"a sentence was reported as an implementation: {hop.label!r}"


def test_backward_trace_answers_why_this_code_exists(vault, sdlc):
    repo_id = _indexed(vault, sdlc)
    view = tracequery.backward(vault.conn, repo_id, "validate_token")

    assert view.resolved is not None
    assert any("REQ-1" in hop.label for hop in view.requirements), (
        f"expected REQ-1, got {[h.label for h in view.requirements]}"
    )


def test_transitive_coverage_credits_a_test_that_never_names_the_requirement(vault, sdlc):
    """test_token_expires covers token_expired, which implements REQ-2.

    Most teams tag the implementation and never the test. Without composing these two
    facts, a thoroughly tested requirement reads as untested -- a false alarm in the one
    report people actually act on.
    """
    repo_id = _indexed(vault, sdlc)
    view = tracequery.forward(vault.conn, repo_id, "REQ-2")
    covering = {h.label for h in view.tests}
    assert covering, "REQ-2 should be covered transitively via token_expired"
    derived = [h for h in view.tests if "transitive" in h.evidence]
    assert derived, "the transitive edge should say so in its evidence"
    assert all(h.confidence < 1.0 for h in derived), (
        "a derived edge must be less confident than the facts it composes"
    )


def test_coverage_flags_the_requirement_nobody_built(vault, sdlc):
    """The unvalidated-requirements query the traceability literature calls the point."""
    repo_id = _indexed(vault, sdlc)
    report = tracequery.coverage(vault.conn, repo_id, kind="requirement")

    assert report.total == 3
    unimplemented = {aid for aid, _ in report.unimplemented}
    assert "REQ-3" in unimplemented
    assert "REQ-1" not in unimplemented
    assert "REQ-3" in {aid for aid, _ in report.untested}


def test_trace_survives_a_rename(vault, sdlc):
    """Edges are anchored to stable_uid, so `git mv` must not break traceability."""
    repo_id = _indexed(vault, sdlc)
    before = {h.label for h in tracequery.forward(vault.conn, repo_id, "REQ-1").implementations}

    sdlc.git("mv", "src/auth/session.py", "src/auth/tokens.py")
    sdlc.commit("move session to tokens")
    _sync.sync_repo(vault, repo_id)

    view = tracequery.forward(vault.conn, repo_id, "REQ-1")
    after = {h.label for h in view.implementations}
    assert "validate_token()" in after, f"traceability lost across a rename; got {after}"
    assert before & after
    assert any(
        h.source_file == "src/auth/tokens.py" for h in view.implementations if h.source_file
    ), "the edge should now point at the new path"


def test_an_unknown_target_resolves_to_nothing_rather_than_guessing(vault, sdlc):
    repo_id = _indexed(vault, sdlc)
    assert tracequery.forward(vault.conn, repo_id, "REQ-999").resolved is None
    assert tracequery.backward(vault.conn, repo_id, "no_such_symbol").resolved is None


def test_commit_coverage_is_reported(vault, sdlc):
    """A repo without the id convention must say so rather than look broken."""
    record = vault.add_repo(sdlc.root)
    result = _sync.sync_repo(vault, record.repo_id)
    hits, total = result.trace.commit_coverage
    assert total >= 1
    assert hits >= 1
    assert "% of commits reference an artifact id" in result.trace.summary()


def test_repo_without_the_convention_reports_empty_not_broken(vault, tmp_path):
    """Most repositories have no REQ- convention at all.

    That is a finding about the repository, and saying so plainly is far more useful
    than an empty traceability graph the user reads as a bug.
    """
    from tests.conftest import Repo

    root = tmp_path / "plain"
    root.mkdir()
    plain = Repo(root)
    plain.git("init", "-q", "-b", "main")
    plain.git("config", "user.name", "t")
    plain.git("config", "user.email", "t@t")
    plain.git("config", "commit.gpgsign", "false")
    plain.write("src/thing.py", 'def thing():\n    return 1\n')
    plain.commit("add thing")

    repo_id = _indexed(vault, plain)
    report = tracequery.coverage(vault.conn, repo_id)
    assert report.total == 0
    assert "no artifacts found" in report.render()
    assert "convention" in report.render()
