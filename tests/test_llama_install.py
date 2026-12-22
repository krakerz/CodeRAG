import io
import json
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

import httpx
import pytest

from coderag import llama_install as li
from coderag import paths

TAG = "b9999"
NAMES = [
    f"cudart-llama-{TAG}-bin-ubuntu-cuda-12.8-x64.tar.gz",
    f"llama-{TAG}-bin-macos-arm64.tar.gz",
    f"llama-{TAG}-bin-macos-x64.tar.gz",
    f"llama-{TAG}-bin-ubuntu-arm64.tar.gz",
    f"llama-{TAG}-bin-ubuntu-cuda-12.8-x64.tar.gz",
    f"llama-{TAG}-bin-ubuntu-cuda-13.5-x64.tar.gz",
    f"llama-{TAG}-bin-ubuntu-rocm-10.0-x64.tar.gz",
    f"llama-{TAG}-bin-ubuntu-vulkan-arm64.tar.gz",
    f"llama-{TAG}-bin-ubuntu-vulkan-x64.tar.gz",
    f"llama-{TAG}-bin-ubuntu-x64.tar.gz",
    f"llama-{TAG}-bin-win-cpu-x64.zip",
    f"llama-{TAG}-bin-win-cpu-arm64.zip",
    f"llama-{TAG}-bin-win-vulkan-x64.zip",
    f"llama-{TAG}-bin-win-cuda-12.4-x64.zip",
    f"llama-{TAG}-bin-win-cuda-13.5-x64.zip",
    f"llama-{TAG}-bin-win-rocm-10.0-x64.zip",
    "cudart-llama-bin-win-cuda-12.4-x64.zip",
    "cudart-llama-bin-win-cuda-13.5-x64.zip",
    f"llama-{TAG}-ui.tar.gz",
]
ASSETS = [{"name": n, "browser_download_url": f"https://dl.test/{n}"} for n in NAMES]


def pick(backend, system="linux", machine="x86_64"):
    return li.select_asset(ASSETS, backend, system, machine)["name"]


def test_asset_selection():
    assert pick("vulkan") == f"llama-{TAG}-bin-ubuntu-vulkan-x64.tar.gz"
    assert pick("cpu") == f"llama-{TAG}-bin-ubuntu-x64.tar.gz"
    assert pick("rocm") == f"llama-{TAG}-bin-ubuntu-rocm-10.0-x64.tar.gz"
    assert pick("cuda") == f"llama-{TAG}-bin-ubuntu-cuda-13.5-x64.tar.gz"  # newest toolkit
    assert pick("vulkan", machine="aarch64") == f"llama-{TAG}-bin-ubuntu-vulkan-arm64.tar.gz"
    assert pick("cpu", machine="aarch64") == f"llama-{TAG}-bin-ubuntu-arm64.tar.gz"
    assert pick("cpu", "darwin", "arm64") == f"llama-{TAG}-bin-macos-arm64.tar.gz"
    assert pick("vulkan", "darwin", "x86_64") == f"llama-{TAG}-bin-macos-x64.tar.gz"


def test_asset_selection_windows():
    assert pick("vulkan", "win32", "AMD64") == f"llama-{TAG}-bin-win-vulkan-x64.zip"
    assert pick("cpu", "win32", "AMD64") == f"llama-{TAG}-bin-win-cpu-x64.zip"
    assert pick("cpu", "win32", "ARM64") == f"llama-{TAG}-bin-win-cpu-arm64.zip"
    assert pick("cuda", "win32", "AMD64") == f"llama-{TAG}-bin-win-cuda-13.5-x64.zip"
    assert pick("rocm", "win32", "AMD64") == f"llama-{TAG}-bin-win-rocm-10.0-x64.zip"


def test_select_cudart_matches_toolkit_version():
    for ver in ("12.4", "13.5"):
        chosen = f"llama-{TAG}-bin-win-cuda-{ver}-x64.zip"
        assert (
            li.select_cudart(ASSETS, chosen)["name"] == f"cudart-llama-bin-win-cuda-{ver}-x64.zip"
        )
    assert li.select_cudart(ASSETS, f"llama-{TAG}-bin-win-vulkan-x64.zip") is None
    assert li.select_cudart(ASSETS[:5], f"llama-{TAG}-bin-win-cuda-13.5-x64.zip") is None


def test_build_from_source_refused_on_windows(monkeypatch):
    monkeypatch.setattr(li.sys, "platform", "win32")
    with pytest.raises(li.InstallError, match="isn't supported on Windows"):
        li.build_from_source(Path("x"), "cpu")


def test_asset_selection_errors():
    with pytest.raises(li.InstallError, match="no rocm build"):
        li.select_asset(ASSETS[:5], "rocm", "linux", "x86_64")
    with pytest.raises(li.InstallError, match="architecture"):
        pick("cpu", machine="riscv64")
    with pytest.raises(li.InstallError, match="--from-source"):
        pick("cpu", "freebsd14")


def test_detect_backend(monkeypatch):
    monkeypatch.setattr(li.shutil, "which", lambda n: "/usr/bin/vulkaninfo")
    assert li.detect_backend("linux") == "vulkan"
    monkeypatch.setattr(li.shutil, "which", lambda n: None)
    monkeypatch.setattr(li.ctypes.util, "find_library", lambda n: "libvulkan.so.1")
    assert li.detect_backend("linux") == "vulkan"
    monkeypatch.setattr(li.ctypes.util, "find_library", lambda n: None)
    assert li.detect_backend("linux") == "cpu"
    assert li.detect_backend("darwin") == "cpu"


def make_targz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def fake_github(archive: bytes, releases=None):
    asset = f"llama-{TAG}-bin-ubuntu-x64.tar.gz"
    rels = releases or [
        {"tag_name": "v1", "draft": False, "assets": [{"name": "nightly-tag.txt"}]},
        {"tag_name": TAG, "draft": False, "assets": ASSETS},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/releases"):
            return httpx.Response(200, json=rels)
        if request.url.path.endswith(asset):
            return httpx.Response(
                200, content=archive, headers={"content-length": str(len(archive))}
            )
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_install_prebuilt_downloads_extracts_and_flattens(tmp_path):
    archive = make_targz(
        {f"llama-{TAG}/llama-server": b"#!/bin/sh\n", f"llama-{TAG}/libggml.so": b"lib"}
    )
    prefix = tmp_path / "opt" / "llama"
    with fake_github(archive) as client:
        binary = li.install_prebuilt(prefix, "cpu", client=client, system="linux", machine="x86_64")
    assert binary == prefix / "llama-server" and binary.read_text() == "#!/bin/sh\n"
    assert (prefix / "libggml.so").read_bytes() == b"lib"
    assert [p.name for p in prefix.parent.iterdir()] == ["llama"]  # temp dir cleaned up


def test_install_replaces_an_older_install(tmp_path):
    prefix = tmp_path / "llama"
    prefix.mkdir()
    (prefix / "llama-server").write_text("old")
    with fake_github(make_targz({"d/llama-server": b"new"})) as client:
        li.install_prebuilt(prefix, "cpu", client=client, system="linux", machine="x86_64")
    assert (prefix / "llama-server").read_text() == "new"


def test_download_failure_is_a_clean_error(tmp_path):
    rels = [{"tag_name": TAG, "draft": False, "assets": ASSETS}]
    # asset URL answers 200 with an empty body: not a tarball
    with fake_github(b"", rels) as client, pytest.raises(li.InstallError, match="could not unpack"):
        li.install_prebuilt(tmp_path / "p", "cpu", client=client, system="linux", machine="x86_64")
    broken = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    with broken as c, pytest.raises(li.InstallError, match="could not list"):
        li.install_prebuilt(tmp_path / "p", "cpu", client=c, system="linux", machine="x86_64")


def test_release_without_a_matching_build_is_skipped():
    rels = [
        {"tag_name": "b2", "draft": False, "assets": ASSETS[:1]},
        {"tag_name": "b1", "draft": False, "assets": ASSETS},
    ]
    with fake_github(b"", rels) as client:
        tag, asset = li.find_release(client, "cpu", "linux", "x86_64")
    assert tag == "b1" and asset["name"].endswith("ubuntu-x64.tar.gz")


def test_zip_extraction_and_traversal_guard(tmp_path):
    z = tmp_path / "a.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("d/llama-server", "x")
    li.extract(z, tmp_path / "ok")
    assert (tmp_path / "ok" / "d" / "llama-server").is_file()
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as f:
        f.writestr("../escape", "x")
    with pytest.raises(li.InstallError, match="unsafe"):
        li.extract(evil, tmp_path / "out")
    assert not (tmp_path / "escape").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell fake")
def test_verify_runs_version(tmp_path):
    exe = tmp_path / "llama-server"
    exe.write_text("#!/bin/sh\necho 'version: 9999 (abc)' >&2\n")
    exe.chmod(0o755)
    assert li.verify(exe) == "version: 9999 (abc)"
    exe.write_text("#!/bin/sh\necho boom >&2\nexit 3\n")
    with pytest.raises(li.InstallError, match="failed"):
        li.verify(exe)
    with pytest.raises(li.InstallError, match="does not run"):
        li.verify(tmp_path / "missing")


def test_missing_build_tools_are_named():
    have = {"git": "/usr/bin/git", "c++": "/usr/bin/c++"}
    assert li.missing_build_tools("vulkan", have.get) == [
        "cmake",
        "glslc (the Vulkan shader compiler, package shaderc)",
    ]
    assert li.missing_build_tools("cpu", have.get) == ["cmake"]
    assert "nvcc (CUDA toolkit)" in li.missing_build_tools("cuda", have.get)
    assert "hipcc (ROCm HIP toolchain)" in li.missing_build_tools("rocm", have.get)


def test_from_source_reports_missing_tools_and_runs_nothing(tmp_path):
    ran = []
    with pytest.raises(li.InstallError, match=r"missing: git, cmake, .*, glslc"):
        li.build_from_source(
            tmp_path / "p",
            "vulkan",
            run=lambda *a, **k: ran.append(a),
            which=lambda n: None,
            system="linux",
        )
    assert not ran


def test_from_source_spirv_workaround(tmp_path, monkeypatch):
    monkeypatch.setattr(li, "SOURCE_DIR", str(tmp_path / "src" / "llama.cpp"))
    monkeypatch.setattr(li, "SPIRV_SRC", str(tmp_path / "src" / "spirv"))
    monkeypatch.setattr(li, "SPIRV_PREFIX", str(tmp_path / "opt" / "spirv"))
    calls: list[list[str]] = []

    def run(argv, **kw):
        calls.append(argv)
        if argv[0] == "git" and argv[1] == "clone":
            Path(argv[-1], ".git").mkdir(parents=True)
        out = ""
        rc = 0
        if (
            argv[0] == "cmake"
            and "-DGGML_VULKAN=ON" in argv
            and not any(a.startswith("-DCMAKE_PREFIX_PATH") for a in argv)
        ):
            rc, out = 1, "Could NOT find SPIRV-Headers"
        if argv[:2] == ["cmake", "--build"]:
            b = Path(tmp_path / "src" / "llama.cpp" / "build" / "bin")
            b.mkdir(parents=True)
            (b / "llama-server").write_text("bin")
            (b / "libggml.so").write_text("lib")
        return subprocess.CompletedProcess(argv, rc, out, "")

    binary = li.build_from_source(
        tmp_path / "prefix", "vulkan", run=run, which=lambda n: "/x/" + n, system="linux"
    )
    assert binary == tmp_path / "prefix" / "llama-server"
    assert (tmp_path / "prefix" / "libggml.so").read_text() == "lib"
    configures = [c for c in calls if c[0] == "cmake" and "-B" in c and "-DGGML_VULKAN=ON" in c]
    assert (
        len(configures) == 2
        and f"-DCMAKE_PREFIX_PATH={tmp_path / 'opt' / 'spirv'}" in configures[1]
    )
    assert any(c[:2] == ["cmake", "--install"] for c in calls)
    assert calls[0][:2] == ["git", "clone"]


def test_set_server_binary():
    assert li.set_server_binary("", "/x/ls") == '[embed.server]\nbinary = "/x/ls"\n'
    assert li.set_server_binary("a = 1\n", "/x") == 'a = 1\n\n[embed.server]\nbinary = "/x"\n'
    src = '[embed]\nm = 1\n[embed.server]\nport = 1\nbinary = "old"\n[other]\nbinary = "keep"\n'
    out = li.set_server_binary(src, "/n")
    assert 'binary = "/n"' in out and 'binary = "old"' not in out and 'binary = "keep"' in out
    out = li.set_server_binary("[embed.server]\nport = 1\n", "/n")
    assert out == '[embed.server]\nbinary = "/n"\nport = 1\n'


def test_set_server_binary_windows_path_round_trips():
    path = "C:\\Users\\me\\llama.cpp\\llama-server.exe"
    for src in ("", "[embed.server]\nport = 1\n", '[embed.server]\nbinary = "old"\n'):
        out = tomllib.loads(li.set_server_binary(src, path))
        assert out["embed"]["server"]["binary"] == path


def test_report_binary_prints_or_writes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(li.shutil, "which", lambda n: None)
    monkeypatch.setattr(li, "default_prefix", lambda: tmp_path / "default")
    cfg = tmp_path / "cfg" / "config.toml"
    exe = paths.exe_name("llama-server")
    other = tmp_path / "other" / exe
    other.parent.mkdir()
    other.write_text("")
    li.report_binary(other, write_config=False, cfg_path=cfg)
    out = capsys.readouterr().out
    line = f"binary = {json.dumps(str(other))}"  # a Windows path needs its backslashes escaped
    assert line in out and not cfg.exists()
    li.report_binary(other, write_config=True, cfg_path=cfg)
    assert line in cfg.read_text()
    default = tmp_path / "default" / exe
    default.parent.mkdir()
    default.write_text("")
    li.report_binary(default, write_config=False, cfg_path=cfg)
    assert "no config change needed" in capsys.readouterr().out
