"""Vault registration and sync planning.

Planning is tested separately from application because it is what runs on every
refresher tick: it must be correct *and* free of side effects.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from gitlas import sync as _sync
from gitlas.config import Settings, slug_for_repo
from gitlas.vault import Vault, VaultError


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    return Vault(Settings.resolve(tmp_path / "home"))


def test_add_and_list(vault, repo):
    record = vault.add_repo(repo.root, name="demo")
    assert record.name == "demo"
    assert record.head_sha == repo.head
    assert record.tracked_branch == "main"
    assert [r.repo_id for r in vault.list_repos()] == [record.repo_id]


def test_add_is_idempotent(vault, repo):
    first = vault.add_repo(repo.root)
    second = vault.add_repo(repo.root)
    assert first.repo_id == second.repo_id
    assert len(vault.list_repos()) == 1


def test_add_rejects_a_non_repository(vault, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(VaultError):
        vault.add_repo(plain)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/acme/api.git", "github.com_acme_api"),
        ("git@github.com:acme/api.git", "github.com_acme_api"),
        ("https://gitlab.com/group/sub/api", "gitlab.com_sub_api"),
    ],
)
def test_repo_slug_includes_the_owner(url, expected):
    """acme/api and contrib/api are different repos and must not share a graph."""
    assert slug_for_repo(url) == expected


def test_branch_slug_flattens_slashes(tmp_path):
    settings = Settings.resolve(tmp_path)
    path = settings.graph_dir("r", "feature/new-thing")
    assert "feature-new-thing" in str(path)
    # A branch name must not create nested directories.
    assert "feature/new-thing" not in str(path).replace("\\", "/")


def test_plan_initial_when_never_indexed(vault, repo):
    record = vault.add_repo(repo.root)
    plan = _sync.plan_sync(record)
    assert plan.kind == "initial"
    assert plan.full_rebuild is True
    assert plan.head == repo.head


def test_plan_noop_when_up_to_date(vault, repo):
    record = vault.add_repo(repo.root)
    vault.mark_indexed(record.repo_id, sha=repo.head, branch="main")
    plan = _sync.plan_sync(vault.get_repo(record.repo_id))
    assert plan.kind == "noop"
    assert plan.is_noop


def test_plan_fastforward_lists_only_changed_files(vault, repo):
    record = vault.add_repo(repo.root)
    vault.mark_indexed(record.repo_id, sha=repo.head, branch="main")

    repo.write("src/auth/session.py", "def validate_token(t):\n    return len(t) > 2\n")
    repo.commit("tweak")

    plan = _sync.plan_sync(vault.refresh_head(record.repo_id))
    assert plan.kind == "fastforward"
    assert plan.full_rebuild is False
    assert len(plan.changes) == 1
    assert plan.to_changeset().rebuild_paths(repo.root) == [repo.root / "src/auth/session.py"]


def test_plan_falls_back_to_initial_when_history_was_rewritten(vault, repo):
    """A force-push must degrade to a full index, never raise."""
    record = vault.add_repo(repo.root)
    vault.mark_indexed(record.repo_id, sha="0" * 40, branch="main")

    plan = _sync.plan_sync(vault.refresh_head(record.repo_id))
    assert plan.kind == "initial"
    assert "no longer exists" in plan.reason


def test_plan_detects_divergence_after_a_branch_switch(vault, repo):
    record = vault.add_repo(repo.root)
    vault.mark_indexed(record.repo_id, sha=repo.head, branch="main")
    main_head = repo.head

    repo.git("checkout", "-q", "-b", "feature")
    repo.write("src/feature.py", "def f():\n    return 1\n")
    repo.commit("feature")
    repo.git("checkout", "-q", "main")
    repo.write("src/mainline.py", "def m():\n    return 2\n")
    repo.commit("mainline")
    repo.git("checkout", "-q", "feature")

    plan = _sync.plan_sync(vault.refresh_head(record.repo_id))
    assert plan.kind in ("fastforward", "divergent")
    assert plan.base == main_head
    assert plan.branch == "feature"


def test_plan_sees_uncommitted_work(vault, repo):
    record = vault.add_repo(repo.root)
    vault.mark_indexed(record.repo_id, sha=repo.head, branch="main")
    repo.write("src/auth/session.py", "def validate_token(t):\n    return True\n")

    plan = _sync.plan_sync(vault.refresh_head(record.repo_id))
    assert plan.kind == "dirty"
    assert plan.changes


def test_plan_is_side_effect_free(vault, repo):
    """The refresher runs this constantly; it must not mutate anything."""
    record = vault.add_repo(repo.root)
    before = vault.get_repo(record.repo_id)
    _sync.plan_sync(before)
    after = vault.get_repo(record.repo_id)
    assert (before.indexed_sha, before.graph_epoch) == (after.indexed_sha, after.graph_epoch)


def test_commits_are_recorded(vault, repo):
    from gitlas.git import plumbing

    record = vault.add_repo(repo.root)
    base = repo.head
    repo.write("x.py", "X = 1\n")
    repo.commit("add x")

    recorded = vault.record_commits(record.repo_id, plumbing.log_range(repo.root, base, "HEAD"))
    assert recorded == 1
    rows = vault.conn.execute(
        "SELECT subject FROM commits WHERE repo_id = ?", (record.repo_id,)
    ).fetchall()
    assert [r["subject"] for r in rows] == ["add x"]


def test_blob_ids_are_stored_for_the_indexed_tree(vault, repo):
    from gitlas.git import plumbing

    record = vault.add_repo(repo.root)
    blobs = plumbing.ls_tree_blobs(repo.root, repo.head)
    vault.record_blobs(record.repo_id, blobs, repo.head)

    count = vault.conn.execute(
        "SELECT COUNT(*) AS n FROM files WHERE repo_id = ?", (record.repo_id,)
    ).fetchone()["n"]
    assert count == len(blobs) > 0


def test_mark_error_is_visible(vault, repo):
    record = vault.add_repo(repo.root)
    vault.mark_error(record.repo_id, "extraction blew up")
    reloaded = vault.get_repo(record.repo_id)
    assert reloaded.state == "error"
    assert "blew up" in reloaded.last_error
