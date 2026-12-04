"""``gitlas-server``: run and administer a Gitlas server.

Administrative writes go through this CLI (inside the worker container:
``docker compose exec worker gitlas-server ...``). Over HTTP, a signed-in user can manage
only their own tokens; nothing administrative is reachable there.
"""

from __future__ import annotations

import getpass
import json
import logging
import secrets as _stdlib_secrets
import sys

import typer
from sqlalchemy import select

from gitlas_server import audit, jobs
from gitlas_server.config import ServerConfig
from gitlas_server.controlplane.models import ManagedRepo, Setting, now
from gitlas_server.runtime import CORE_SETTINGS_KEY, Runtime
from gitlas_server.secrets import generate_root_key

app = typer.Typer(help="Gitlas server: API, worker and administration.", no_args_is_help=True)
repo_app = typer.Typer(help="Managed repositories.", no_args_is_help=True)
secret_app = typer.Typer(help="Encrypted secrets (values are write-only).", no_args_is_help=True)
settings_app = typer.Typer(help="Core settings.", no_args_is_help=True)
app.add_typer(repo_app, name="repo")
app.add_typer(secret_app, name="secret")
app.add_typer(settings_app, name="settings")
user_app = typer.Typer(help="Users.", no_args_is_help=True)
space_app = typer.Typer(help="Spaces: who may see which repositories.", no_args_is_help=True)
token_app = typer.Typer(help="Tokens bound to one user and one Space.", no_args_is_help=True)
app.add_typer(user_app, name="user")
app.add_typer(space_app, name="space")
app.add_typer(token_app, name="token")
scm_app = typer.Typer(
    help="Sign-in through GitHub, GitLab, Bitbucket or Azure DevOps; read checks; webhooks.",
    no_args_is_help=True,
)
app.add_typer(scm_app, name="scm")

ACTOR = "cli-admin"


def _runtime() -> Runtime:
    runtime = Runtime(ServerConfig.from_env())
    runtime.migrate()
    return runtime


def _logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")


# ------------------------------------------------------------------------ bootstrap


@app.command()
def keygen() -> None:
    """Print a new root key for GITLAS_SECRET_KEY. Store it like a password."""
    typer.echo(generate_root_key())


@app.command("bootstrap-token")
def bootstrap_token() -> None:
    """Print a new random GITLAS_BOOTSTRAP_TOKEN."""
    typer.echo(_stdlib_secrets.token_urlsafe(36))


@app.command()
def migrate() -> None:
    """Create or upgrade the control-plane schema."""
    _runtime()
    typer.echo("control plane is at the latest schema")


# -------------------------------------------------------------------------- processes


@app.command()
def api(
    host: str = typer.Option("127.0.0.1", help="Bind address (0.0.0.0 inside a container)."),
    port: int = typer.Option(8000),
) -> None:
    """Serve the HTTP API. Put it behind TLS (Caddy, in deploy/)."""
    import uvicorn

    from gitlas_server.api import create_app

    _logging()
    uvicorn.run(
        create_app(),
        host=host,
        port=port,
        proxy_headers=True,
        forwarded_allow_ips="*" if host == "0.0.0.0" else "127.0.0.1",
        server_header=False,
    )


@app.command()
def worker(
    once: bool = typer.Option(False, help="Run queued jobs until none is left, then exit."),
) -> None:
    """Run the worker: the only process that writes the vault."""
    from gitlas_server.locks import writer_lock
    from gitlas_server.worker import Worker

    _logging()
    runtime = _runtime()
    w = Worker(runtime)
    if once:
        with writer_lock(runtime.config.vault_home):
            ran = 0
            while (job := w.run_once()) is not None:
                ran += 1
                typer.echo(f"job {job.id} {job.kind}: {job.status} {job.error or ''}".rstrip())
        typer.echo(f"{ran} job(s) run")
        return
    w.run_forever()


# ------------------------------------------------------------------------------ repos


@repo_app.command("add")
def repo_add(
    url: str = typer.Argument(..., help="https/ssh URL, user@host:path, or absolute path."),
    branch: str = typer.Option("main", "--branch", "-b"),
) -> None:
    """Register a repository; the worker clones and indexes it."""
    from gitlas_server.mirrors import MirrorError
    from gitlas_server.worker import register_managed_repo

    try:
        row, job = register_managed_repo(_runtime(), url, branch, actor=ACTOR)
    except MirrorError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from exc
    typer.echo(f"registered {row.repo_id} [{branch}]; sync queued as job {job.id}")


@repo_app.command("remove")
def repo_remove(repo_id: str) -> None:
    """Forget a repository: the worker deletes its graph, edges, clone and registration."""
    with _runtime().session() as session:
        if session.get(ManagedRepo, repo_id) is None:
            typer.secho(f"no managed repository {repo_id!r}", fg=typer.colors.RED, err=True)
            raise typer.Exit(2)
        audit.record(session, actor=ACTOR, action="repo.remove", target=repo_id)
        job = jobs.enqueue(
            session, "remove", {"repo_id": repo_id}, dedupe_key=f"remove:{repo_id}",
            requested_by=ACTOR,
        )
    typer.echo(f"removal queued as job {job.id}")


@repo_app.command("list")
def repo_list() -> None:
    with _runtime().session() as session:
        rows = list(session.scalars(select(ManagedRepo).order_by(ManagedRepo.repo_id)))
        for r in rows:
            state = f"error: {r.last_error[:120]}" if r.last_error else "ok"
            typer.echo(f"{r.repo_id}  [{r.branch}]  {r.url}  {state}")
        if not rows:
            typer.echo("no managed repositories")


@app.command()
def sync(repo_id: str) -> None:
    """Queue a sync of one managed repository."""
    with _runtime().session() as session:
        job = jobs.enqueue(
            session, "sync", {"repo_id": repo_id}, dedupe_key=f"sync:{repo_id}", requested_by=ACTOR
        )
        typer.echo(f"job {job.id} queued")


# ---------------------------------------------------------------------------- secrets


@secret_app.command("set")
def secret_set(
    name: str,
    kind: str = typer.Option("generic", help="e.g. scm-token, llm-key."),
) -> None:
    """Store a secret. The value is read from stdin (or a hidden prompt), never argv,
    so it does not end up in shell history or the process list."""
    value = getpass.getpass("value: ") if sys.stdin.isatty() else sys.stdin.read()
    value = value.rstrip("\r\n")
    runtime = _runtime()
    with runtime.session() as session:
        info = runtime.secrets.put(session, name, value, actor=ACTOR, kind=kind)
    typer.echo(f"stored {info.name} (key {info.key_id})")


@secret_app.command("list")
def secret_list() -> None:
    runtime = _runtime()
    with runtime.session() as session:
        for info in runtime.secrets.list(session):
            used = info.last_used_at.isoformat() if info.last_used_at else "never"
            typer.echo(f"{info.name}  {info.kind}  key={info.key_id}  last used: {used}")


@secret_app.command("delete")
def secret_delete(name: str) -> None:
    runtime = _runtime()
    with runtime.session() as session:
        removed = runtime.secrets.delete(session, name, actor=ACTOR)
    typer.echo("deleted" if removed else "no such secret")


@secret_app.command("rotate")
def secret_rotate() -> None:
    """Rewrap all data keys under GITLAS_SECRET_KEY (old key in GITLAS_SECRET_KEY_PREVIOUS)."""
    runtime = _runtime()
    with runtime.session() as session:
        count = runtime.secrets.rotate(session, actor=ACTOR)
    typer.echo(f"rewrapped {count} secret(s); GITLAS_SECRET_KEY_PREVIOUS can now be removed")


# --------------------------------------------------------------------------- settings


@settings_app.command("show")
def settings_show() -> None:
    typer.echo(json.dumps(_runtime().core_config().to_dict(), indent=2))


@settings_app.command("set")
def settings_set(
    overlay: str = typer.Argument(..., help='JSON, e.g. {"trace":{"prefixes":["REQ","JIRA"]}}'),
) -> None:
    """Merge a JSON overlay into the core settings. Validated before it is saved."""
    from gitlas.settings import ConfigError, GitlasConfig

    runtime = _runtime()
    try:
        patch = json.loads(overlay)
        with runtime.session() as session:
            row = session.get(Setting, CORE_SETTINGS_KEY)
            current = GitlasConfig.from_dict(row.value if row else {})
            merged = GitlasConfig.from_dict(patch, base=current).to_dict()
            merged.pop("server_mode", None)  # forced on by the server, never stored
            if row is None:
                row = Setting(key=CORE_SETTINGS_KEY, updated_by=ACTOR)
                session.add(row)
            row.value, row.updated_at, row.updated_by = merged, now(), ACTOR
            audit.record(session, actor=ACTOR, action="settings.update", target="core", patch=patch)
    except (json.JSONDecodeError, ConfigError) as exc:
        typer.secho(f"refused: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from exc
    typer.echo("saved; the API picks it up within 30 seconds, the worker on its next job")


# ------------------------------------------------------------------------------ users


def _fail(message: str) -> typer.Exit:
    typer.secho(message, fg=typer.colors.RED, err=True)
    return typer.Exit(2)


def _user(session, login: str):
    from gitlas_server.controlplane.models import User

    user = session.scalars(select(User).where(User.login == login)).first()
    if user is None:
        raise _fail(f"no user {login!r}")
    return user


def _space(session, slug: str):
    from gitlas_server.controlplane.models import Space

    space = session.scalars(select(Space).where(Space.slug == slug)).first()
    if space is None:
        raise _fail(f"no Space {slug!r}")
    return space


@user_app.command("add")
def user_add(
    login: str,
    admin: bool = typer.Option(False, "--admin", help="Organisation administrator."),
    name: str = typer.Option(None, "--name"),
) -> None:
    from gitlas_server import policy

    try:
        with _runtime().session() as session:
            policy.create_user(session, login, actor=ACTOR, admin=admin, name=name)
    except policy.PolicyError as exc:
        raise _fail(str(exc)) from exc
    typer.echo(f"user {login} created{' (admin)' if admin else ''}")


@user_app.command("disable")
def user_disable(login: str) -> None:
    """Disable a user. Every token they hold stops working on the next request."""
    with _runtime().session() as session:
        from gitlas_server import signin

        user = _user(session, login)
        user.disabled = True
        ended = signin.end_all_sessions(session, user.id)
        audit.record(session, actor=ACTOR, action="user.disable", target=login, sessions=ended)
    typer.echo(f"{login} disabled")


@user_app.command("enable")
def user_enable(login: str) -> None:
    """Re-enable a user, e.g. one disabled after leaving an allowed organisation."""
    with _runtime().session() as session:
        user = _user(session, login)
        user.disabled = False
        audit.record(session, actor=ACTOR, action="user.enable", target=login)
    typer.echo(f"{login} enabled")


@user_app.command("list")
def user_list() -> None:
    from gitlas_server.controlplane.models import User

    with _runtime().session() as session:
        for u in session.scalars(select(User).order_by(User.login)):
            flags = [f for f, on in (("admin", u.is_admin), ("disabled", u.disabled)) if on]
            typer.echo(f"{u.login}  {' '.join(flags)}".rstrip())


# ----------------------------------------------------------------------------- spaces


@space_app.command("create")
def space_create(slug: str, name: str = typer.Option(None, "--name")) -> None:
    from gitlas_server import policy

    try:
        with _runtime().session() as session:
            policy.create_space(session, slug, name or slug, actor=ACTOR)
    except policy.PolicyError as exc:
        raise _fail(str(exc)) from exc
    typer.echo(f"Space {slug} created")


@space_app.command("add-repo")
def space_add_repo(slug: str, repo_id: str) -> None:
    from gitlas_server import policy

    with _runtime().session() as session:
        policy.add_repo_to_space(session, _space(session, slug), repo_id, actor=ACTOR)
    typer.echo(f"{repo_id} added to {slug}")


@space_app.command("remove-repo")
def space_remove_repo(slug: str, repo_id: str) -> None:
    from gitlas_server import policy

    with _runtime().session() as session:
        space = _space(session, slug)
        removed = policy.remove_repo_from_space(session, space, repo_id, actor=ACTOR)
    typer.echo("removed" if removed else "not in that Space")


@space_app.command("grant")
def space_grant(
    slug: str,
    login: str,
    role: str = typer.Option(..., "--role", help="developer | viewer"),
    allow_source: bool = typer.Option(False, "--allow-source", help="Widen a Viewer."),
    reason: str = typer.Option(None, "--reason"),
) -> None:
    """Give a user a role in a Space. Source never exceeds what the SCM lets them read."""
    from gitlas_server import policy

    try:
        with _runtime().session() as session:
            result = policy.grant(
                session, _space(session, slug), _user(session, login), policy.Role(role),
                actor=ACTOR, allow_source=allow_source, reason=reason,
            )
    except (policy.PolicyError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    typer.echo(f"{login} is {role} in {slug}")
    if result.source_withheld:
        typer.secho(
            "source withheld until the SCM confirms read access: "
            + ", ".join(sorted(result.source_withheld)),
            fg=typer.colors.YELLOW,
        )


@space_app.command("revoke")
def space_revoke(slug: str, login: str) -> None:
    from gitlas_server import policy

    with _runtime().session() as session:
        space, user = _space(session, slug), _user(session, login)
        removed = policy.revoke(session, space, user, actor=ACTOR)
    typer.echo("revoked; their tokens for this Space stop working now" if removed else "no grant")


@space_app.command("show")
def space_show(slug: str) -> None:
    from gitlas_server import policy
    from gitlas_server.controlplane.models import Membership, User

    with _runtime().session() as session:
        space = _space(session, slug)
        typer.echo(f"{space.slug}: {space.name}")
        repos = sorted(policy.space_repos(session, space.id))
        typer.echo("repos:   " + (", ".join(repos) or "-"))
        rows = session.execute(
            select(User.login, Membership.role, Membership.allow_source)
            .join(Membership, Membership.user_id == User.id)
            .where(Membership.space_id == space.id)
            .order_by(User.login)
        ).all()
        for login, role, src in rows:
            typer.echo(f"  {login}  {role}{' +source' if src else ''}")


# ----------------------------------------------------------------------------- tokens


@token_app.command("create")
def token_create(
    login: str,
    slug: str,
    name: str = typer.Option("cli", "--name"),
    days: int = typer.Option(90, "--days"),
    max_role: str = typer.Option(None, "--max-role", help="Narrow the token: viewer|developer"),
) -> None:
    """Mint a token. It is printed once and cannot be shown again."""
    from gitlas_server import policy

    try:
        with _runtime().session() as session:
            row, plaintext = policy.create_token(
                session, user=_user(session, login), space=_space(session, slug), name=name,
                days=days, max_role=policy.Role(max_role) if max_role else None, actor=ACTOR,
            )
    except (policy.PolicyError, ValueError) as exc:
        raise _fail(str(exc)) from exc
    typer.echo(plaintext)
    typer.secho(f"token {row.id} expires {row.expires_at:%Y-%m-%d}; store it now", err=True)


@token_app.command("revoke")
def token_revoke(token_id: str) -> None:
    from gitlas_server import policy

    with _runtime().session() as session:
        revoked = policy.revoke_token(session, token_id, actor=ACTOR)
    typer.echo("revoked" if revoked else "no active token with that id")


# -------------------------------------------------------------------------------- scm

_ALLOWED_ORG = typer.Option(
    None, "--allowed-org",
    help="GitHub org / GitLab group / Bitbucket workspace / Azure DevOps org. Only members "
    "may sign in; members are provisioned. Repeatable.",
)
_SCOPE = typer.Option(None, "--scope", help="Override the requested scopes. Repeatable.")


def _provider_module(name: str):
    from gitlas_server import scm

    try:
        return scm.spec(name)
    except KeyError as exc:
        raise _fail(str(exc)) from exc


@scm_app.command("configure")
def scm_configure(
    provider: str = typer.Argument(..., help="github | gitlab | bitbucket | azure"),
    client_id: str = typer.Option(..., "--client-id", help="The OAuth app's client ID."),
    public_url: str = typer.Option(
        None, "--public-url", help="How browsers reach this server, e.g. https://gitlas.example.com"
    ),
    web_url: str = typer.Option(
        None, "--web-url", help="Self-hosted GitHub Enterprise or GitLab: its https origin."
    ),
    api_url: str = typer.Option(None, "--api-url", help="Default: derived from --web-url."),
    tenant: str = typer.Option(None, "--tenant", help="Azure DevOps: the Entra tenant."),
    allowed_org: list[str] = _ALLOWED_ORG,
    scope: list[str] = _SCOPE,
) -> None:
    """Configure sign-in through one SCM host. Secrets are set with `secret set`."""
    from gitlas_server import scm

    module = _provider_module(provider)
    values = {"client_id": client_id, "web_url": web_url, "api_url": api_url,
              "tenant": tenant, "allowed_orgs": allowed_org or [], "scopes": scope or []}
    if not module.Settings.USES_TENANT:
        if tenant:
            raise _fail(f"--tenant applies to Azure DevOps only, not {provider}")
        values.pop("tenant")
    try:
        settings = module.Settings.from_dict({k: v for k, v in values.items() if v is not None})
        base = scm.validate_public_url(public_url) if public_url else None
    except ValueError as exc:
        raise _fail(f"refused: {exc}") from exc
    runtime = _runtime()
    with runtime.session() as session:
        _put_setting(session, module.SETTINGS_KEY, settings.to_dict())
        if base:
            _put_setting(session, scm.PUBLIC_URL_KEY, {"public_url": base})
        base = base or scm.public_url(session)
    where = base or "<public URL>"
    typer.echo(f"saved {module.LABEL}. Now:")
    typer.echo(f"  callback URL:  {where}/auth/{provider}/callback")
    typer.echo(f"  webhook URL:   {where}/hooks/{provider}   (content type: application/json)")
    typer.echo(f"  gitlas-server secret set {module.CLIENT_SECRET} --kind oauth-client")
    typer.echo(f"  gitlas-server secret set {module.WEBHOOK_SECRET} --kind webhook")
    if not base:
        typer.secho("  the public URL is not set yet: pass --public-url", fg=typer.colors.YELLOW)


def _put_setting(session, key: str, value: dict) -> None:
    row = session.get(Setting, key)
    if row is None:
        row = Setting(key=key, updated_by=ACTOR)
        session.add(row)
    row.value, row.updated_at, row.updated_by = value, now(), ACTOR
    audit.record(session, actor=ACTOR, action="settings.update", target=key, patch=value)


@scm_app.command("status")
def scm_status() -> None:
    """Every provider: what is configured and what is missing. Never prints a secret."""
    from gitlas_server import scm
    from gitlas_server.controlplane.models import ScmIdentity

    runtime = _runtime()
    report: dict[str, object] = {}
    with runtime.session() as session:
        report["public_url"] = scm.public_url(session)
        for name, module in scm.PROVIDERS.items():
            settings = scm.provider_settings(session, name)
            accounts: dict[str, int] = {}
            for identity in session.scalars(
                select(ScmIdentity).where(ScmIdentity.provider == name)
            ):
                accounts[identity.status] = accounts.get(identity.status, 0) + 1
            report[name] = {
                "configured": settings is not None,
                "settings": settings.to_dict() if settings else None,
                **{
                    label: "set" if runtime.secrets.available
                    and runtime.secrets.describe(session, secret) is not None else "missing"
                    for label, secret in (("client_secret", module.CLIENT_SECRET),
                                          ("webhook_secret", module.WEBHOOK_SECRET))
                },
                "linked_accounts": accounts,
            }
    typer.echo(json.dumps(report, indent=2))


@scm_app.command("check")
def scm_check(login: str) -> None:
    """Queue an immediate read check for one user, on every host they are linked to."""
    with _runtime().session() as session:
        user = _user(session, login)
        job = jobs.enqueue(session, "scm_check", {"user_id": user.id},
                           dedupe_key=f"scm_check:{user.id}", requested_by=ACTOR)
        job_id = job.id
    typer.echo(f"queued job {job_id}")


def main() -> None:  # pragma: no cover
    app()
