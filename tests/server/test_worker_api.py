"""G1 acceptance: register -> the worker clones and syncs -> the API serves it, read-only.

The source repository is a real git repo cloned over the ``file`` transport, so the
clone, fetch and force-push paths are the ones production runs.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from gitlas_server.api import create_app
from gitlas_server.config import ServerConfig, ServerConfigError
from gitlas_server.controlplane.models import Job, ManagedRepo
from gitlas_server.locks import WriterLockHeld, writer_lock
from gitlas_server.mirrors import MirrorError, validate_source
from gitlas_server.worker import Worker, register_managed_repo
from tests.conftest import Repo
from tests.server.conftest import TOKEN

pytestmark = pytest.mark.contract

AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def upstream(tmp_path) -> Repo:
    root = tmp_path / "upstream" / "payments"
    root.mkdir(parents=True)
    repo = Repo(root)
    repo.git("init", "-q", "-b", "main")
    repo.write(
        "src/payments/charge.py",
        '"""Charging. Implements REQ-7."""\n\n\ndef charge(amount):\n'
        '    """Charge a card. Implements REQ-7."""\n    return amount\n',
    )
    repo.commit("REQ-7: charge")
    return repo


@pytest.fixture
def synced(runtime, upstream):
    row, job = register_managed_repo(runtime, str(upstream.root), "main", actor="admin")
    done = Worker(runtime, worker_id="w-test").run_once()
    assert done is not None and done.id == job.id
    return row, done


def test_worker_clones_and_syncs(runtime, synced):
    row, job = synced
    assert job.status == "done", job.error
    assert job.result["graph_changed"] is True and job.result["repo_id"] == row.repo_id
    with runtime.session() as s:
        managed = s.get(ManagedRepo, row.repo_id)
        assert managed.last_error is None and managed.last_fetch_at is not None


def test_a_new_commit_and_a_force_push_both_reach_the_graph(runtime, upstream, synced):
    upstream.write("src/payments/refund.py", "def refund(amount):\n    return -amount\n")
    upstream.commit("refund")
    register_managed_repo(runtime, str(upstream.root), "main", actor="admin")
    job = Worker(runtime).run_once()
    assert job.status == "done", job.error
    assert job.result["head"] == upstream.head

    upstream.git("reset", "-q", "--hard", "HEAD~1")  # rewrite history upstream
    register_managed_repo(runtime, str(upstream.root), "main", actor="admin")
    job = Worker(runtime).run_once()
    assert job.status == "done", job.error
    assert job.result["head"] == upstream.head


def test_api_serves_the_synced_graph(server_config, runtime, synced):
    row, _ = synced
    with TestClient(create_app(server_config, background=False)) as client:
        health = client.get("/api/health").json()
        assert health["status"] == "ok" and health["worker"] is True

        repos = client.get("/api/repos", headers=AUTH).json()
        assert [r["repo_id"] for r in repos] == [row.repo_id]
        assert repos[0]["freshness"]["stale"] is False

        pack = client.get("/api/pack", params={"q": "how is a card charged"}, headers=AUTH)
        assert pack.status_code == 200 and "charge" in pack.json()["text"]

        trace = client.get("/api/trace", params={"target": "REQ-7"}, headers=AUTH).json()
        assert "charge" in trace["text"]

        jobs = client.get("/api/jobs", headers=AUTH).json()
        assert jobs[0]["status"] == "done"


def test_api_requires_the_token_everywhere_but_health(server_config, runtime):
    with TestClient(create_app(server_config, background=False)) as client:
        assert client.get("/api/health").status_code == 200
        for path in ("/api/repos", "/api/status", "/api/secrets", "/api/jobs", "/api/audit"):
            assert client.get(path).status_code == 401, path
            bad = {"Authorization": "Bearer " + "x" * 40}
            assert client.get(path, headers=bad).status_code == 401, path
            assert client.get(path, headers=AUTH).status_code == 200, path


def test_without_a_bootstrap_token_only_space_tokens_open_the_api(tmp_path, server_config):
    from dataclasses import replace

    closed = replace(server_config, bootstrap_token=None)
    with TestClient(create_app(closed, background=False)) as client:
        assert client.get("/api/repos", headers=AUTH).status_code == 401
        assert client.get("/api/health").json()["bootstrap_token"] is False


def test_api_never_returns_secret_values(server_config, runtime):
    value = "fake-llm-key-for-tests-0123456789"
    with runtime.session() as s:
        runtime.secrets.put(s, "llm/anthropic", value, actor="admin")
    with TestClient(create_app(server_config, background=False)) as client:
        for path in ("/api/secrets", "/api/audit", "/api/settings", "/api/status"):
            body = client.get(path, headers=AUTH).text
            assert value not in body, path
        listed = client.get("/api/secrets", headers=AUTH).json()
        assert listed[0]["name"] == "llm/anthropic" and "value" not in listed[0]


def test_the_only_write_routes_are_self_service_and_webhooks(server_config):
    """No administrative write is reachable over HTTP (CONTEXT.md decisions).

    The allowlist is exact: a new write route fails this test until someone decides, in
    CONTEXT.md, that it belongs over HTTP.
    """
    app = create_app(server_config, background=False)
    methods = {
        (route.path, method)
        for route in app.routes
        for method in getattr(route, "methods", set())
        if method not in {"GET", "HEAD", "OPTIONS"}
    }
    assert methods == {
        ("/auth/logout", "POST"),  # your own session
        ("/api/session/tokens", "POST"),  # mint your own token
        ("/api/session/tokens/{token_id}", "DELETE"),  # revoke your own token
        ("/hooks/{provider}", "POST"),  # authenticated webhook deliveries
        # MCP is JSON-RPC over POST. Its tools read, except gitlas_repos(sync), which
        # queues a worker job for the caller's own Space (REINDEX capability).
        ("/mcp", "POST"),
    }


def test_failed_clone_is_recorded_and_retried(runtime, tmp_path):
    missing = tmp_path / "nowhere"
    missing.mkdir()
    row, _ = register_managed_repo(runtime, str(missing), "main", actor="admin")
    job = Worker(runtime).run_once()
    assert job.status == "queued" and "MirrorError" in job.error
    with runtime.session() as s:
        assert s.get(ManagedRepo, row.repo_id).last_error
        assert s.get(Job, job.id).attempts == 1


@pytest.mark.parametrize(
    "url",
    [
        "ext::sh -c touch% /tmp/pwned",
        "https://user:pass@github.com/acme/api.git",
        "https://token@github.com/acme/api.git",
        "ftp://example.com/repo.git",
        "--upload-pack=evil",
        "relative/path",
    ],
)
def test_dangerous_sources_are_refused(url):
    with pytest.raises(MirrorError):
        validate_source(url, "main")


def test_dangerous_branch_refused():
    with pytest.raises(MirrorError):
        validate_source("https://github.com/acme/api.git", "--upload-pack=x")
    with pytest.raises(MirrorError):
        validate_source("https://github.com/acme/api.git", "bad..branch")


def test_only_one_writer_per_vault(tmp_path):
    with writer_lock(tmp_path), pytest.raises(WriterLockHeld), writer_lock(tmp_path):
        pass
    with writer_lock(tmp_path):  # released on exit
        pass


def test_short_bootstrap_token_refused():
    with pytest.raises(ServerConfigError, match="at least"):
        ServerConfig.from_env({"GITLAS_BOOTSTRAP_TOKEN": "short"})


def test_remove_forgets_the_repository_everywhere(runtime, synced):
    from gitlas_server import jobs as _jobs

    row, _ = synced
    checkout = runtime.config.checkouts_dir / row.repo_id
    assert checkout.exists()
    with runtime.session() as s:
        _jobs.enqueue(s, "remove", {"repo_id": row.repo_id}, dedupe_key=f"remove:{row.repo_id}")
    job = Worker(runtime).run_once()
    assert job.status == "done" and job.result["was_indexed"] is True, job.error
    assert not checkout.exists()
    with runtime.session() as s:
        assert s.get(ManagedRepo, row.repo_id) is None
    from gitlas.config import Settings
    from gitlas.vault import Vault

    with Vault(Settings.resolve(runtime.config.vault_home)) as vault:
        assert vault.list_repos() == []
