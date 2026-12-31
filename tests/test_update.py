import argparse
import hashlib
import io
import subprocess
import sys
import tarfile
import types
import zipfile
from pathlib import Path

import httpx
import pytest

from coderag import update
from coderag.service import systemd

API = "https://api.github.com/repos/krakerz/CodeRAG"
TARBALL = "coderag-0.2.0-linux-x86_64.tar.gz"


def make_tarball(tmp_path: Path, marker: str = "new") -> bytes:
    src = tmp_path / "src" / "coderag-0.2.0-linux-x86_64" / "coderag"
    (src / "_internal").mkdir(parents=True)
    (src / "coderag").write_text(marker)
    (src / "_internal" / "lib.so").write_text(marker)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        tf.add(src.parent, arcname="coderag-0.2.0-linux-x86_64")
    return buf.getvalue()


def release_json(tag="v0.2.0", draft=False, prerelease=False, asset_ids=(1, 2)):
    names = [TARBALL, TARBALL + ".sha256"]
    return {
        "tag_name": tag,
        "draft": draft,
        "prerelease": prerelease,
        "assets": [
            {"name": n, "url": f"{API}/releases/assets/{i}"}
            for n, i in zip(names, asset_ids, strict=True)
        ],
    }


def server(tarball: bytes, checksum: str | None = None, releases=None):
    digest = checksum or hashlib.sha256(tarball).hexdigest()
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        path = req.url.path
        if path.endswith("/releases"):
            return httpx.Response(200, json=releases or [release_json()])
        if path.endswith("/assets/1"):
            return httpx.Response(200, content=tarball)
        if path.endswith("/assets/2"):
            return httpx.Response(200, text=f"{digest}  {TARBALL}\n")
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    r = tmp_path / "opt" / "coderag"
    r.mkdir(parents=True)
    (r / "coderag").write_text("old")
    monkeypatch.setattr(update, "verify_binary", lambda binary, version: None)
    monkeypatch.setattr(
        update.service, "backend", lambda: types.SimpleNamespace(restart_running=lambda: [])
    )
    return r


def get_release(client) -> update.Release:
    rel = update.fetch_latest(client, None)
    assert rel is not None
    return rel


def test_version_compare_is_numeric():
    assert update.parse_version("0.10.0") > update.parse_version("0.9.9")
    assert update.parse_version("v1.2.3") == update.parse_version("1.2.3")
    assert update.parse_version("1.2.3-rc1") < update.parse_version("1.2.3")
    assert update.parse_version("1.2.3+build5") == update.parse_version("1.2.3")
    with pytest.raises(update.UpdateError):
        update.parse_version("latest")


def test_select_release_skips_drafts_and_prereleases():
    rels = [
        release_json("v0.4.0", draft=True),
        release_json("v0.3.0", prerelease=True),
        release_json("v0.2.0"),
        release_json("v0.1.0"),
        {"tag_name": "nightly"},
    ]
    got = update.select_release(rels)
    assert got is not None and got.version == "0.2.0"
    assert update.select_release([release_json("v1.0.0", draft=True)]) is None
    assert update.select_release([]) is None


def test_fetch_latest_errors_hint_at_token(tmp_path):
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    with pytest.raises(update.UpdateError, match="GITHUB_TOKEN"):
        update.fetch_latest(client, None)
    with pytest.raises(update.UpdateError, match="token can't read"):
        update.fetch_latest(client, "t")


def test_token_lookup_order(monkeypatch):
    monkeypatch.setattr(update, "_gh_token", lambda: "from-gh")
    assert update.find_token({"GITHUB_TOKEN": "a", "GH_TOKEN": "b"}) == "a"
    assert update.find_token({"GH_TOKEN": "b"}) == "b"
    assert update.find_token({}) == "from-gh"
    monkeypatch.setattr(update, "_gh_token", lambda: None)
    assert update.find_token({}) is None


def test_gh_token_missing_gh(monkeypatch):
    monkeypatch.setattr(update.shutil, "which", lambda name: None)
    assert update._gh_token() is None


def test_detect_install(tmp_path):
    root = tmp_path / "opt" / "coderag"
    root.mkdir(parents=True)
    got = update.detect_install(frozen=True, executable=root / "coderag", default_root=root)
    assert got.kind == "archive" and got.root == root.resolve()
    other = tmp_path / "elsewhere"
    other.mkdir()
    got = update.detect_install(frozen=True, executable=other / "coderag", default_root=root)
    assert got.kind == "frozen-other"
    if sys.platform != "win32":  # symlinks need extra rights there
        link = tmp_path / "link"
        link.symlink_to(root)
        got = update.detect_install(frozen=True, executable=link / "coderag", default_root=link)
        assert got.kind == "archive" and got.root == root.resolve()
    uv = "/home/x/.local/share/uv/tools/coderag"
    assert update.detect_install(frozen=False, prefix=uv).kind == "uv-tool"
    assert update.detect_install(frozen=False, prefix="/work/CodeRAG/.venv").kind == "source"
    assert "uv tool upgrade coderag" in update.advice(update.Install("uv-tool"))
    assert "git pull" in update.advice(update.Install("source"))


def test_parse_checksum():
    h = "a" * 64
    assert update.parse_checksum(f"{h}  {TARBALL}\n", TARBALL) == h
    assert update.parse_checksum(f"{h}\n", TARBALL) == h
    with pytest.raises(update.UpdateError):
        update.parse_checksum(f"{h}  other.tar.gz\n", TARBALL)
    with pytest.raises(update.UpdateError):
        update.parse_checksum("not a hash", TARBALL)


def test_apply_update_replaces_install(tmp_path, root):
    client, seen = server(make_tarball(tmp_path))
    update.apply_update(get_release(client), root, client, "tok", machine="x86_64", system="linux")
    assert (root / "coderag").read_text() == "new"
    assert (root / "_internal" / "lib.so").read_text() == "new"
    assert not root.with_name("coderag.old").exists()
    assert not list(root.parent.glob(".coderag-update-*"))
    asset_reqs = [r for r in seen if "/assets/" in r.url.path]
    assert all(r.headers["accept"] == "application/octet-stream" for r in asset_reqs)
    assert all(r.headers["authorization"] == "Bearer tok" for r in asset_reqs)


def test_checksum_mismatch_changes_nothing(tmp_path, root):
    client, _ = server(make_tarball(tmp_path), checksum="0" * 64)
    with pytest.raises(update.UpdateError, match="checksum mismatch"):
        update.apply_update(
            get_release(client), root, client, None, machine="x86_64", system="linux"
        )
    assert (root / "coderag").read_text() == "old"
    assert not root.with_name("coderag.old").exists()
    assert not list(root.parent.glob(".coderag-update-*"))


def test_failed_version_check_changes_nothing(tmp_path, root, monkeypatch):
    def bad(binary, version):
        raise update.UpdateError("the new build doesn't start")

    monkeypatch.setattr(update, "verify_binary", bad)
    client, _ = server(make_tarball(tmp_path))
    with pytest.raises(update.UpdateError, match="doesn't start"):
        update.apply_update(
            get_release(client), root, client, None, machine="x86_64", system="linux"
        )
    assert (root / "coderag").read_text() == "old"


def test_swap_rolls_back_when_second_rename_fails(tmp_path, root, monkeypatch):
    new = tmp_path / "new"
    new.mkdir()
    (new / "coderag").write_text("new")
    real_rename = Path.rename

    def flaky(self, target):
        if self == new:
            raise OSError("disk says no")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", flaky)
    with pytest.raises(OSError, match="disk says no"):
        update.swap_install(new, root)
    assert (root / "coderag").read_text() == "old"
    assert not root.with_name("coderag.old").exists()
    assert new.is_dir()


def test_failed_swap_surfaces_as_update_error(tmp_path, root, monkeypatch):
    def boom(new, dest):
        raise OSError("nope")

    monkeypatch.setattr(update, "swap_install", boom)
    client, _ = server(make_tarball(tmp_path))
    with pytest.raises(update.UpdateError, match="rolled back"):
        update.apply_update(
            get_release(client), root, client, None, machine="x86_64", system="linux"
        )
    assert (root / "coderag").read_text() == "old"


def test_swap_into_missing_root(tmp_path):
    new = tmp_path / "new"
    new.mkdir()
    root = tmp_path / "opt" / "coderag"
    root.parent.mkdir()
    assert update.swap_install(new, root) is None
    assert root.is_dir()


def test_missing_asset_for_platform(tmp_path, root):
    client, _ = server(make_tarball(tmp_path))
    with pytest.raises(update.UpdateError, match="aarch64"):
        update.apply_update(
            get_release(client), root, client, None, machine="aarch64", system="linux"
        )


def test_asset_url_outside_the_repo_is_refused(tmp_path, root):
    client, _ = server(make_tarball(tmp_path))
    rel = get_release(client)
    evil = dict(rel.assets)
    evil[TARBALL] = "https://evil.example/x"
    rel = update.Release(rel.tag, rel.version, rel.key, evil)
    with pytest.raises(update.UpdateError, match="refusing"):
        update.apply_update(rel, root, client, None, machine="x86_64", system="linux")


def test_unsafe_archive_member_is_not_extracted(tmp_path, root):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("../escape.txt")
        info.size = 1
        tf.addfile(info, io.BytesIO(b"x"))
    client, _ = server(buf.getvalue())
    with pytest.raises(update.UpdateError):
        update.apply_update(
            get_release(client), root, client, None, machine="x86_64", system="linux"
        )
    assert not (root.parent / "escape.txt").exists()
    assert (root / "coderag").read_text() == "old"


def test_restart_only_active_units(monkeypatch):
    calls = []

    def fake(*args):
        calls.append(args)
        rc = (
            0
            if args[0] in ("daemon-reload", "restart") or args[-1] == "coderag-watch.service"
            else 3
        )
        return subprocess.CompletedProcess(args, rc, "", "")

    monkeypatch.setattr(systemd.shutil, "which", lambda name: "/usr/bin/systemctl")
    monkeypatch.setattr(systemd, "systemctl", fake)
    assert update.restart_services() == ["coderag-watch.service"]
    assert calls[0] == ("daemon-reload",)
    assert ("restart", "coderag-watch.service") in calls
    assert ("restart", "coderag-embed.service") not in calls


def test_refresh_units_copies_service_files(tmp_path):
    contrib = tmp_path / "contrib"
    contrib.mkdir()
    (contrib / "coderag-embed.service").write_text("[Unit]\nDescription=embed\n")
    (contrib / "coderag-watch.service").write_text("[Unit]\nDescription=watch\n")
    (contrib / "unrelated.txt").write_text("ignore")
    dest = tmp_path / "systemd" / "user"
    copied = update.refresh_units(contrib, dest)
    assert copied == ["coderag-embed.service", "coderag-watch.service"]
    assert (dest / "coderag-embed.service").read_text() == "[Unit]\nDescription=embed\n"
    assert not (dest / "unrelated.txt").exists()


def run_cli(monkeypatch, client, *argv, kind="archive", root=None, version="0.1.0"):
    monkeypatch.setattr(update, "__version__", version)
    monkeypatch.setattr(update, "_client", lambda: httpx.Client(transport=client._transport))
    monkeypatch.setattr(update, "find_token", lambda: None)
    monkeypatch.setattr(update, "detect_install", lambda: update.Install(kind, root))
    p = argparse.ArgumentParser()
    update.add_parser(p.add_subparsers(dest="command"))
    return update.run(p.parse_args(["update", *argv]))


def test_check_exit_codes(tmp_path, monkeypatch, capsys):
    client, _ = server(make_tarball(tmp_path))
    assert run_cli(monkeypatch, client, "--check") == 1
    assert "0.1.0 -> 0.2.0" in capsys.readouterr().out
    assert run_cli(monkeypatch, client, "--check", version="0.2.0") == 0
    assert "up to date" in capsys.readouterr().out
    bad = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert run_cli(monkeypatch, bad, "--check") == 2
    empty = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])))
    assert run_cli(monkeypatch, empty, "--check") == 0
    assert "no published release" in capsys.readouterr().out


def test_update_yes_applies(tmp_path, root, monkeypatch, capsys):
    monkeypatch.setattr(update.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(update.sys, "platform", "linux")  # the fixture archive is the linux one
    client, _ = server(make_tarball(tmp_path))
    assert run_cli(monkeypatch, client, "--yes", root=root) == 0
    assert (root / "coderag").read_text() == "new"
    assert "updated to 0.2.0" in capsys.readouterr().out


def test_update_non_archive_prints_command(tmp_path, monkeypatch, capsys):
    client, _ = server(make_tarball(tmp_path))
    assert run_cli(monkeypatch, client, "--yes", kind="uv-tool") == 0
    assert "uv tool upgrade coderag" in capsys.readouterr().out


def test_update_without_tty_needs_yes(tmp_path, root, monkeypatch, capsys):
    client, _ = server(make_tarball(tmp_path))
    monkeypatch.setattr(update.sys.stdin, "isatty", lambda: False)
    assert run_cli(monkeypatch, client, root=root) == 2
    assert "--yes" in capsys.readouterr().err
    assert (root / "coderag").read_text() == "old"


def test_asset_names_per_system():
    assert update.asset_names("1.0.0", "x86_64", "linux")[0] == "coderag-1.0.0-linux-x86_64.tar.gz"
    assert update.asset_names("1.0.0", "aarch64", "darwin") == (
        "coderag-1.0.0-macos-arm64.tar.gz",
        "coderag-1.0.0-macos-arm64.tar.gz.sha256",
    )
    assert update.asset_names("1.0.0", "AMD64", "win32") == (
        "coderag-1.0.0-windows-x86_64.zip",
        "coderag-1.0.0-windows-x86_64.zip.sha256",
    )
    assert update.asset_names("1.0.0", "ARM64", "win32")[0] == "coderag-1.0.0-windows-arm64.zip"


def test_advice_names_install_ps1_on_windows():
    got = update.advice(update.Install("frozen-other", Path("C:/x")), "win32")
    assert "install.ps1" in got and "install.sh" not in got


WIN = "coderag-0.2.0-windows-x86_64"


def make_zip(entries: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in entries.items():
            z.writestr(name, text)
    return buf.getvalue()


def test_zip_extracts_and_onedir_is_found_for_windows(tmp_path):
    archive = tmp_path / f"{WIN}.zip"
    archive.write_bytes(make_zip({f"{WIN}/coderag/coderag.exe": "x", f"{WIN}/coderag/a.dll": "y"}))
    out = tmp_path / "out"
    out.mkdir()
    update._extract(archive, out)
    assert update.find_onedir(out, "win32") == out / WIN / "coderag"
    with pytest.raises(update.UpdateError):
        update.find_onedir(out, "linux")


def test_unsafe_zip_member_is_refused(tmp_path):
    archive = tmp_path / "bad.zip"
    archive.write_bytes(make_zip({"../escape.txt": "x"}))
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(update.UpdateError, match="unsafe"):
        update._extract(archive, out)
    assert not (tmp_path / "escape.txt").exists()


def swap_fixture(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "prog"
    (root / "_internal").mkdir(parents=True)
    (root / "coderag.exe").write_text("old")
    (root / "_internal" / "a.dll").write_text("old-a")
    new = tmp_path / "new"
    (new / "_internal" / "sub").mkdir(parents=True)
    (new / "coderag.exe").write_text("new")
    (new / "_internal" / "a.dll").write_text("new-a")
    (new / "_internal" / "sub" / "b.dll").write_text("new-b")
    return new, root


def test_swap_files_replaces_every_file(tmp_path):
    new, root = swap_fixture(tmp_path)
    update.swap_files(new, root)
    assert (root / "coderag.exe").read_text() == "new"
    assert (root / "_internal" / "sub" / "b.dll").read_text() == "new-b"
    assert (root / "coderag.exe.coderag-old").read_text() == "old"
    update.cleanup_leftovers(root)
    assert not list(root.rglob("*.coderag-old*"))
    assert (root / "_internal" / "a.dll").read_text() == "new-a"


def test_swap_files_into_missing_root(tmp_path):
    new, _ = swap_fixture(tmp_path)
    update.swap_files(new, tmp_path / "fresh" / "prog")
    assert (tmp_path / "fresh" / "prog" / "_internal" / "sub" / "b.dll").read_text() == "new-b"


def test_swap_files_rolls_back_when_a_replace_fails(tmp_path, monkeypatch):
    new, root = swap_fixture(tmp_path)
    real = update.os.replace
    calls = []

    def flaky(src, dst):
        calls.append(src)
        # 2 originals set aside, then the 1st new file moves in; the 2nd move-in fails
        if len(calls) == 4:
            raise PermissionError("in use")
        real(src, dst)

    monkeypatch.setattr(update.os, "replace", flaky)
    with pytest.raises(update.UpdateError, match="in use"):
        update.swap_files(new, root)
    monkeypatch.setattr(update.os, "replace", real)
    assert (root / "coderag.exe").read_text() == "old"
    assert (root / "_internal" / "a.dll").read_text() == "old-a"
    assert not list(root.rglob("*.coderag-old*"))
    assert not (root / "_internal" / "sub").exists()


def test_cleanup_leftovers_ignores_locked_files(tmp_path, monkeypatch):
    (tmp_path / "x.dll.coderag-old").write_text("1")
    (tmp_path / "x.dll.coderag-old-2").write_text("2")
    (tmp_path / "keep.dll").write_text("3")
    update.cleanup_leftovers(tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["keep.dll"]
    (tmp_path / "y.coderag-old").write_text("1")

    def busy(self, *a, **k):
        raise OSError("busy")

    monkeypatch.setattr(Path, "unlink", busy)
    update.cleanup_leftovers(tmp_path)  # must not raise
    update.cleanup_leftovers(tmp_path / "missing")


def windows_release_client(data: bytes) -> tuple[update.Release, httpx.Client]:
    zname = f"{WIN}.zip"
    digest = hashlib.sha256(data).hexdigest()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/assets/1"):
            return httpx.Response(200, content=data)
        return httpx.Response(200, text=f"{digest}  {zname}\n")

    rel = update.Release(
        "v0.2.0",
        "0.2.0",
        (0, 2, 0, 1),
        {zname: f"{API}/releases/assets/1", zname + ".sha256": f"{API}/releases/assets/2"},
    )
    return rel, httpx.Client(transport=httpx.MockTransport(handler))


def test_apply_update_on_windows_stops_swaps_and_restarts(tmp_path, monkeypatch):
    data = make_zip({f"{WIN}/coderag/coderag.exe": "new", f"{WIN}/coderag/_internal/l.dll": "n"})
    rel, client = windows_release_client(data)
    root = tmp_path / "opt" / "coderag"
    root.mkdir(parents=True)
    (root / "coderag.exe").write_text("old")
    events: list[str] = []
    backend = types.SimpleNamespace(
        stop_running=lambda: events.append("stop") or ["embed", "watch"],
        start=lambda names: events.append(f"start {names}"),
    )
    monkeypatch.setattr(update.service, "backend", lambda: backend)
    monkeypatch.setattr(update, "verify_binary", lambda binary, version: None)
    got = update.apply_update(rel, root, client, None, machine="AMD64", system="win32")
    assert got == ["embed", "watch"]
    assert events == ["stop", "start ('embed', 'watch')"]
    assert (root / "coderag.exe").read_text() == "new"
    assert not list(root.rglob("*.coderag-old*"))


def test_windows_swap_failure_still_restarts_services(tmp_path, monkeypatch):
    rel, client = windows_release_client(make_zip({f"{WIN}/coderag/coderag.exe": "n"}))
    root = tmp_path / "opt" / "coderag"
    root.mkdir(parents=True)
    events: list[str] = []
    backend = types.SimpleNamespace(
        stop_running=lambda: ["embed"], start=lambda names: events.append("start")
    )
    monkeypatch.setattr(update.service, "backend", lambda: backend)
    monkeypatch.setattr(update, "verify_binary", lambda binary, version: None)

    def boom(new, dest):
        raise update.UpdateError("in use")

    monkeypatch.setattr(update, "swap_files", boom)
    with pytest.raises(update.UpdateError, match="in use"):
        update.apply_update(rel, root, client, None, machine="AMD64", system="win32")
    assert events == ["start"]


# --- stale MCP servers after a swap


# The stale-process scan reads Linux /proc; the fake proc tree needs POSIX symlinks.
linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc scan")


def fake_proc(tmp_path: Path, entries: dict[int, tuple[str | None, list[str], int, str]]) -> Path:
    """entries: pid -> (exe link target, argv, ppid, own comm)."""
    proc = tmp_path / "proc"
    for pid, (exe, argv, ppid, comm) in entries.items():
        d = proc / str(pid)
        d.mkdir(parents=True)
        if exe is not None:
            (d / "exe").symlink_to(exe)
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        (d / "status").write_text(f"Name:\tx\nPPid:\t{ppid}\n")
        (d / "comm").write_text(comm + "\n")
    (proc / "self").mkdir()  # non-numeric entries are skipped
    return proc


@linux_only
def test_find_stale_mcp_lists_replaced_mcp_processes(tmp_path):
    root = tmp_path / "opt" / "coderag"
    old = f"{root}.old/coderag"
    proc = fake_proc(
        tmp_path,
        {
            10: (None, ["claude"], 1, "claude"),
            11: (f"{old} (deleted)", ["coderag", "mcp"], 10, "coderag"),
            12: (f"{root}/coderag (deleted)", ["coderag", "mcp", "--http"], 10, "coderag"),
            13: (f"{root}/coderag", ["coderag", "mcp"], 10, "coderag"),  # current build
            14: (f"{old} (deleted)", ["coderag", "watch"], 10, "coderag"),  # not mcp
            15: ("/usr/bin/python3 (deleted)", ["coderag", "mcp"], 10, "py"),  # elsewhere
            16: (None, ["coderag", "mcp"], 10, "coderag"),  # unreadable exe
        },
    )
    assert update.find_stale_mcp(root, proc) == [(11, "claude"), (12, "claude")]
    assert update.find_stale_mcp(root, tmp_path / "nope") == []


@linux_only
def test_reconnect_notice_per_platform(tmp_path):
    root = tmp_path / "opt" / "coderag"
    proc = fake_proc(tmp_path, {7: (f"{root}.old/coderag (deleted)", ["c", "mcp"], 1, "c")})
    linux = "\n".join(update.reconnect_notice(root, "linux", proc))
    assert "reconnect" in linux and "pid 7 (started by ?)" in linux
    mac = "\n".join(update.reconnect_notice(root, "darwin", proc))
    assert "reconnect" in mac and "pid" not in mac


@linux_only
def test_update_prints_reconnect_notice(tmp_path, root, monkeypatch, capsys):
    monkeypatch.setattr(update.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(update.sys, "platform", "linux")
    proc = fake_proc(tmp_path, {5: (f"{root}.old/coderag (deleted)", ["c", "mcp"], 1, "c")})
    real = update.find_stale_mcp
    monkeypatch.setattr(update, "find_stale_mcp", lambda r, p: real(r, proc))
    client, _ = server(make_tarball(tmp_path))
    assert run_cli(monkeypatch, client, "--yes", root=root) == 0
    out = capsys.readouterr().out
    assert "updated to 0.2.0" in out and "reconnect" in out and "pid 5" in out
