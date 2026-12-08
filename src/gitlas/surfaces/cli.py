"""The gitlas command line."""

from __future__ import annotations

import re
import time
from pathlib import Path

import typer

from gitlas import hooks as _hooks
from gitlas import sync as _sync
from gitlas.compat import adapter
from gitlas.config import Settings
from gitlas.retrieve import pack as _pack
from gitlas.vault import Vault, VaultError

app = typer.Typer(
    add_completion=False,
    help="A git-native SDLC knowledge graph for agents.",
    no_args_is_help=True,
)


def _vault(home: str | None) -> Vault:
    return Vault.open(home)


@app.command()
def doctor(home: str = typer.Option(None, "--home", help="Vault directory.")) -> None:
    """Report the resolved graphify capability table.

    Run this first when anything upstream-related misbehaves: graphify releases every
    one to two days, and this says exactly what resolved against the installed version.
    """
    typer.echo(f"graphify   {adapter.graphify_version()}")
    caps = adapter.capabilities()
    missing_required = [n for n, c in caps.items() if c.required and not c.ok]

    typer.echo("")
    for name, cap in caps.items():
        mark = "ok  " if cap.ok else "MISS"
        scope = "required" if cap.required else "optional"
        typer.echo(f"  {mark} {name:<20} {cap.kind:<11} {scope:<9} {cap.detail}")

    typer.echo("")
    if missing_required:
        typer.secho(
            f"{len(missing_required)} required capability(ies) unresolved: "
            f"{', '.join(missing_required)}",
            fg=typer.colors.RED,
        )
        raise typer.Exit(1)

    degraded = [n for n, c in caps.items() if not c.required and not c.ok]
    if degraded:
        typer.secho(
            f"degraded (feature disabled, still serving): {', '.join(degraded)}",
            fg=typer.colors.YELLOW,
        )
    else:
        typer.secho("all capabilities resolved", fg=typer.colors.GREEN)

    vault = _vault(home)
    typer.echo(f"\nvault      {vault.settings.home}")
    typer.echo(f"repos      {len(vault.list_repos())}")


@app.command()
def add(
    path: str = typer.Argument(..., help="Path to an existing git clone."),
    name: str = typer.Option(None, "--name", help="Display name (defaults to directory)."),
    home: str = typer.Option(None, "--home"),
) -> None:
    """Register a repository. Gitlas indexes it in place and does not modify it."""
    try:
        record = _vault(home).add_repo(path, name=name)
    except VaultError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(1) from exc
    typer.secho(f"registered {record.repo_id}", fg=typer.colors.GREEN)
    typer.echo(f"  root   {record.root}")
    typer.echo(f"  branch {record.tracked_branch or '(detached)'}")
    typer.echo(f"  head   {(record.head_sha or '')[:8]}")
    typer.echo("\nRun `gitlas sync` to build the graph.")


@app.command()
def status(home: str = typer.Option(None, "--home")) -> None:
    """Show every repo and how far its graph is behind HEAD."""
    vault = _vault(home)
    repos = vault.list_repos()
    if not repos:
        typer.echo("no repositories registered - try `gitlas add <path>`")
        return

    typer.echo(f"{'REPO':<28} {'BRANCH':<16} {'NODES':>7}  FRESHNESS")
    for repo in repos:
        current = vault.refresh_head(repo.repo_id)
        fresh = vault.freshness(current.repo_id)
        state = "error" if current.state == "error" else ("stale" if fresh.stale else "fresh")
        colour = {
            "error": typer.colors.RED,
            "stale": typer.colors.YELLOW,
            "fresh": typer.colors.GREEN,
        }[state]
        typer.secho(
            f"{current.repo_id[:27]:<28} {(current.tracked_branch or '-')[:15]:<16} "
            f"{current.node_count:>7}  {fresh.summary()}",
            fg=colour,
        )
        if current.last_error:
            typer.secho(f"    {current.last_error[:120]}", fg=typer.colors.RED)


@app.command()
def sync(
    repo: str = typer.Argument(None, help="Repo id. Omit to sync every repo."),
    home: str = typer.Option(None, "--home"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Plan only; extract nothing."),
) -> None:
    """Bring graphs up to date with HEAD, re-extracting only what git says changed."""
    vault = _vault(home)
    targets = [vault.get_repo(repo)] if repo else vault.list_repos()
    if not targets:
        typer.echo("no repositories registered")
        return

    synced_any = False
    for record in targets:
        current = vault.refresh_head(record.repo_id)
        plan = _sync.plan_sync(current, vault.config.sync)
        typer.echo(f"{current.repo_id}: {plan.kind} - {plan.reason}")
        if dry_run or plan.is_noop:
            continue
        try:
            result = _sync.apply_sync(vault, current, plan)
            synced_any = synced_any or result.kind != "noop"
        except Exception as exc:
            typer.secho(f"  failed: {exc}", fg=typer.colors.RED)
            continue
        rebuilt = "all" if result.files_rebuilt < 0 else str(result.files_rebuilt)
        detail = (
            f"  rebuilt {rebuilt} file(s), pruned {result.files_pruned}, "
            f"+{result.commits_recorded} commit(s)"
        )
        if result.seeded_from:
            detail += f", seeded from '{result.seeded_from}'"
        if result.renames_carried:
            detail += f", {result.renames_carried} identity row(s) followed a rename"
        typer.secho(detail, fg=typer.colors.GREEN)
        if result.identity:
            typer.echo(f"  identity: {result.identity}")
        if result.trace:
            typer.echo(f"  trace:    {result.trace.summary()}")

    # Links between repos depend on all of them, so they are recomputed once, after
    # every repo in this run has been rebuilt.
    if synced_any and len(vault.list_repos()) > 1 and not dry_run:
        from gitlas.crossrepo.link import link_all

        typer.echo(f"cross-repo: {link_all(vault).summary()}")


@app.command()
def pack(
    question: str = typer.Argument(..., help="What you want context about."),
    repo: str = typer.Option(None, "--repo", help="Repo id (defaults to the only one)."),
    budget: int = typer.Option(2000, "--budget", help="Token budget for the pack."),
    depth: int = typer.Option(2, "--depth", help="Traversal depth from the seed nodes."),
    home: str = typer.Option(None, "--home"),
) -> None:
    """Print a bounded context pack for a question."""
    vault = _vault(home)
    repos = vault.list_repos()
    if not repos:
        typer.secho("no repositories registered", fg=typer.colors.RED)
        raise typer.Exit(1)

    record = vault.get_repo(repo) if repo else repos[0]
    graph_path = Path(vault.graph_dir(record, record.indexed_branch)) / "graph.json"
    if not graph_path.exists():
        typer.secho(f"no graph for {record.repo_id} - run `gitlas sync` first", fg=typer.colors.RED)
        raise typer.Exit(1)

    vault.refresh_head(record.repo_id)
    freshness = vault.freshness(record.repo_id).as_dict()

    graph = _pack.load_graph(graph_path)
    result = _pack.build_pack(
        graph,
        question,
        budget_tokens=budget,
        depth=depth,
        freshness=freshness,
        docs=vault.node_docs(record.repo_id),
    )
    typer.echo(result.render())


@app.command()
def trace(
    target: str = typer.Argument(None, help="An artifact id (REQ-142) or a symbol name."),
    direction: str = typer.Option(
        "auto", "--direction", help="auto | forward | backward."
    ),
    coverage: bool = typer.Option(
        False, "--coverage", help="List artifacts with no implementation or no test."
    ),
    kind: str = typer.Option(None, "--kind", help="Filter coverage by artifact kind."),
    evidence: bool = typer.Option(True, "--evidence/--no-evidence"),
    repo: str = typer.Option(None, "--repo"),
    home: str = typer.Option(None, "--home"),
) -> None:
    """Follow the thread between requirements, code and tests.

    Forward: a requirement to what implements and covers it.
    Backward: a symbol to the requirement it exists for.
    """
    from gitlas import tracequery

    vault = _vault(home)
    repos = vault.list_repos()
    if not repos:
        typer.secho("no repositories registered", fg=typer.colors.RED)
        raise typer.Exit(1)
    record = vault.get_repo(repo) if repo else repos[0]

    if coverage or target is None:
        report = tracequery.coverage(vault.conn, record.repo_id, kind)
        typer.echo(report.render())
        return

    # An artifact id and a symbol are told apart by shape, so callers do not have to
    # know which they hold -- an agent asking about "REQ-142" and one asking about
    # "validate_token" both just pass a string.
    looks_like_id = bool(re.match(r"^[A-Za-z]{2,10}[-_ ]?\d{1,6}$", target.strip()))
    order = ["forward", "backward"] if looks_like_id else ["backward", "forward"]
    if direction in ("forward", "backward"):
        order = [direction]

    for attempt in order:
        view = (
            tracequery.forward(vault.conn, record.repo_id, target)
            if attempt == "forward"
            else tracequery.backward(vault.conn, record.repo_id, target)
        )
        if view.resolved is not None:
            typer.echo(view.render(show_evidence=evidence))
            return

    typer.secho(f"nothing matched '{target}'", fg=typer.colors.YELLOW)
    typer.echo("Try `gitlas trace --coverage` to see which artifacts are known.")


@app.command()
def hook(
    action: str = typer.Argument("install", help="install | uninstall | status"),
    repo: str = typer.Option(None, "--repo", help="Repo id. Omit for all."),
    home: str = typer.Option(None, "--home"),
) -> None:
    """Manage the git hooks that tell Gitlas a repo moved.

    The hook only appends a line to the vault queue -- indexing happens in the refresher,
    so committing is never slowed down. An existing hook (graphify's, for instance) is
    chained, never overwritten.
    """
    vault = _vault(home)
    targets = [vault.get_repo(repo)] if repo else vault.list_repos()
    if not targets:
        typer.echo("no repositories registered")
        return

    for record in targets:
        if action == "install":
            names = _hooks.install(vault.settings, record.repo_id, record.root)
            typer.secho(f"{record.repo_id}: installed {', '.join(names)}", fg=typer.colors.GREEN)
        elif action == "uninstall":
            names = _hooks.uninstall(record.root)
            typer.echo(f"{record.repo_id}: removed {', '.join(names) if names else 'nothing'}")
        elif action == "status":
            for st in _hooks.status(record.root):
                mark = "installed" if st.installed else ("other" if st.exists else "-")
                shared = " (shares file with another tool)" if st.has_other_content else ""
                typer.echo(f"{record.repo_id}: {st.name:<15} {mark}{shared}")
        else:
            typer.secho(f"unknown action: {action}", fg=typer.colors.RED)
            raise typer.Exit(1)


@app.command()
def watch(
    home: str = typer.Option(None, "--home"),
    interval: float = typer.Option(5.0, "--interval", help="Seconds between ticks."),
    once: bool = typer.Option(False, "--once", help="Run a single tick and exit."),
) -> None:
    """Keep every graph current in the background.

    Queries never wait on this: they read whatever is currently indexed and report how
    stale it is. This just narrows that window.
    """
    from gitlas.refresher import Refresher

    settings = Settings.resolve(home)
    refresher = Refresher(settings, interval=interval)

    if once:
        with Vault(settings) as vault:
            results = refresher.run_once(vault)
        for result in results:
            rebuilt = "all" if result.files_rebuilt < 0 else str(result.files_rebuilt)
            typer.echo(f"{result.repo_id}: {result.kind}, rebuilt {rebuilt} file(s)")
        if not results:
            typer.echo("nothing to do")
        return

    typer.echo(f"watching {settings.home} every {interval}s - Ctrl-C to stop")
    refresher.start()
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        typer.echo("\nstopping")
    finally:
        refresher.stop()
        typer.echo(
            f"{refresher.stats.ticks} tick(s), {refresher.stats.synced} sync(s), "
            f"{refresher.stats.failed} failure(s)"
        )


@app.command()
def bench(
    tasks: str = typer.Argument(..., help="Path to a task JSON file."),
    repo: str = typer.Option(None, "--repo", help="Repo id (defaults to the only one)."),
    home: str = typer.Option(None, "--home"),
    save: bool = typer.Option(True, "--save/--no-save", help="Write a JSONL run record."),
) -> None:
    """Measure retrieval quality and token cost against a rubric.

    Prints recall alongside every token number, never one without the other.
    """
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "bench"))
    import harness  # type: ignore[import-not-found]

    vault = _vault(home)
    repos = vault.list_repos()
    if not repos:
        typer.secho("no repositories registered", fg=typer.colors.RED)
        raise typer.Exit(1)
    record = vault.get_repo(repo) if repo else repos[0]

    suite = harness.load_tasks(Path(tasks))
    out_dir = vault.settings.home / "bench" / "runs" if save else None
    results = harness.run_suite(vault, record.repo_id, suite, out_dir)
    typer.echo(harness.format_report(results))


@app.command()
def serve(
    home: str = typer.Option(None, "--home"),
    watch: bool = typer.Option(True, "--watch/--no-watch", help="Run the background refresher."),
    interval: float = typer.Option(5.0, "--interval", help="Refresher tick, seconds."),
) -> None:
    """Run the MCP server over stdio. This is what an MCP client launches."""
    from gitlas.surfaces import mcp_server

    argv: list[str] = ["--interval", str(interval)]
    if home:
        argv += ["--home", home]
    if not watch:
        argv.append("--no-watch")
    raise typer.Exit(mcp_server.main(argv))


@app.command()
def install(
    client: str = typer.Argument("claude", help="MCP client to configure (currently: claude)."),
    project: str = typer.Option(".", "--project", help="Project whose .mcp.json to update."),
    home: str = typer.Option(None, "--home", help="Pin a vault directory in the config."),
    server: str = typer.Option(
        None, "--server", help="Use a Gitlas server (https://...) instead of a local vault."
    ),
    token_env: str = typer.Option(
        "GITLAS_TOKEN", "--token-env", help="Environment variable holding the server token."
    ),
) -> None:
    """Register the Gitlas MCP server with a client, merging into its existing config."""
    from gitlas.surfaces.install import InstallError, install_claude

    if client != "claude":
        typer.secho(f"unsupported client '{client}' - supported: claude", fg=typer.colors.RED)
        raise typer.Exit(1)
    try:
        result = install_claude(project, home=home, server_url=server, token_env=token_env)
    except InstallError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(1) from exc

    verb = "created" if result.created else ("updated" if result.updated else "already up to date:")
    typer.secho(f"{verb} {result.path}", fg=typer.colors.GREEN)
    for warning in result.warnings:
        typer.secho(f"warning: {warning}", fg=typer.colors.YELLOW)
    if server:
        typer.echo(
            f"The token is read from ${token_env} when Claude Code starts; it is not written "
            "to the file. Mint one with your browser session (POST /api/session/tokens), or "
            "an administrator can run `gitlas-server token create`."
        )
    typer.echo("Restart Claude Code in that project to load the gitlas server.")


@app.command()
def deps(
    relink: bool = typer.Option(False, "--relink", help="Recompute links before listing."),
    home: str = typer.Option(None, "--home"),
) -> None:
    """Show which registered repos depend on which, with the import that proves it."""
    from gitlas.crossrepo.link import dependencies, link_all

    vault = _vault(home)
    if relink:
        typer.echo(f"relinked: {link_all(vault).summary()}")
    rows = dependencies(vault.conn)
    if not rows:
        typer.echo(
            "no cross-repo dependencies found. Links need two or more synced repos, where one "
            "imports a package the other publishes in its manifest."
        )
        return
    for src, dst, evidence in rows:
        typer.secho(f"{src} -> {dst}", fg=typer.colors.GREEN)
        typer.echo(f"    {evidence}")


if __name__ == "__main__":
    app()
