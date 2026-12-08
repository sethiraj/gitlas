"""Registering Gitlas with an MCP client.

Writes the client's config file directly rather than shelling out to a client CLI, which
may not be on PATH (it is not, on the machine this was built on) and differs per client.

Rules, all tested:

* **Merge, never clobber.** Other servers in the file survive untouched.
* **Refuse to rewrite a file we cannot parse.** A half-edited JSON file is the user's
  work in progress; silently replacing it would destroy it.
* **Idempotent.** Installing twice produces the same file as installing once.
* **Never write a token.** A server entry (``--server``) references an environment
  variable (``${GITLAS_TOKEN}``), which Claude Code expands when it starts the server.
  ``.mcp.json`` is meant to be committed; a literal token in it would be published.
* **Warn about graphify-mcp.** Running both servers doubles the per-turn tool-definition
  cost, which defeats the reason Gitlas exists. We warn and leave the choice to the user
  rather than deleting another tool's configuration.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

__all__ = ["InstallError", "InstallResult", "install_claude", "remote_entry", "server_entry"]

SERVER_NAME = "gitlas"
TOKEN_ENV = "GITLAS_TOKEN"
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class InstallError(RuntimeError):
    pass


@dataclass
class InstallResult:
    path: Path
    created: bool
    updated: bool
    warnings: list[str] = field(default_factory=list)


def server_entry(*, home: str | None = None, python: str | None = None) -> dict:
    """The ``mcpServers`` entry. Uses an absolute interpreter so the client's PATH is moot."""
    entry: dict = {
        "command": python or sys.executable,
        "args": ["-m", "gitlas.surfaces.mcp_server"],
    }
    if home:
        entry["env"] = {"GITLAS_HOME": str(Path(home).expanduser())}
    return entry


def remote_entry(server_url: str, *, token_env: str = TOKEN_ENV) -> dict:
    """The entry for a Gitlas server: MCP over HTTPS, the token taken from the environment.

    The URL must be https (http only for localhost): a Space token sent in clear text is
    a Space token given away.
    """
    parts = urlsplit(server_url.strip())
    local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise InstallError("the server URL must be https (http is accepted only for localhost)")
    if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise InstallError("the server URL must be a plain address, e.g. https://gitlas.example.com")
    if not _ENV_NAME.match(token_env):
        raise InstallError(f"not an environment variable name: {token_env!r}")
    base = server_url.strip().rstrip("/")
    url = base if base.endswith("/mcp") else base + "/mcp"
    return {
        "type": "http",
        "url": url,
        "headers": {"Authorization": "Bearer ${" + token_env + "}"},
    }


def _mentions_graphify(entry: object) -> bool:
    text = json.dumps(entry).lower()
    return "graphify-mcp" in text or "graphify.serve" in text


def install_claude(
    project_dir: Path | str,
    *,
    home: str | None = None,
    python: str | None = None,
    server_url: str | None = None,
    token_env: str = TOKEN_ENV,
) -> InstallResult:
    """Add Gitlas to ``<project>/.mcp.json``, the project-scoped Claude Code config.

    With `server_url` the entry points at a Gitlas server instead of a local vault.
    """
    if server_url and home:
        raise InstallError("--home pins a local vault; a --server entry has none")
    wanted = (
        remote_entry(server_url, token_env=token_env)
        if server_url
        else server_entry(home=home, python=python)
    )
    project = Path(project_dir).expanduser().resolve()
    if not project.is_dir():
        raise InstallError(f"not a directory: {project}")
    path = project / ".mcp.json"

    created = not path.exists()
    config: dict = {}
    if not created:
        raw = path.read_text(encoding="utf-8")
        if raw.strip():
            try:
                config = json.loads(raw)
            except ValueError as exc:
                raise InstallError(
                    f"{path} is not valid JSON ({exc}). Fix or move it; refusing to overwrite."
                ) from exc
        if not isinstance(config, dict):
            raise InstallError(f"{path} does not contain a JSON object; refusing to overwrite.")

    servers = config.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise InstallError(f"'mcpServers' in {path} is not an object; refusing to overwrite.")

    warnings = [
        f"'{name}' runs graphify's own MCP server. Running it alongside Gitlas doubles the "
        "tool definitions every turn costs; consider removing it."
        for name, entry in servers.items()
        if name != SERVER_NAME and _mentions_graphify(entry)
    ]

    updated = servers.get(SERVER_NAME) != wanted
    servers[SERVER_NAME] = wanted

    if updated or created:
        path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8", newline="\n")
    return InstallResult(path=path, created=created, updated=updated, warnings=warnings)
