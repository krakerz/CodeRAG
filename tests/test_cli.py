from coderag.cli import main
from coderag.store import open_store


def test_stub_commands_exit_2(capsys):
    for cmd in ("index", "watch", "search", "bench"):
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
