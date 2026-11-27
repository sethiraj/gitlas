"""Change-set derivation against real git repositories.

The properties under test are the ones that make incrementality correct rather than
merely fast: a rename must not read as delete-plus-add, a deletion must reach
``prune_sources`` so its nodes are dropped, and the two output lists must stay in the
shapes graphify's own entry points expect.
"""

from __future__ import annotations

from pathlib import Path

from gitlas.git import changeset, plumbing


def test_ls_tree_blobs_are_content_hashes(repo):
    """Identical content in two paths yields one blob id -- that is why we can trust it."""
    repo.write("a.txt", "same\n")
    repo.write("b.txt", "same\n")
    repo.write("c.txt", "different\n")
    repo.commit("dupes")

    blobs = plumbing.ls_tree_blobs(repo.root)
    assert blobs["a.txt"] == blobs["b.txt"]
    assert blobs["c.txt"] != blobs["a.txt"]
    assert "src/auth/session.py" in blobs


def test_single_edit_yields_single_rebuild_path(repo):
    base = repo.head
    repo.write("src/auth/session.py", "def validate_token(token):\n    return len(token) > 3\n")
    head = repo.commit("tighten validation")

    changes = changeset.between(repo.root, base, head)
    cs = changeset.ChangeSet(head=head, kind="fastforward", base=base, changes=changes)

    assert [c.status for c in changes] == ["M"]
    paths = cs.rebuild_paths(repo.root)
    assert len(paths) == 1, "editing one file must not schedule the whole tree"
    assert paths[0] == Path(repo.root) / "src/auth/session.py"
    assert cs.prune_sources() == []


def test_rename_is_a_rename_not_delete_plus_add(repo):
    """The property node identity depends on."""
    base = repo.head
    repo.git("mv", "src/auth/session.py", "src/auth/tokens.py")
    head = repo.commit("move session -> tokens")

    changes = changeset.between(repo.root, base, head)
    renames = [c for c in changes if c.is_rename]

    assert len(renames) == 1, f"expected one rename, got {[(c.status, c.path) for c in changes]}"
    r = renames[0]
    assert r.old_path == "src/auth/session.py"
    assert r.path == "src/auth/tokens.py"
    assert r.score is not None and r.score >= 90

    cs = changeset.ChangeSet(head=head, kind="fastforward", base=base, changes=changes)
    # New path gets re-extracted; old path's nodes get pruned. Both are required.
    assert Path(repo.root) / "src/auth/tokens.py" in cs.rebuild_paths(repo.root)
    assert "src/auth/session.py" in cs.prune_sources()
    assert cs.renames() == [("src/auth/session.py", "src/auth/tokens.py")]


def test_delete_reaches_prune_sources(repo):
    base = repo.head
    (repo.root / "src/billing/charge.py").unlink()
    head = repo.commit("drop billing")

    cs = changeset.ChangeSet(
        head=head,
        kind="fastforward",
        base=base,
        changes=changeset.between(repo.root, base, head),
    )
    assert "src/billing/charge.py" in cs.prune_sources()
    assert cs.rebuild_paths(repo.root) == []


def test_mixed_change_set_partitions_correctly(repo):
    base = repo.head
    repo.write("src/auth/session.py", "def validate_token(t):\n    return bool(t)\n")
    repo.write("src/new_module.py", "X = 1\n")
    (repo.root / "docs/requirements/REQ-1.md").unlink()
    repo.git("mv", "README.md", "READTHIS.md")
    head = repo.commit("mixed")

    cs = changeset.ChangeSet(
        head=head,
        kind="fastforward",
        base=base,
        changes=changeset.between(repo.root, base, head),
    )
    rebuilt = {p.name for p in cs.rebuild_paths(repo.root)}
    pruned = set(cs.prune_sources())

    assert {"session.py", "new_module.py", "READTHIS.md"} <= rebuilt
    assert "docs/requirements/REQ-1.md" in pruned
    assert "README.md" in pruned  # old side of the rename
    assert "READTHIS.md" not in pruned


def test_parse_name_status_cursor_does_not_desync():
    """A rename mid-stream must not shift the records after it.

    This is the failure mode that would silently corrupt every subsequent path, and it
    stays green under a mock that zips statuses to paths.
    """
    fields = ["M", "a.py", "R100", "old.py", "new.py", "D", "gone.py", "A", "added.py"]
    changes = changeset.parse_name_status(fields)

    assert [(c.status, c.path, c.old_path) for c in changes] == [
        ("M", "a.py", None),
        ("R", "new.py", "old.py"),
        ("D", "gone.py", None),
        ("A", "added.py", None),
    ]


def test_parse_name_status_tolerates_truncated_stream():
    """A rename record missing its second path is dropped, not misread."""
    assert [c.path for c in changeset.parse_name_status(["M", "a.py", "R100", "old.py"])] == [
        "a.py"
    ]


def test_divergent_history_still_diffs(repo):
    """Two-dot diff between unrelated branch tips is the symmetric answer we rely on."""
    base = repo.head
    repo.git("checkout", "-q", "-b", "feature")
    repo.write("src/feature.py", "def f():\n    return 1\n")
    feature = repo.commit("feature work")

    repo.git("checkout", "-q", "main")
    repo.write("src/mainline.py", "def m():\n    return 2\n")
    main = repo.commit("mainline work")

    assert not plumbing.is_ancestor(repo.root, feature, main)
    assert plumbing.merge_base(repo.root, feature, main) == base

    changes = changeset.between(repo.root, feature, main)
    paths = {c.path for c in changes}
    # Moving from the feature tip to main adds mainline.py and removes feature.py.
    assert "src/mainline.py" in paths
    assert "src/feature.py" in paths


def test_worktree_changes_are_visible_before_commit(repo):
    repo.write("src/auth/session.py", "def validate_token(t):\n    return True\n")
    repo.write("untracked.py", "Y = 2\n")

    changes = changeset.worktree(repo.root)
    by_path = {c.path: c.status for c in changes}

    assert by_path.get("src/auth/session.py") == "M"
    assert by_path.get("untracked.py") == "A"


def test_object_exists_and_head(repo):
    head = repo.head
    assert plumbing.is_repo(repo.root)
    assert plumbing.head_sha(repo.root) == head
    assert plumbing.object_exists(repo.root, head)
    assert not plumbing.object_exists(repo.root, "0" * 40)
    assert plumbing.branch(repo.root) == "main"
    assert plumbing.tree_size(repo.root) >= 5


def test_log_range_reports_commits(repo):
    base = repo.head
    repo.write("x.py", "X = 1\n")
    head = repo.commit("add x")

    commits = plumbing.log_range(repo.root, base, head)
    assert len(commits) == 1
    assert commits[0].sha == head
    assert commits[0].subject == "add x"
    assert commits[0].author == "t"
