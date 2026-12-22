import socket
import sys

import httpx
import pytest

from coderag import ports
from coderag.cli import main
from coderag.config import AUTO, BackendConfig, Config, embed_server_url, parse_config
from coderag.embed_server import run
from coderag.ports import PORT_RANGE, ensure_port, is_free, pick_port, read_port, write_port
from coderag.search import server_states


def test_pick_port_is_free_and_in_range():
    port = pick_port("127.0.0.1")
    assert PORT_RANGE[0] <= port <= PORT_RANGE[1]
    assert is_free("127.0.0.1", port)


def test_ensure_port_persists_and_reuses(tmp_path):
    first = ensure_port(tmp_path, "127.0.0.1", "m.gguf")
    assert read_port(tmp_path) == first
    assert (tmp_path / "embed-server.port").read_text().strip() == str(first)
    assert ensure_port(tmp_path, "127.0.0.1", "m.gguf") == first
    assert [p.name for p in tmp_path.iterdir()] == ["embed-server.port"]


def test_ensure_port_repicks_when_taken_by_something_else(tmp_path, monkeypatch):
    monkeypatch.setattr(ports, "serves_model", lambda *a: False)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        busy = s.getsockname()[1]
        write_port(tmp_path, busy)
        new = ensure_port(tmp_path, "127.0.0.1", "m.gguf")
    assert new != busy
    assert read_port(tmp_path) == new


def test_ensure_port_keeps_busy_port_when_it_is_our_server(tmp_path, monkeypatch):
    monkeypatch.setattr(ports, "serves_model", lambda *a: True)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        busy = s.getsockname()[1]
        write_port(tmp_path, busy)
        assert ensure_port(tmp_path, "127.0.0.1", "m.gguf") == busy


def test_serves_model(monkeypatch):
    body = {"data": [{"id": "/x/nomic.gguf"}]}
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *a, **k: httpx.Response(200, json=body, request=httpx.Request("GET", "http://h")),
    )
    assert ports.serves_model("h", 1, "nomic.gguf")
    assert not ports.serves_model("h", 1, "other.gguf")

    def boom(*a, **k):
        raise httpx.ConnectError("no")

    monkeypatch.setattr(httpx, "get", boom)
    assert not ports.serves_model("h", 1, "nomic.gguf")


def test_read_port_ignores_garbage(tmp_path):
    (tmp_path / "embed-server.port").write_text("nope")
    assert read_port(tmp_path) is None
    (tmp_path / "embed-server.port").write_text("99999")
    assert read_port(tmp_path) is None


def test_pinned_port_needs_no_file(tmp_path):
    cfg = parse_config({"data_dir": str(tmp_path), "embed": {"server": {"port": 18080}}})
    assert embed_server_url(cfg) == "http://127.0.0.1:18080/v1"
    assert not (tmp_path / "embed-server.port").exists()


def test_auto_url_resolves_from_file_and_clients_never_create_it(tmp_path):
    cfg = Config(data_dir=tmp_path)
    assert cfg.embed.server.port == AUTO
    assert embed_server_url(cfg) is None
    assert [b.name for b in cfg.embed.resolved_backends(tmp_path)] == ["lmstudio", "ollama"]
    states = dict(server_states(Config(data_dir=tmp_path)))
    assert "not started yet" in states["llama-server"]
    assert not (tmp_path / "embed-server.port").exists()
    write_port(tmp_path, 23456)
    first = cfg.embed.resolved_backends(tmp_path)[0]
    assert (first.name, first.url) == ("llama-server", "http://127.0.0.1:23456/v1")


def test_custom_backend_with_auto_url(tmp_path):
    cfg = Config(data_dir=tmp_path)
    cfg.embed.backends = [BackendConfig("mine", "auto", "m")]
    write_port(tmp_path, 34567)
    (b,) = cfg.embed.resolved_backends(tmp_path)
    assert b.url == "http://127.0.0.1:34567/v1"


def test_embedder_picks_up_the_port_once_it_exists(tmp_path):
    from coderag.embed import Embedder, EmbedUnavailable

    cfg = Config(data_dir=tmp_path)
    cfg.embed.backends = [BackendConfig("mine", "auto", "m")]
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})

    with Embedder(cfg.embed, data_dir=tmp_path, transport=httpx.MockTransport(handler)) as e:
        with pytest.raises(EmbedUnavailable, match="embed-server"):
            e.embed(["a"])
        write_port(tmp_path, 40404)
        assert e.embed(["a"]) == [[1.0, 0.0]]
    assert seen == ["http://127.0.0.1:40404/v1/embeddings"]


def test_status_shows_port(tmp_path, monkeypatch, capsys):
    c = tmp_path / "c.toml"
    c.write_text(
        f'data_dir = "{(tmp_path / "d").as_posix()}"\n'
        '[[embed.backends]]\nname="x"\nurl="auto"\nmodel="m"\n'
    )
    monkeypatch.setenv("CODERAG_CONFIG", str(c))
    main(["status"])
    assert "not chosen yet" in capsys.readouterr().out
    main(["status", "--plain"])
    assert "embed server port: not chosen yet" in capsys.readouterr().out
    assert not (tmp_path / "d").exists()
    write_port(tmp_path / "d", 45678)
    main(["status"])
    out = capsys.readouterr().out
    assert "45678" in out
    assert "http://127.0.0.1:45678/v1" in out
    main(["status", "--plain"])
    plain_out = capsys.readouterr().out
    assert "embed server port: 45678" in plain_out
    assert "http://127.0.0.1:45678/v1" in plain_out


def test_print_cmd_does_not_choose_a_port(tmp_path, monkeypatch, capsys):
    exe = tmp_path / "llama-server"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    cfg = Config(data_dir=tmp_path / "d")
    cfg.embed.server.binary = str(exe)
    assert run(cfg, print_cmd=True) == 0
    assert "<chosen on start>" in capsys.readouterr().out
    assert not (tmp_path / "d").exists()
    write_port(tmp_path / "d", 31111)
    run(cfg, print_cmd=True)
    assert "--port 31111" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
def test_run_auto_port_is_passed_to_llama_server(tmp_path, monkeypatch):
    exe = tmp_path / "llama-server"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    (tmp_path / "d" / "models").mkdir(parents=True)
    (tmp_path / "d" / "models" / "m.gguf").write_text("x")
    cfg = Config(data_dir=tmp_path / "d")
    cfg.embed.server.binary, cfg.embed.server.model_file = str(exe), "m.gguf"
    calls = []
    monkeypatch.setattr("os.execvpe", lambda f, argv, env: calls.append(argv))
    run(cfg)
    port = read_port(tmp_path / "d")
    assert port and calls[0][calls[0].index("--port") + 1] == str(port)
