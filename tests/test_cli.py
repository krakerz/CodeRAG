import pytest

from coderag.cli import main
from coderag.store import open_store


def test_bench_usage_and_help(capsys):
    assert main(["bench"]) == 2
    out = capsys.readouterr().out
    assert "embed" in out
    with pytest.raises(SystemExit) as excinfo:
        main(["bench", "embed", "--help"])
    assert excinfo.value.code == 0


def test_status_lists_indexes(tmp_path, monkeypatch, capsys):
    import json

    cfg = tmp_path / "c.toml"
    cfg.write_text(f'data_dir = "{(tmp_path / "d").as_posix()}"\n')
    monkeypatch.setenv("CODERAG_CONFIG", str(cfg))
    with open_store("demo", tmp_path / "d"):
        pass
    assert main(["status"]) == 0
    tui_out = capsys.readouterr().out
    assert "CodeRAG" in tui_out and "demo" in tui_out
    assert main(["status", "--plain"]) == 0
    assert "demo.sqlite" in capsys.readouterr().out
    assert main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["repos"][0]["filename"] == "demo.sqlite"


def test_embed_server_print_cmd(tmp_path, monkeypatch, capsys):
    exe = tmp_path / "llama-server"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        f'data_dir = "{tmp_path.as_posix()}"\n[embed.server]\nbinary = "{exe.as_posix()}"\n'
    )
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
        f'projects_root = "{root.as_posix()}"\ndata_dir = "{(tmp_path / "d").as_posix()}"\n'
        f'ignore_file = "{(root / ".coderagignore").as_posix()}"\n'
        '[embed]\nurls = ["http://127.0.0.1:9/v1"]\n'
    )
    monkeypatch.setenv("CODERAG_CONFIG", str(cfg))
    return tmp_path / "d"


def test_index_and_status(tmp_path, monkeypatch, capsys):
    import json

    data = _cli_cfg(tmp_path, monkeypatch)
    assert main(["index", "app", "--no-embed"]) == 0
    assert "app: 1 files" in capsys.readouterr().out
    assert (data / "app.sqlite").exists()
    assert main(["status"]) == 0
    tui_out = capsys.readouterr().out
    assert "Indexes (1)" in tui_out and "app" in tui_out and "unreachable" in tui_out
    assert main(["status", "--plain"]) == 0
    plain_out = capsys.readouterr().out
    assert "files 1" in plain_out and "pending 1" in plain_out and "unreachable" in plain_out
    assert main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["totals"]["files"] == 1
    assert payload["totals"]["pending"] == 1
    assert payload["backends"][0]["state"].startswith("unreachable")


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


def test_search_modes_and_json(tmp_path, monkeypatch, capsys):
    import json

    _cli_cfg(tmp_path, monkeypatch)
    assert main(["index", "app", "--no-embed"]) == 0
    capsys.readouterr()
    assert main(["search", "hello"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("1 hit (lexical)") and "app/a.py:1 [function hello]" in out
    assert main(["search", "hello", "--mode", "def", "--json", "--repo", "APP"]) == 0
    (hit,) = json.loads(capsys.readouterr().out)
    assert hit["repo"] == "app" and hit["source"] == "def" and hit["match_line"] == 1
    assert main(["search", "hello", "--repo", "nope"]) == 1
    assert "no index for repo" in capsys.readouterr().err


def test_search_hybrid_degrades_and_semantic_fails_without_server(tmp_path, monkeypatch, capsys):
    _cli_cfg(tmp_path, monkeypatch)
    assert main(["index", "app", "--no-embed"]) == 0
    capsys.readouterr()
    assert main(["search", "hello function", "--mode", "hybrid"]) == 0
    assert "degraded: embedder unavailable" in capsys.readouterr().out
    assert main(["search", "hello", "--mode", "semantic"]) == 1
    assert "all embedding backends failed" in capsys.readouterr().err


def test_mcp_flags(monkeypatch):
    import coderag.mcp_server as ms

    calls = []
    monkeypatch.setattr(ms, "run", lambda: calls.append("stdio") or 0)
    monkeypatch.setattr(ms, "run_http", lambda h, p, a: calls.append((h, p, a)) or 0)
    assert main(["mcp"]) == 0
    assert main(["mcp", "--http"]) == 0
    argv = [
        "mcp",
        "--http",
        "--host",
        "172.17.0.1",
        "--port",
        "9",
        "--allow-host",
        "a",
        "--allow-host",
        "b",
    ]
    assert main(argv) == 0
    assert calls == ["stdio", ("127.0.0.1", 8184, []), ("172.17.0.1", 9, ["a", "b"])]


def test_prune(tmp_path, monkeypatch, capsys):
    import shutil

    data = _cli_cfg(tmp_path, monkeypatch)
    assert main(["prune"]) == 0
    assert capsys.readouterr().out.strip() == "nothing to prune"

    assert main(["index", "app", "--no-embed"]) == 0
    capsys.readouterr()

    # Still exists: nothing to prune.
    assert main(["prune"]) == 0
    assert capsys.readouterr().out.strip() == "nothing to prune"

    # Remove folder: dry-run reports it without deleting, real run deletes it.
    shutil.rmtree(tmp_path / "projects" / "app")
    assert main(["prune", "--dry-run"]) == 0
    assert "would prune app (missing): app.sqlite" in capsys.readouterr().out
    assert (data / "app.sqlite").exists()

    assert main(["prune"]) == 0
    assert "pruned app (missing): app.sqlite" in capsys.readouterr().out
    assert not (data / "app.sqlite").exists()

    # Excluded index is kept unless --excluded is passed.
    extra = tmp_path / "projects" / "extra"
    extra.mkdir()
    (extra / "a.py").write_text("def x():\n    return 1\n")
    assert main(["index", "extra", "--no-embed"]) == 0
    capsys.readouterr()
    (tmp_path / "projects" / ".coderagignore").write_text("/hiiboss-selly/\n/extra/\n")
    assert main(["prune"]) == 0
    assert capsys.readouterr().out.strip() == "nothing to prune"
    assert main(["prune", "--excluded"]) == 0
    assert "pruned extra (excluded): extra.sqlite" in capsys.readouterr().out
    assert not (data / "extra.sqlite").exists()
