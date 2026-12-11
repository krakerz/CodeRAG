from coderag.cli import main
from coderag.store import open_store


def test_stub_commands_exit_2(capsys):
    for cmd in ("search", "bench"):
        assert main([cmd]) == 2
    assert "not implemented yet" in capsys.readouterr().err


def test_status_lists_indexes(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'data_dir = "{tmp_path / "d"}"\n')
    monkeypatch.setenv("CODERAG_CONFIG", str(cfg))
    with open_store("demo", tmp_path / "d"):
        pass
    assert main(["status"]) == 0
    assert "demo.sqlite" in capsys.readouterr().out


def test_embed_server_print_cmd(tmp_path, monkeypatch, capsys):
    exe = tmp_path / "llama-server"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'data_dir = "{tmp_path}"\n[embed.server]\nbinary = "{exe}"\n')
    monkeypatch.setenv("CODERAG_CONFIG", str(cfg))
    assert main(["embed-server", "--print-cmd"]) == 0
    assert "--embedding" in capsys.readouterr().out


def _cli_cfg(tmp_path, monkeypatch):
    from conftest import git_init, write

    root = tmp_path / "projects"
    repo = git_init(root / "app")
    write(repo, "a.py", "def hello():\n    return 1\n")
    secret = git_init(root / "hiiboss-selly")
    write(secret, "a.py")
    (root / ".coderagignore").write_text("/hiiboss-selly/\n")
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        f'projects_root = "{root}"\ndata_dir = "{tmp_path / "d"}"\n'
        f'ignore_file = "{root / ".coderagignore"}"\n'
        '[embed]\nurls = ["http://127.0.0.1:9/v1"]\n'
    )
    monkeypatch.setenv("CODERAG_CONFIG", str(cfg))
    return tmp_path / "d"


def test_index_and_status(tmp_path, monkeypatch, capsys):
    data = _cli_cfg(tmp_path, monkeypatch)
    assert main(["index", "app", "--no-embed"]) == 0
    assert "app: 1 files" in capsys.readouterr().out
    assert (data / "app.sqlite").exists()
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "files 1" in out and "pending 1" in out and "unreachable" in out


def test_index_refuses_excluded_repo(tmp_path, monkeypatch, capsys):
    data = _cli_cfg(tmp_path, monkeypatch)
    assert main(["index", "hiiboss-selly", "--no-embed"]) == 1
    assert "excluded" in capsys.readouterr().err
    assert main(["index", str(tmp_path / "projects" / "hiiboss-selly"), "--no-embed"]) == 1
    assert main(["index", "--all", "--no-embed"]) == 0
    assert sorted(p.name for p in data.glob("*.sqlite")) == ["app.sqlite"]


def test_index_without_server_keeps_keyword_index(tmp_path, monkeypatch, capsys):
    _cli_cfg(tmp_path, monkeypatch)
    assert main(["index", "app"]) == 0
    out = capsys.readouterr().out
    assert "pending" in out and "embedder unavailable" in out
