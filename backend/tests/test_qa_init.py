"""`qa init`: registering `qa mcp` in .mcp.json, .cursor/mcp.json and .codex/config.toml."""
from __future__ import annotations

import json
import tomllib

import pytest
from backend.src import cli
from backend.src.dev_mcp import register


def run(tmp_path, *extra, tenant="t1"):
    return cli.main(["init", "--tenant-id", tenant, "--dir", str(tmp_path), *extra])


def read_json(p):
    return json.loads(p.read_text(encoding="utf-8"))


def test_creates_all_three_files(tmp_path, capsys):
    assert run(tmp_path, "--yes") == 0
    claude = read_json(tmp_path / ".mcp.json")["mcpServers"]["tracewright"]
    cursor = read_json(tmp_path / ".cursor" / "mcp.json")["mcpServers"]["tracewright"]
    codex = tomllib.loads((tmp_path / ".codex" / "config.toml").read_text(encoding="utf-8"))["mcp_servers"]["tracewright"]
    assert claude["type"] == "stdio" and "type" not in cursor
    for e in (claude, cursor, codex):
        assert e["command"] and e["env"] == {"QA_MCP_TENANT_ID": "t1"} and e["args"][0] == "-c"
    out = capsys.readouterr().out
    assert "absolute Python path" in out


def test_idempotent(tmp_path, capsys):
    run(tmp_path, "--yes")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    capsys.readouterr()
    assert run(tmp_path, "--yes") == 0
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    assert capsys.readouterr().out.count("already registered") == 3


def test_json_merge_keeps_other_servers_and_keys(tmp_path):
    (tmp_path / ".mcp.json").write_text(json.dumps(
        {"other": 1, "mcpServers": {"playwright": {"command": "npx", "args": ["x"]}}}), encoding="utf-8")
    run(tmp_path, "--yes", "--client", "claude")
    data = read_json(tmp_path / ".mcp.json")
    assert data["other"] == 1 and data["mcpServers"]["playwright"] == {"command": "npx", "args": ["x"]}
    assert "tracewright" in data["mcpServers"]
    assert not (tmp_path / ".cursor").exists()  # --client limits what is touched


def test_changed_tenant_updates_only_our_entry(tmp_path):
    run(tmp_path, "--yes", "--client", "claude")
    run(tmp_path, "--yes", "--client", "claude", tenant="t2")
    assert read_json(tmp_path / ".mcp.json")["mcpServers"]["tracewright"]["env"]["QA_MCP_TENANT_ID"] == "t2"


def test_optional_environment_flags(tmp_path):
    cli.main(["init", "--tenant-id", "t", "--dir", str(tmp_path), "--yes", "--client", "cursor",
              "--environment-id", "E1", "--base-url", "http://app.test"])
    env = read_json(tmp_path / ".cursor" / "mcp.json")["mcpServers"]["tracewright"]["env"]
    assert env == {"QA_MCP_TENANT_ID": "t", "QA_MCP_ENVIRONMENT_ID": "E1", "QA_MCP_BASE_URL": "http://app.test"}


def test_no_secrets_in_written_entries(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    run(tmp_path, "--yes")
    assert all("sk-secret" not in p.read_text(encoding="utf-8") for p in tmp_path.rglob("*") if p.is_file())


@pytest.mark.parametrize("name,content", [(".mcp.json", "{not json"), (".mcp.json", "[1]"),
                                          (".mcp.json", '{"mcpServers": []}'), (".codex/config.toml", "a = [")])
def test_refuses_unparseable_files_and_writes_nothing(tmp_path, capsys, name, content):
    p = tmp_path / name
    p.parent.mkdir(exist_ok=True)
    p.write_text(content, encoding="utf-8")
    assert run(tmp_path, "--yes") == 1
    assert p.read_text(encoding="utf-8") == content
    assert [q for q in tmp_path.rglob("*") if q.is_file()] == [p]  # not even the other clients' files
    assert "nothing was written" in capsys.readouterr().err or "by hand" in capsys.readouterr().err


def test_dry_run_writes_nothing(tmp_path, capsys):
    assert run(tmp_path, "--dry-run") == 0
    assert list(tmp_path.iterdir()) == []
    assert "would create" in capsys.readouterr().out


def test_non_interactive_without_yes_writes_nothing(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", type("S", (), {"isatty": lambda self: False})())
    assert run(tmp_path) == 1
    assert list(tmp_path.iterdir()) == []
    assert "re-run with --yes" in capsys.readouterr().out


def test_interactive_confirmation_per_file(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.stdin", type("S", (), {"isatty": lambda self: True})())
    answers = iter(["y", "n", "yes"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert run(tmp_path) == 0
    assert (tmp_path / ".mcp.json").exists() and not (tmp_path / ".cursor").exists()
    assert (tmp_path / ".codex" / "config.toml").exists()


def test_tenant_required(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("QA_MCP_TENANT_ID", raising=False)
    assert cli.main(["init", "--dir", str(tmp_path), "--yes"]) == 2


# -- codex TOML: text-level merge ------------------------------------------------------

CODEX = '''# my settings
model = "o3"   # keep me

[mcp_servers.other]
command = "foo"
args = ["a"]

[mcp_servers.other.env]
K = "v"

[profiles.fast]
x = 1
'''


def test_toml_merge_preserves_comments_and_other_tables(tmp_path):
    p = tmp_path / ".codex" / "config.toml"
    p.parent.mkdir()
    p.write_text(CODEX, encoding="utf-8")
    run(tmp_path, "--yes", "--client", "codex")
    text = p.read_text(encoding="utf-8")
    assert text.startswith(CODEX.rstrip()) and "# keep me" in text
    data = tomllib.loads(text)
    assert data["mcp_servers"]["other"]["env"] == {"K": "v"} and data["profiles"]["fast"] == {"x": 1}
    assert data["mcp_servers"]["tracewright"]["env"]["QA_MCP_TENANT_ID"] == "t1"


def test_toml_replace_existing_entry_in_the_middle(tmp_path):
    p = tmp_path / ".codex" / "config.toml"
    p.parent.mkdir()
    p.write_text('[mcp_servers.tracewright]\ncommand = "old"\n\n[mcp_servers.tracewright.env]\nA = "1"\n\n'
                 '[mcp_servers.keep]\ncommand = "k"\n', encoding="utf-8")
    run(tmp_path, "--yes", "--client", "codex")
    data = tomllib.loads(p.read_text(encoding="utf-8"))
    assert data["mcp_servers"]["keep"] == {"command": "k"}
    assert data["mcp_servers"]["tracewright"]["command"] != "old"
    assert "A" not in data["mcp_servers"]["tracewright"]["env"]
    assert p.read_text(encoding="utf-8").count("[mcp_servers.tracewright]") == 1


def test_toml_inline_layout_is_refused_not_guessed(tmp_path, capsys):
    p = tmp_path / ".codex" / "config.toml"
    p.parent.mkdir()
    original = 'mcp_servers = { other = { command = "x" } }\n'
    p.write_text(original, encoding="utf-8")
    assert run(tmp_path, "--yes", "--client", "codex") == 1
    assert p.read_text(encoding="utf-8") == original
    assert "by hand" in capsys.readouterr().err


def test_registered_command_reader(tmp_path):
    assert register.registered_command("claude", tmp_path) is None
    run(tmp_path, "--yes")
    for c in register.CLIENT_FILES:
        assert register.registered_command(c, tmp_path)
