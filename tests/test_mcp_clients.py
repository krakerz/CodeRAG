import json
import subprocess
import sys
import tomllib

import pytest

from coderag import mcp_clients as mc
from coderag.cli import main

CMD = "/opt/coderag/coderag"


@pytest.fixture(autouse=True)
def scratch_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Path.home() on Windows
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    monkeypatch.chdir(tmp_path)
    return home


def _app_dir(name: str) -> str:
    """Where VS Code / Claude Desktop keep their config, relative to the scratch home."""
    if sys.platform == "darwin":
        return f"Library/Application Support/{name}"
    if sys.platform == "win32":
        return f"AppData/Roaming/{name}"
    return f".config/{name}"


JSON_FILES = {
    "opencode": (".config/opencode/opencode.json", "mcp",
                 {"type": "local", "command": [CMD, "mcp"], "enabled": True}),
    "gemini-cli": (".gemini/settings.json", "mcpServers", {"command": CMD, "args": ["mcp"]}),
    "agy": (".gemini/antigravity/mcp_config.json", "mcpServers", {"command": CMD, "args": ["mcp"]}),
    "cursor": (".cursor/mcp.json", "mcpServers", {"command": CMD, "args": ["mcp"]}),
    "vscode": (f"{_app_dir('Code')}/User/mcp.json", "servers",
               {"type": "stdio", "command": CMD, "args": ["mcp"]}),
    "claude-desktop": (f"{_app_dir('Claude')}/claude_desktop_config.json", "mcpServers",
                       {"command": CMD, "args": ["mcp"]}),
}  # fmt: skip


@pytest.mark.parametrize("client", JSON_FILES)
def test_json_fresh_file(client, scratch_home):
    rel, key, entry = JSON_FILES[client]
    r = mc.install(client, CMD)
    path = scratch_home / rel
    assert r.status == "written" and r.target == str(path)
    assert json.loads(path.read_text()) == {key: {"coderag": entry}}
    assert path.read_text().startswith('{\n  "')  # indent 2
    assert not path.with_name(path.name + ".coderag.bak").exists()


@pytest.mark.parametrize("client", JSON_FILES)
def test_json_keeps_other_servers_and_backs_up(client, scratch_home):
    rel, key, entry = JSON_FILES[client]
    path = scratch_home / rel
    path.parent.mkdir(parents=True)
    original = {"theme": "dark", key: {"other": {"command": "x"}}}
    path.write_text(json.dumps(original))
    assert mc.install(client, CMD).status == "written"
    data = json.loads(path.read_text())
    assert data["theme"] == "dark"
    assert data[key] == {"other": {"command": "x"}, "coderag": entry}
    bak = path.with_name(path.name + ".coderag.bak")
    assert json.loads(bak.read_text()) == original


@pytest.mark.parametrize("client", JSON_FILES)
def test_json_idempotent(client, scratch_home):
    mc.install(client, CMD)
    path = scratch_home / JSON_FILES[client][0]
    before = path.read_text()
    assert mc.install(client, CMD).status == "already"
    assert path.read_text() == before
    assert not path.with_name(path.name + ".coderag.bak").exists()


@pytest.mark.parametrize("client", JSON_FILES)
def test_json_malformed_is_an_error_and_untouched(client, scratch_home):
    path = scratch_home / JSON_FILES[client][0]
    path.parent.mkdir(parents=True)
    path.write_text("{ // comment\n")
    with pytest.raises(mc.McpInstallError, match="not valid JSON"):
        mc.install(client, CMD)
    assert path.read_text() == "{ // comment\n"
    assert not path.with_name(path.name + ".coderag.bak").exists()


@pytest.mark.parametrize("client", [*JSON_FILES, "codex"])
def test_print_writes_nothing(client, scratch_home, capsys):
    r = mc.install(client, CMD, print_only=True)
    assert r.status == "printed" and CMD in r.snippet
    assert list(scratch_home.iterdir()) == []
    assert main(["mcp-install", client, "--print"]) == 0
    assert list(scratch_home.iterdir()) == []


def test_changed_command_updates_entry(scratch_home):
    mc.install("cursor", "/old/coderag")
    assert mc.install("cursor", CMD).status == "written"
    data = json.loads((scratch_home / ".cursor/mcp.json").read_text())
    assert data["mcpServers"]["coderag"]["command"] == CMD


def test_codex_fresh(scratch_home):
    r = mc.install("codex", CMD)
    path = scratch_home / ".codex/config.toml"
    assert r.status == "written"
    assert tomllib.loads(path.read_text()) == {
        "mcp_servers": {"coderag": {"command": CMD, "args": ["mcp"]}}
    }


def test_codex_keeps_comments_and_other_tables(scratch_home):
    path = scratch_home / ".codex/config.toml"
    path.parent.mkdir(parents=True)
    original = '# my config\nmodel = "x"\n\n[mcp_servers.other]\ncommand = "o"  # keep\n'
    path.write_text(original)
    mc.install("codex", CMD)
    text = path.read_text()
    assert text.startswith(original)
    assert tomllib.loads(text)["mcp_servers"]["coderag"]["command"] == CMD
    assert path.with_name("config.toml.coderag.bak").exists()


def test_codex_replaces_only_its_table_and_is_idempotent(scratch_home):
    path = scratch_home / ".codex/config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(
        '[mcp_servers.coderag]\ncommand = "/old"\nargs = ["mcp"]\n\n'
        '[mcp_servers.after]\ncommand = "a" # c\n'
    )
    assert mc.install("codex", CMD).status == "written"
    text = path.read_text()
    data = tomllib.loads(text)
    assert data["mcp_servers"]["coderag"]["command"] == CMD
    assert data["mcp_servers"]["after"] == {"command": "a"}
    assert "# c" in text and "/old" not in text
    assert mc.install("codex", CMD).status == "already"
    assert path.read_text() == text


def test_codex_malformed_toml(scratch_home):
    path = scratch_home / ".codex/config.toml"
    path.parent.mkdir(parents=True)
    path.write_text("[oops\n")
    with pytest.raises(mc.McpInstallError, match="not valid TOML"):
        mc.install("codex", CMD)
    assert path.read_text() == "[oops\n"


def test_generic_prints_standard_json(scratch_home):
    r = mc.install("generic", CMD)
    assert json.loads(r.snippet) == {"mcpServers": {"coderag": {"command": CMD, "args": ["mcp"]}}}
    assert list(scratch_home.iterdir()) == []


def test_claude_code_without_claude_prints(monkeypatch, scratch_home):
    monkeypatch.setattr(mc.shutil, "which", lambda n: None)
    r = mc.install("claude-code", CMD)
    assert r.status == "printed"
    assert r.snippet == f"claude mcp add --scope user coderag -- {CMD} mcp"


def test_claude_code_runs_claude(monkeypatch, scratch_home):
    monkeypatch.setattr(mc.shutil, "which", lambda n: "/bin/claude")
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1 if argv[2] == "get" else 0, "", "")

    monkeypatch.setattr(mc.subprocess, "run", fake_run)
    assert mc.install("claude-code", CMD, scope="project").status == "ran"
    assert calls[-1] == ["/bin/claude", "mcp", "add", "--scope", "project", "coderag", "--",
                         CMD, "mcp"]  # fmt: skip
    assert mc.install("claude-code", CMD, print_only=True).status == "printed"
    assert len(calls) == 2


def test_claude_code_already_and_failure(monkeypatch, scratch_home):
    monkeypatch.setattr(mc.shutil, "which", lambda n: "/bin/claude")
    monkeypatch.setattr(
        mc.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", "")
    )
    assert mc.install("claude-code", CMD).status == "already"
    monkeypatch.setattr(
        mc.subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(
            argv, 1 if argv[2] == "get" else 2, "", "bad"
        ),
    )
    with pytest.raises(mc.McpInstallError, match="bad"):
        mc.install("claude-code", CMD)


def test_project_scope(scratch_home, tmp_path):
    mc.install("cursor", CMD, scope="project")
    assert (tmp_path / ".cursor/mcp.json").exists()
    with pytest.raises(mc.McpInstallError, match="no project scope"):
        mc.install("claude-desktop", CMD, scope="project")


def test_unknown_client_and_list(capsys):
    with pytest.raises(mc.McpInstallError, match="unknown client"):
        mc.install("nope", CMD)
    assert main(["mcp-install", "--list"]) == 0
    out = capsys.readouterr().out
    for name in ("claude-code", "codex", "opencode", "gemini-cli", "agy", "cursor", "vscode"):
        assert name in out


def test_cli_reports_status(scratch_home, capsys):
    assert main(["mcp-install", "cursor"]) == 0
    assert "configured" in capsys.readouterr().out
    assert main(["mcp-install", "cursor"]) == 0
    assert "already configured" in capsys.readouterr().out
    (scratch_home / ".cursor/mcp.json").write_text("{")
    assert main(["mcp-install", "cursor"]) == 1
    assert "not valid JSON" in capsys.readouterr().err


def test_agy_prefers_existing_cli_config(scratch_home):
    cfg = scratch_home / ".gemini" / "config" / "mcp_config.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"mcpServers": {"qmd": {"command": "qmd"}}}))
    r = mc.install("agy", CMD)
    assert r.target == str(cfg)
    data = json.loads(cfg.read_text())
    assert data["mcpServers"]["qmd"] == {"command": "qmd"}
    assert data["mcpServers"]["coderag"] == {"command": CMD, "args": ["mcp"]}
    assert not (scratch_home / ".gemini" / "antigravity").exists()


@pytest.mark.parametrize(
    ("client", "rel"),
    [("vscode", "Code/User/mcp.json"), ("claude-desktop", "Claude/claude_desktop_config.json")],
)
def test_windows_paths_use_appdata(client, rel, scratch_home, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    assert mc.install(client, CMD).target == str(tmp_path / "Roaming" / rel)
