import argparse
import subprocess
from pathlib import Path

import pytest

from coderag import service
from coderag.service import systemd

CONTRIB = Path(__file__).resolve().parent.parent / "contrib"


def cp(args, rc=0, err=""):
    return subprocess.CompletedProcess(args, rc, "", err)


class Recorder:
    def __init__(self, active=(), fail=()):
        self.calls: list[tuple[str, ...]] = []
        self.active = set(active)
        self.fail = set(fail)

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] in self.fail:
            return cp(args, 1, "boom")
        if args[0] == "is-active":
            return cp(args, 0 if args[-1] in self.active else 3)
        return cp(args)


def test_unit_constants_equal_contrib_files():
    assert (CONTRIB / "coderag-embed.service").read_text() == systemd.EMBED_UNIT
    assert (CONTRIB / "coderag-watch.service").read_text() == systemd.WATCH_UNIT


def test_install_writes_units_and_enables(tmp_path):
    rec = Recorder()
    systemd.SystemdBackend(rec, tmp_path).install()
    assert (tmp_path / "coderag-embed.service").read_text() == systemd.EMBED_UNIT
    assert (tmp_path / "coderag-watch.service").read_text() == systemd.WATCH_UNIT
    assert rec.calls == [
        ("daemon-reload",),
        ("enable", "--now", "coderag-embed.service"),
        ("enable", "--now", "coderag-watch.service"),
    ]


def test_install_surfaces_systemctl_failure(tmp_path):
    with pytest.raises(service.ServiceError, match="boom"):
        systemd.SystemdBackend(Recorder(fail={"enable"}), tmp_path).install()


def test_uninstall_disables_removes_and_reloads(tmp_path):
    be = systemd.SystemdBackend(Recorder(), tmp_path)
    be.install()
    rec = Recorder(fail={"disable"})  # a unit that was never enabled must not stop the removal
    systemd.SystemdBackend(rec, tmp_path).uninstall()
    assert not list(tmp_path.iterdir())
    assert rec.calls == [
        ("disable", "--now", "coderag-embed.service"),
        ("disable", "--now", "coderag-watch.service"),
        ("daemon-reload",),
    ]


def test_status_reports_installed_and_running(tmp_path):
    (tmp_path / "coderag-watch.service").write_text("x")
    rec = Recorder(active={"coderag-watch.service"})
    states = systemd.SystemdBackend(rec, tmp_path).status()
    assert states == [
        service.ServiceState("embed", False, False),
        service.ServiceState("watch", True, True),
    ]


def test_start_stop_and_stop_running(tmp_path):
    rec = Recorder(active={"coderag-embed.service"})
    be = systemd.SystemdBackend(rec, tmp_path)
    be.start(("watch",))
    be.stop(("embed",))
    assert rec.calls == [("start", "coderag-watch.service"), ("stop", "coderag-embed.service")]
    rec.calls.clear()
    assert be.stop_running() == ["embed"]
    assert ("stop", "coderag-watch.service") not in rec.calls


def test_backend_dispatch():
    assert isinstance(service.backend("linux"), systemd.SystemdBackend)
    with pytest.raises(service.ServiceError, match="not supported"):
        service.backend("plan9")


def parse(*argv):
    p = argparse.ArgumentParser()
    service.add_parser(p.add_subparsers(dest="command"))
    return p.parse_args(["service", *argv])


def test_cli_status_and_errors(monkeypatch, capsys):
    be = systemd.SystemdBackend(
        Recorder(active={"coderag-embed.service"}), Path("/nonexistent-unit-dir")
    )
    monkeypatch.setattr(service, "backend", lambda: be)
    assert service.run(parse("status")) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["embed", "not-installed", "running"]
    assert out[1].split() == ["watch", "not-installed", "stopped"]
    assert service.run(parse("start", "bogus")) == 2
    assert "coderag service: unknown service" in capsys.readouterr().err


def test_cli_restart_is_stop_then_start(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(service, "backend", lambda: systemd.SystemdBackend(rec))
    assert service.run(parse("restart", "embed")) == 0
    assert rec.calls == [("stop", "coderag-embed.service"), ("start", "coderag-embed.service")]
