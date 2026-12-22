import os
import stat
import sys
from pathlib import Path

import httpx
import pytest

from coderag import embed_server
from coderag.config import Config, EmbedServerConfig
from coderag.embed_server import (
    EmbedServerError,
    build_argv,
    download_model,
    lib_env,
    resolve_binary,
    resolve_model,
    run,
)


def _exe(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_build_argv_defaults(tmp_path):
    argv = build_argv(tmp_path / "llama-server", tmp_path / "m.gguf", EmbedServerConfig(), 8080)
    assert argv == [
        str(tmp_path / "llama-server"), "-m", str(tmp_path / "m.gguf"), "--embedding",
        "--pooling", "mean", "-ngl", "99", "-b", "2048", "-ub", "2048", "--parallel", "4",
        "-c", "8192", "--host", "127.0.0.1", "--port", "8080", "--sleep-idle-seconds", "300",
    ]  # fmt: skip


def test_build_argv_sleep_disabled(tmp_path):
    sv = EmbedServerConfig(sleep_idle_seconds=0)
    argv = build_argv(tmp_path / "llama-server", tmp_path / "m.gguf", sv, 8080)
    assert "--sleep-idle-seconds" not in argv


def test_build_argv_extra_args(tmp_path):
    sv = EmbedServerConfig(extra_args=["--no-mmap", "-fa"])
    argv = build_argv(tmp_path / "b", tmp_path / "m", sv, 1)
    assert argv[-2:] == ["--no-mmap", "-fa"]
    assert argv[argv.index("--port") + 1] == "1"


def test_resolve_binary_path_lookup(tmp_path, monkeypatch):
    exe = _exe(tmp_path / ("llama-server.exe" if sys.platform == "win32" else "llama-server"))
    monkeypatch.setenv("PATH", str(tmp_path))
    assert resolve_binary("llama-server") == exe


def test_resolve_binary_explicit_path_and_tilde(tmp_path, monkeypatch):
    exe = _exe(tmp_path / "bin" / "ls2")
    assert resolve_binary(str(exe)) == exe
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Path.home() on Windows
    assert resolve_binary("~/bin/ls2") == exe


def test_resolve_binary_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(EmbedServerError, match="embed.server.binary"):
        resolve_binary("llama-server")
    with pytest.raises(EmbedServerError):
        resolve_binary(str(tmp_path / "nope" / "llama-server"))


def test_resolve_model(tmp_path, monkeypatch):
    assert resolve_model("m.gguf", tmp_path) == tmp_path / "models" / "m.gguf"
    assert resolve_model(str(tmp_path / "x.gguf"), tmp_path / "d") == tmp_path / "x.gguf"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Path.home() on Windows
    assert resolve_model("~/x.gguf", tmp_path / "d") == Path(tmp_path / "x.gguf")


def test_lib_env_windows_is_empty(tmp_path):
    (tmp_path / "ggml.dll").write_text("")
    assert lib_env(tmp_path / "llama-server.exe", {}, "win32") == {}


def test_run_uses_child_process_on_windows(tmp_path, monkeypatch):
    exe = _exe(tmp_path / "llama-server")
    (tmp_path / "d" / "models").mkdir(parents=True)
    (tmp_path / "d" / "models" / "m.gguf").write_text("x")
    cfg = Config(data_dir=tmp_path / "d")
    cfg.embed.server.binary, cfg.embed.server.model_file = str(exe), "m.gguf"
    cfg.embed.server.port = 31999
    seen = {}

    class FakeProc:
        def wait(self, timeout=None):
            return 7

    def fake_popen(argv, **kw):
        seen["argv"] = argv
        return FakeProc()

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(embed_server.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(embed_server.osutil, "kill_with_parent", lambda p: None)
    monkeypatch.setattr(embed_server.osutil, "no_window_flags", lambda: 0x08000000)
    monkeypatch.setattr(os, "execvpe", lambda *a: pytest.fail("execvpe must not run on Windows"))
    assert run(cfg) == 7
    assert seen["argv"][0] == str(exe)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
def test_lib_env(tmp_path):
    exe = _exe(tmp_path / "llama-server")
    assert lib_env(exe, {}, "linux") == {}
    (tmp_path / "libggml-base.so.1").write_text("")
    assert lib_env(exe, {}, "linux") == {"LD_LIBRARY_PATH": str(tmp_path)}
    got = lib_env(exe, {"LD_LIBRARY_PATH": "/x"}, "linux")
    assert got == {"LD_LIBRARY_PATH": f"{tmp_path}{os.pathsep}/x"}
    assert lib_env(exe, {}, "darwin") == {}
    (tmp_path / "libggml.dylib").write_text("")
    assert lib_env(exe, {}, "darwin") == {"DYLD_LIBRARY_PATH": str(tmp_path)}


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_download_success(tmp_path):
    dest = tmp_path / "a" / "m.gguf"
    c = _client(lambda r: httpx.Response(200, content=b"x" * 3000))
    download_model("http://h/m.gguf", dest, c)
    assert dest.read_bytes() == b"x" * 3000
    assert not dest.with_name("m.gguf.part").exists()


def test_download_http_failure_leaves_nothing(tmp_path):
    dest = tmp_path / "m.gguf"
    c = _client(lambda r: httpx.Response(404))
    with pytest.raises(EmbedServerError, match="download"):
        download_model("http://h/m.gguf", dest, c)
    assert list(tmp_path.iterdir()) == []


def test_download_midstream_failure_removes_part(tmp_path):
    def stream():
        yield b"abc"
        raise httpx.ReadError("boom")

    dest = tmp_path / "m.gguf"
    c = _client(lambda r: httpx.Response(200, content=stream()))
    with pytest.raises(EmbedServerError):
        download_model("http://h/m.gguf", dest, c)
    assert list(tmp_path.iterdir()) == []


def test_run_missing_binary_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert run(Config(data_dir=tmp_path)) == 2
    assert "embed.server.binary" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
def test_run_print_cmd(tmp_path, monkeypatch, capsys):
    exe = _exe(tmp_path / "llama-server")
    mac = sys.platform == "darwin"
    (tmp_path / ("libggml.dylib" if mac else "libggml.so")).write_text("")
    var = "DYLD_LIBRARY_PATH" if mac else "LD_LIBRARY_PATH"
    cfg = Config(data_dir=tmp_path)
    cfg.embed.server.binary = str(exe)
    monkeypatch.delenv(var, raising=False)
    assert run(cfg, print_cmd=True) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"{var}={tmp_path} {exe} -m ")
    assert "--embedding" in out


def test_run_download_only(tmp_path, monkeypatch):
    exe = _exe(tmp_path / "llama-server")
    cfg = Config(data_dir=tmp_path / "d")
    cfg.embed.server.binary = str(exe)
    calls = []
    monkeypatch.setattr("coderag.embed_server.download_model", lambda u, d: calls.append((u, d)))
    assert run(cfg, download_only=True) == 0
    sv = cfg.embed.server
    assert calls == [(sv.model_url, tmp_path / "d" / "models" / sv.model_file)]


def test_missing_binary_points_at_llama_install(tmp_path, monkeypatch):
    monkeypatch.setattr("coderag.embed_server.default_install_binary", lambda: tmp_path / "nope")
    with pytest.raises(EmbedServerError) as e:
        resolve_binary("definitely-not-llama-server")
    assert "coderag llama-install" in str(e.value) and "LM Studio" in str(e.value)


def test_default_install_location_is_found(tmp_path, monkeypatch):
    exe = tmp_path / "llama-server"
    exe.write_text("")
    monkeypatch.setattr("coderag.embed_server.default_install_binary", lambda: exe)
    assert resolve_binary("definitely-not-llama-server") == exe
