"""Registering the MCP server without damaging the user's existing configuration."""

from __future__ import annotations

import json
import sys

import pytest

from gitlas.surfaces.install import InstallError, install_claude


def _config(project):
    return json.loads((project / ".mcp.json").read_text(encoding="utf-8"))


def test_creates_the_config_with_an_absolute_interpreter(tmp_path):
    result = install_claude(tmp_path)
    assert result.created and result.updated
    entry = _config(tmp_path)["mcpServers"]["gitlas"]
    assert entry["command"] == sys.executable, "an absolute path makes the client's PATH moot"
    assert entry["args"] == ["-m", "gitlas.surfaces.mcp_server"]
    assert "env" not in entry


def test_other_servers_survive(tmp_path):
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"playwright": {"command": "npx", "args": ["x"]}}, "keep": 1}),
        encoding="utf-8",
    )
    install_claude(tmp_path)
    config = _config(tmp_path)
    assert config["mcpServers"]["playwright"] == {"command": "npx", "args": ["x"]}
    assert config["keep"] == 1
    assert "gitlas" in config["mcpServers"]


def test_install_is_idempotent(tmp_path):
    install_claude(tmp_path)
    before = (tmp_path / ".mcp.json").read_bytes()
    second = install_claude(tmp_path)
    assert not second.created and not second.updated
    assert (tmp_path / ".mcp.json").read_bytes() == before


def test_refuses_to_overwrite_invalid_json(tmp_path):
    """A half-edited file is the user's work in progress."""
    broken = '{"mcpServers": {"half-typed": '
    (tmp_path / ".mcp.json").write_text(broken, encoding="utf-8")
    with pytest.raises(InstallError, match="refusing to overwrite"):
        install_claude(tmp_path)
    assert (tmp_path / ".mcp.json").read_text(encoding="utf-8") == broken


def test_refuses_a_non_object_config(tmp_path):
    (tmp_path / ".mcp.json").write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(InstallError):
        install_claude(tmp_path)


def test_warns_but_does_not_remove_graphify_mcp(tmp_path):
    """Both servers doubles the per-turn tool cost; the choice stays with the user."""
    graphify = {"command": "graphify-mcp", "args": ["graph.json"]}
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"graphify": graphify}}), encoding="utf-8"
    )
    result = install_claude(tmp_path)
    assert any("graphify" in w for w in result.warnings)
    assert _config(tmp_path)["mcpServers"]["graphify"] == graphify


def test_home_is_pinned_when_given(tmp_path):
    install_claude(tmp_path, home=str(tmp_path / "vault"))
    entry = _config(tmp_path)["mcpServers"]["gitlas"]
    assert entry["env"]["GITLAS_HOME"].endswith("vault")


def test_rejects_a_missing_project_dir(tmp_path):
    with pytest.raises(InstallError):
        install_claude(tmp_path / "nope")


# ------------------------------------------------------------- a Gitlas server (G3)


def test_server_entry_uses_https_and_never_writes_the_token(tmp_path, monkeypatch):
    monkeypatch.setenv("GITLAS_TOKEN", "gls_secret_value")
    install_claude(tmp_path, server_url="https://gitlas.example.com/")
    entry = _config(tmp_path)["mcpServers"]["gitlas"]
    assert entry == {
        "type": "http",
        "url": "https://gitlas.example.com/mcp",
        "headers": {"Authorization": "Bearer ${GITLAS_TOKEN}"},
    }
    assert "gls_secret_value" not in (tmp_path / ".mcp.json").read_text(encoding="utf-8")


def test_server_entry_switches_from_local_and_names_its_variable(tmp_path):
    install_claude(tmp_path)
    result = install_claude(tmp_path, server_url="https://g.example/mcp", token_env="ACME_TOKEN")
    entry = _config(tmp_path)["mcpServers"]["gitlas"]
    assert result.updated and entry["url"] == "https://g.example/mcp"
    assert entry["headers"]["Authorization"] == "Bearer ${ACME_TOKEN}"
    again = install_claude(tmp_path, server_url="https://g.example", token_env="ACME_TOKEN")
    assert again.updated is False


@pytest.mark.parametrize(
    "url",
    ["http://gitlas.example.com", "https://user:pw@g.example", "https://g.example?x=1", "ftp://g"],
)
def test_server_url_must_be_https(tmp_path, url):
    with pytest.raises(InstallError):
        install_claude(tmp_path, server_url=url)
    assert not (tmp_path / ".mcp.json").exists()


def test_plain_http_is_allowed_for_localhost_only(tmp_path):
    install_claude(tmp_path, server_url="http://localhost:8000")
    assert _config(tmp_path)["mcpServers"]["gitlas"]["url"] == "http://localhost:8000/mcp"


def test_server_and_home_are_exclusive_and_variable_names_checked(tmp_path):
    with pytest.raises(InstallError):
        install_claude(tmp_path, server_url="https://g.example", home="~/v")
    with pytest.raises(InstallError):
        install_claude(tmp_path, server_url="https://g.example", token_env="X}; rm -rf")
