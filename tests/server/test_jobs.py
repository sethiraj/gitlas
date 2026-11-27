"""The job queue: dedupe, exclusive claims, retries with backoff, lease recovery."""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest

from gitlas_server import jobs
from gitlas_server.controlplane.models import Job, now


def test_enqueue_dedupes_queued_jobs(runtime):
    with runtime.session() as s:
        a = jobs.enqueue(s, "sync", {"repo_id": "r"}, dedupe_key="sync:r")
        b = jobs.enqueue(s, "sync", {"repo_id": "r"}, dedupe_key="sync:r")
        assert a.id == b.id


def test_a_running_job_does_not_absorb_a_new_push(runtime):
    """A push that lands mid-sync must queue a follow-up, or its commits are missed."""
    with runtime.session() as s:
        first = jobs.enqueue(s, "sync", {"repo_id": "r"}, dedupe_key="sync:r")
    with runtime.session() as s:
        assert jobs.claim(s, "w1").id == first.id
    with runtime.session() as s:
        follow_up = jobs.enqueue(s, "sync", {"repo_id": "r"}, dedupe_key="sync:r")
        assert follow_up.id != first.id


def test_unknown_kind_refused(runtime):
    with runtime.session() as s, pytest.raises(ValueError):
        jobs.enqueue(s, "rm -rf", {})


def test_concurrent_claimers_never_share_a_job(runtime):
    with runtime.session() as s:
        for i in range(20):
            jobs.enqueue(s, "link", {"i": i})
    claimed: list[int] = []
    lock = threading.Lock()

    def drain(worker: str) -> None:
        while True:
            with runtime.session() as s:
                job = jobs.claim(s, worker)
                if job is None:
                    return
                with lock:
                    claimed.append(job.id)

    threads = [threading.Thread(target=drain, args=(f"w{i}",)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(claimed) == sorted(set(claimed)) and len(claimed) == 20


def test_failure_retries_with_backoff_then_gives_up(runtime):
    with runtime.session() as s:
        job_id = jobs.enqueue(s, "link", {}, max_attempts=2).id
    for attempt in (1, 2):
        with runtime.session() as s:
            s.get(Job, job_id).run_after = now() - timedelta(seconds=1)
        with runtime.session() as s:
            job = jobs.claim(s, "w")
            assert job is not None and job.attempts == attempt
            jobs.fail(s, job, "boom")
    with runtime.session() as s:
        job = s.get(Job, job_id)
        assert job.status == "failed" and job.error == "boom"


def test_retry_waits_for_backoff(runtime):
    with runtime.session() as s:
        jobs.enqueue(s, "link", {})
    with runtime.session() as s:
        jobs.fail(s, jobs.claim(s, "w"), "boom")
    with runtime.session() as s:
        assert jobs.claim(s, "w") is None, "backoff not honoured"


def test_expired_lease_is_reclaimed(runtime):
    with runtime.session() as s:
        jobs.enqueue(s, "link", {})
    with runtime.session() as s:
        job = jobs.claim(s, "dead-worker", lease_seconds=60)
        job.lease_until = now() - timedelta(seconds=1)
    with runtime.session() as s:
        assert jobs.reclaim_expired(s) == 1
        assert jobs.counts(s) == {"queued": 1}
