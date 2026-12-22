import plistlib
import subprocess

import pytest

from coderag import service
from coderag.service import launchd

ARGV = ["/Users/x/.local/bin/coderag"]


def cp(args, rc=0, out="", err=""):
    return subprocess.CompletedProcess(args, rc, out, err)


class Recorder:
    def __init__(self, running=(), loaded=None, fail=()):
        self.calls: list[tuple[str, ...]] = []
        self.running = set(running)
        self.loaded = set(running) if loaded is None else set(loaded)
        self.fail = set(fail)

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] in self.fail:
            return cp(args, 1, err="boom")
        if args[0] == "print":
            label = args[1].rsplit("/", 1)[1]
            if label in self.running:
                return cp(args, out="state = running")
            return cp(args, 0 if label in self.loaded else 113, out="state = waiting")
        return cp(args)


def backend(tmp_path, rec):
    return launchd.LaunchdBackend(
        rec, agents=tmp_path / "agents", argv=ARGV, log_dir=tmp_path / "logs", uid=501
    )


def test_render_plist_embed(tmp_path):
    d = plistlib.loads(launchd.render_plist("embed", ARGV, tmp_path))
    assert d["Label"] == "rie_zel.coderag.embed"
    assert d["ProgramArguments"] == [*ARGV, "embed-server"]
    assert d["RunAtLoad"] is True
    assert d["KeepAlive"] == {"SuccessfulExit": False}
    assert d["ThrottleInterval"] == 5
    assert d["ProcessType"] == "Background"
    assert d["StandardOutPath"] == d["StandardErrorPath"] == str(tmp_path / "embed.log")
    assert d["EnvironmentVariables"]["PATH"].endswith(
        ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    )
    assert "Nice" not in d


def test_render_plist_watch_is_low_priority(tmp_path):
    d = plistlib.loads(launchd.render_plist("watch", ARGV, tmp_path))
    assert d["ProgramArguments"][-1] == "watch"
    assert d["LowPriorityIO"] is True
    assert d["Nice"] == 10


def test_install_writes_plists_and_bootstraps(tmp_path):
    rec = Recorder()
    backend(tmp_path, rec).install()
    plist = tmp_path / "agents" / "rie_zel.coderag.embed.plist"
    assert plistlib.loads(plist.read_bytes())["Label"] == "rie_zel.coderag.embed"
    assert rec.calls == [
        ("bootout", "gui/501/rie_zel.coderag.embed"),
        ("bootstrap", "gui/501", str(plist)),
        ("bootout", "gui/501/rie_zel.coderag.watch"),
        ("bootstrap", "gui/501", str(tmp_path / "agents" / "rie_zel.coderag.watch.plist")),
    ]


def test_install_surfaces_launchctl_failure(tmp_path):
    with pytest.raises(service.ServiceError, match="bootstrap.*boom"):
        backend(tmp_path, Recorder(fail={"bootstrap"})).install()


def test_uninstall_boots_out_and_removes(tmp_path):
    be = backend(tmp_path, Recorder())
    be.install()
    rec = Recorder()
    backend(tmp_path, rec).uninstall()
    assert [c[0] for c in rec.calls] == ["bootout", "bootout"]
    assert list((tmp_path / "agents").iterdir()) == []


def test_status(tmp_path):
    be = backend(tmp_path, Recorder(running={"rie_zel.coderag.embed"}))
    be.install()
    states = backend(tmp_path, Recorder(running={"rie_zel.coderag.embed"})).status()
    assert [(s.name, s.installed, s.running) for s in states] == [
        ("embed", True, True),
        ("watch", True, False),
    ]


def test_start_kickstarts_a_loaded_agent_and_bootstraps_an_unloaded_one(tmp_path):
    backend(tmp_path, Recorder()).install()
    rec = Recorder(loaded={"rie_zel.coderag.embed"})
    backend(tmp_path, rec).start(("embed", "watch"))
    assert [c[0] for c in rec.calls] == ["print", "kickstart", "print", "bootstrap", "kickstart"]


def test_start_not_installed(tmp_path):
    with pytest.raises(service.ServiceError, match="isn't installed"):
        backend(tmp_path, Recorder()).start(("embed",))


def test_stop_unloads(tmp_path):
    rec = Recorder()
    backend(tmp_path, rec).stop(("watch",))
    assert rec.calls == [("bootout", "gui/501/rie_zel.coderag.watch")]


def test_stop_running_and_restart_running(tmp_path):
    backend(tmp_path, Recorder()).install()
    rec = Recorder(running={"rie_zel.coderag.watch"})
    assert backend(tmp_path, rec).stop_running() == ["watch"]
    assert ("bootout", "gui/501/rie_zel.coderag.watch") in rec.calls
    rec = Recorder(running={"rie_zel.coderag.embed"})
    assert backend(tmp_path, rec).restart_running() == ["embed"]
    assert [c[0] for c in rec.calls][-2:] == ["bootout", "bootstrap"]


def test_backend_dispatch():
    assert isinstance(service.backend("darwin"), launchd.LaunchdBackend)
