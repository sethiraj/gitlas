"""Artifact classification and identifier scanning.

These two are the foundation the whole traceability layer stands on: a wrong artifact
kind or a phantom identifier becomes a confident, wrong edge, and a wrong edge is worse
than a missing one because the reader cannot tell.
"""

from __future__ import annotations

import pytest

from gitlas.artifacts import classify as _classify
from gitlas.artifacts.ids import DEFAULT_PREFIXES, IdScanner, coverage


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("docs/requirements/REQ-1.md", "requirement"),
        ("specs/login.md", "requirement"),
        ("features/checkout.feature", "requirement"),
        ("docs/adr/0007-use-sqlite.md", "adr"),
        ("decisions/pick-a-db.md", "adr"),
        ("docs/design/overview.md", "design"),
        ("architecture/system.puml", "design"),
        ("runbooks/failover.md", "runbook"),
        ("postmortems/2026-01-outage.md", "incident"),
        ("tests/test_session.py", "test"),
        ("src/auth/session_test.py", "test"),
        ("src/auth/session.py", "code"),
        ("README.md", "doc"),
        ("data/blob.bin", "other"),
    ],
)
def test_classification_by_path(path, expected):
    assert _classify.classify(path).kind == expected


def test_front_matter_type_beats_the_path_heuristic():
    """The author told us what it is; we are only inferring."""
    text = "---\ntype: adr\ntitle: Use JWT\n---\n# Use JWT\n"
    result = _classify.classify("docs/requirements/thing.md", text)
    assert result.kind == "adr"
    assert result.title == "Use JWT"
    assert "front-matter" in result.reason


def test_adr_status_vocabulary_is_a_signal():
    text = "---\nstatus: accepted\n---\n# Something\n"
    assert _classify.classify("notes/whatever.md", text).kind == "adr"


def test_front_matter_parser_ignores_junk():
    fields = _classify.front_matter("---\n# a comment\nkey: value\nnosep\n---\nbody\n")
    assert fields == {"key": "value"}
    assert _classify.front_matter("no front matter here") == {}


def test_title_falls_back_to_first_heading():
    result = _classify.classify("docs/requirements/REQ-9.md", "# REQ-9 Do the thing\n\nbody")
    assert result.title == "REQ-9 Do the thing"


@pytest.mark.parametrize(
    ("path", "is_test"),
    [
        ("tests/test_x.py", True),
        ("src/x_test.go", True),
        ("src/x.spec.ts", True),
        ("src/x.py", False),
        ("tests/fixtures/data.json", False),  # not a code file
    ],
)
def test_is_test_path(path, is_test):
    assert _classify.is_test_path(path) is is_test


# ------------------------------------------------------------------------ identifiers


def test_finds_allowlisted_ids():
    scanner = IdScanner()
    assert scanner.find_ids("Implements REQ-142 and ADR-7") == {"REQ-142", "ADR-7"}


@pytest.mark.parametrize(
    "text",
    [
        "encode as UTF-8",
        "hash with SHA-1",
        "per ISO-8601",
        "use AES-256 encryption",
        "returns HTTP-404",
    ],
)
def test_standards_vocabulary_is_not_an_artifact(text):
    """The failure mode an open [A-Z]+-\\d+ pattern walks straight into.

    Each of these would otherwise become a confident `implements` edge to a requirement
    that does not exist.
    """
    assert IdScanner().find_ids(text) == set()


def test_prefix_allowlist_is_configurable():
    assert IdScanner().find_ids("PROJ-5 done") == set()
    assert IdScanner([*DEFAULT_PREFIXES, "PROJ"]).find_ids("PROJ-5 done") == {"PROJ-5"}


def test_a_configured_prefix_cannot_reintroduce_a_known_non_artifact():
    """Guard against a project key that collides with standards vocabulary."""
    assert IdScanner(["SHA"]).find_ids("SHA-1 digest") == set()


def test_separator_and_case_variants_normalise():
    scanner = IdScanner()
    for text in ("REQ-1", "req-1", "REQ_1", "REQ 1", "Req-01"):
        assert scanner.find_ids(text) == {"REQ-1"}, text


def test_ids_glued_to_other_words_are_not_matched():
    assert IdScanner().find_ids("XREQ-1 and REQ-1X") == set()


def test_implementation_verbs_are_distinguished_from_mentions():
    scanner = IdScanner()
    asserted = scanner.find("Implements REQ-1 fully")[0]
    mention = scanner.find("See REQ-1 for background")[0]
    assert asserted.asserted is True
    assert mention.asserted is False


def test_reverts_do_not_count_as_implementation():
    """A revert is the opposite of an implementation, however it is phrased."""
    ref = IdScanner().find("Revert: this had implemented REQ-1")[0]
    assert ref.asserted is False


def test_evidence_is_captured_verbatim():
    ref = IdScanner().find("fix login: implements REQ-42 for the beta")[0]
    assert "REQ-42" in ref.evidence
    assert "beta" in ref.evidence


def test_coverage_reports_the_convention_rate():
    """A repo without the convention must say so, not silently return nothing."""
    scanner = IdScanner()
    hits, total = coverage(scanner, ["REQ-1 done", "tidy up", "REQ-2 done", "refactor"])
    assert (hits, total) == (2, 4)
    assert coverage(scanner, ["nothing", "here"]) == (0, 2)
