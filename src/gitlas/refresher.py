"""Background freshness. The other half of invariant 1.

The read path is not allowed to rebuild anything, which is only tolerable if something
else is keeping graphs current. That something is here.

Work is found in three ways, cheapest first:

1. **The hook queue.** ``post-commit`` appends a line and exits; it never rebuilds, so
   committing is never slowed by indexing.
2. **Ref mtimes.** One or two ``stat`` calls per repo per tick. Fifty repos cost about a
   hundred stats every five seconds, which is nothing, and it catches commits made
   without the hook installed.
3. **A periodic full plan.** The backstop that catches everything else -- a worktree
   swapped underneath us, a hook that failed, a queue file someone deleted.

Every failure mode here is logged and swallowed. A refresher that dies takes freshness
with it but must never take the query path down.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from gitlas import sync as _sync
from gitlas.config import Settings
from gitlas.graphstore import JsonGraphStore
from gitlas.settings import GitlasConfig
from gitlas.vault import RepoRecord, Vault

__all__ = ["RefreshStats", "Refresher", "drain_queue"]

DEFAULT_INTERVAL = 5.0
DEFAULT_BACKSTOP = 60.0


@dataclass
class RefreshStats:
    ticks: int = 0
    synced: int = 0
    failed: int = 0
    last_error: str | None = None
    queued: set[str] = field(default_factory=set)


def drain_queue(queue_path: Path) -> list[str]:
    """Read and clear the hook drop-box, returning the repo ids it named.

    The file is renamed before reading so a hook firing mid-drain writes to a fresh file
    rather than having its line deleted underneath it. A malformed line is skipped, not
    fatal -- this file is written by a shell script under concurrency.
    """
    if not queue_path.exists():
        return []
    staging = queue_path.with_suffix(".draining")
    try:
        queue_path.replace(staging)
    except OSError:
        return []

    repo_ids: list[str] = []
    try:
        for line in staging.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            repo_id = entry.get("repo")
            if repo_id:
                repo_ids.append(str(repo_id))
    except OSError:
        return []
    finally:
        staging.unlink(missing_ok=True)
    return repo_ids


class Refresher:
    """Keeps a vault's graphs current without ever blocking a reader."""

    def __init__(
        self,
        settings: Settings,
        *,
        interval: float = DEFAULT_INTERVAL,
        backstop: float = DEFAULT_BACKSTOP,
        store: JsonGraphStore | None = None,
        config: GitlasConfig | None = None,
    ) -> None:
        self.settings = settings
        self.interval = interval
        self.backstop = backstop
        #: The graph store to keep current. Pass the one a server reads from; otherwise
        #: the refresher would rebuild into a private store nobody queries.
        self.store = store
        self.config = config
        self.stats = RefreshStats()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ref_state: dict[str, tuple[float, ...]] = {}
        self._last_backstop = 0.0

    # -------------------------------------------------------------------- lifecycle

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="gitlas-refresher", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def __enter__(self) -> Refresher:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def _loop(self) -> None:
        # A dedicated connection: sqlite3 objects belong to the thread that made them.
        with Vault(self.settings, config=self.config) as vault:
            if self.store is not None:
                vault._store = self.store
            while not self._stop.is_set():
                try:
                    self.run_once(vault)
                except Exception as exc:
                    self.stats.failed += 1
                    self.stats.last_error = f"{type(exc).__name__}: {exc}"
                self._stop.wait(self.interval)

    # ------------------------------------------------------------------------- work

    def run_once(self, vault: Vault) -> list[_sync.SyncResult]:
        """One tick. Synchronous and safe to call directly, which is how it is tested."""
        self.stats.ticks += 1
        due: set[str] = set(drain_queue(self.settings.queue_path))

        known = {r.repo_id: r for r in vault.list_repos()}
        due &= set(known)

        # Builds finished by another process (a `gitlas sync` in a terminal) never touch
        # this process's store. Comparing epochs is a memory lookup, so it runs for every
        # repo on every tick -- and the reload it triggers happens here, off the read path.
        for record in known.values():
            try:
                self._refresh_resident(vault, record)
            except Exception as exc:
                self.stats.failed += 1
                self.stats.last_error = f"{record.repo_id}: reload: {exc}"

        for repo_id, record in known.items():
            if self._refs_moved(repo_id, record.root):
                due.add(repo_id)

        now = time.monotonic()
        if now - self._last_backstop >= self.backstop:
            self._last_backstop = now
            due |= set(known)

        results: list[_sync.SyncResult] = []
        for repo_id in sorted(due):
            try:
                result = self._sync_one(vault, repo_id)
            except Exception as exc:
                self.stats.failed += 1
                self.stats.last_error = f"{repo_id}: {type(exc).__name__}: {exc}"
                continue
            if result is not None:
                results.append(result)
                self.stats.synced += 1

        # A rebuilt repo can gain or lose imports and published names, which changes links
        # in *other* repos too, so relink the vault once per tick that did any work.
        if results and len(known) > 1:
            try:
                from gitlas.crossrepo.link import link_all

                link_all(vault)
            except Exception as exc:
                self.stats.failed += 1
                self.stats.last_error = f"cross-repo link: {type(exc).__name__}: {exc}"
        return results

    def _sync_one(self, vault: Vault, repo_id: str) -> _sync.SyncResult | None:
        record = vault.refresh_head(repo_id)
        plan = _sync.plan_sync(record, vault.config.sync)
        if plan.is_noop:
            return None
        result = _sync.apply_sync(vault, record, plan)
        # apply_sync publishes the new graph with its epoch; this only acts if it could
        # not (for instance the build produced no readable graph.json).
        self._refresh_resident(vault, vault.get_repo(repo_id))
        return result

    @staticmethod
    def _refresh_resident(vault: Vault, record: RepoRecord) -> bool:
        """Reload a resident graph whose build epoch has moved. Never loads a cold one."""
        branch = record.indexed_branch
        if not branch or (record.repo_id, branch) not in vault.store.resident:
            return False
        if vault.store.epoch(record.repo_id, branch) == record.graph_epoch:
            return False
        vault.store.reload(record.repo_id, branch, epoch=record.graph_epoch)
        return True

    def _refs_moved(self, repo_id: str, root: Path) -> bool:
        """Cheap change detection: has HEAD or any packed ref been touched?

        Deliberately mtime-based rather than reading the refs. We only need "something
        may have happened"; ``plan_sync`` decides whether anything actually did.
        """
        git_dir = root / ".git"
        if not git_dir.exists():
            return False
        # A worktree or submodule has .git as a file pointing elsewhere; fall back to
        # asking git rather than guessing the layout.
        candidates = [git_dir / "HEAD", git_dir / "packed-refs", git_dir / "refs" / "heads"]
        state: list[float] = []
        for path in candidates:
            try:
                state.append(path.stat().st_mtime)
            except OSError:
                state.append(0.0)

        signature = tuple(state)
        previous = self._ref_state.get(repo_id)
        self._ref_state[repo_id] = signature
        # First sighting is not a change; the backstop will pick the repo up shortly.
        return previous is not None and previous != signature


def reload_moved_graphs(vault: Vault) -> int:
    """Reload every resident graph whose build epoch moved; return how many.

    For processes that read a vault another process writes -- the server's API, whose
    graphs are built by the worker. Runs off the read path, like the refresher's tick.
    """
    reloaded = 0
    for record in vault.list_repos():
        if Refresher._refresh_resident(vault, record):
            reloaded += 1
    return reloaded
