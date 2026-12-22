import argparse
import json
import threading

import httpx
import pytest

from coderag import updatecheck as uc
from coderag.config import Config, ConfigError, parse_config
from coderag.update import Release, UpdateError

DAY = 24 * 3600


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("CODERAG_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(uc, "__version__", "0.8.0")
    monkeypatch.setattr(uc, "_how_to_update", lambda: "`coderag update`")

    def no_network(*a, **k):
        raise AssertionError("network")

    monkeypatch.setattr(uc, "fetch_latest", no_network)
    monkeypatch.setattr(uc, "find_token", lambda: None)


@pytest.fixture
def conf(tmp_path) -> Config:
    return Config(data_dir=tmp_path / "data")


def seed(conf, **kw):
    uc.save_cache(conf.data_dir, kw)


def fake_release(version="0.9.0"):
    return Release(f"v{version}", version, (0, 9, 0, 1), {})


def test_config_update_section():
    c = parse_config({"update": {"check": "weekly", "notify": "desktop"}})
    assert (c.update.check, c.update.notify) == ("weekly", "desktop")
    assert parse_config({}).update.check == "daily"
    for bad in ({"check": "hourly"}, {"notify": "x"}, {"nope": 1}):
        with pytest.raises(ConfigError):
            parse_config({"update": bad})
    with pytest.raises(ConfigError):
        parse_config({"update": "daily"})


def test_check_now_writes_cache_and_keeps_last_notified(conf, monkeypatch):
    seed(conf, last_notified={"0.9.0": "2026-01-01"})
    monkeypatch.setattr(uc, "fetch_latest", lambda client, token: fake_release())
    assert uc.check_now(conf, now=1000.0)
    cache = uc.load_cache(conf.data_dir)
    assert cache["latest"] == "0.9.0" and cache["checked_at"] == 1000.0
    assert cache["current"] == "0.8.0" and cache["last_notified"] == {"0.9.0": "2026-01-01"}


@pytest.mark.parametrize("exc", [UpdateError("HTTP 403"), httpx.ConnectError("down"), OSError("x")])
def test_check_now_error_keeps_latest(conf, monkeypatch, exc):
    seed(conf, latest="0.8.5", checked_at=5.0)

    def boom(client, token):
        raise exc

    monkeypatch.setattr(uc, "fetch_latest", boom)
    assert not uc.check_now(conf, now=1000.0)
    cache = uc.load_cache(conf.data_dir)
    assert cache["latest"] == "0.8.5" and cache["checked_at"] == 5.0
    assert cache["attempted_at"] == 1000.0


def test_staleness(conf):
    assert uc.is_stale(conf, {}, now=100.0)
    assert not uc.is_stale(conf, {"checked_at": 100.0}, now=100.0 + DAY - 1)
    assert uc.is_stale(conf, {"checked_at": 100.0}, now=100.0 + DAY)
    conf.update.check = "weekly"
    assert not uc.is_stale(conf, {"checked_at": 100.0}, now=100.0 + 6 * DAY)
    assert uc.is_stale(conf, {"checked_at": 100.0}, now=100.0 + 7 * DAY)
    # a recent failed attempt backs off
    assert not uc.is_stale(conf, {"attempted_at": 100.0}, now=200.0)
    assert uc.is_stale(conf, {"attempted_at": 100.0}, now=100.0 + uc.RETRY_AFTER)


def test_disabled(conf, monkeypatch):
    assert not uc.disabled(conf)
    conf.update.check = "off"
    assert uc.disabled(conf)
    conf.update.check = "daily"
    monkeypatch.setenv("CODERAG_NO_UPDATE_CHECK", "1")
    assert uc.disabled(conf)
    monkeypatch.delenv("CODERAG_NO_UPDATE_CHECK")
    monkeypatch.setenv("CI", "true")
    assert uc.disabled(conf)
    seed(conf, latest="9.0.0")
    assert uc.update_notice(conf) is None


def test_update_notice_text_and_versions(conf):
    assert uc.update_notice(conf) is None
    seed(conf, latest="0.9.0")
    assert uc.update_notice(conf) == ("update available: 0.9.0 (you have 0.8.0) — `coderag update`")
    for latest in ("0.8.0", "0.7.9", "junk"):
        seed(conf, latest=latest)
        assert uc.update_notice(conf) is None
    seed(conf, latest="0.9.0")
    conf.update.notify = "off"
    assert uc.update_notice(conf) is None


def test_cli_notice_once_a_day_per_version(conf):
    seed(conf, latest="0.9.0")
    assert uc.cli_notice(conf, today="2026-12-22")
    assert uc.cli_notice(conf, today="2026-12-22") is None
    assert uc.cli_notice(conf, today="2026-12-23")
    seed(conf, latest="0.9.1", last_notified={"0.9.0": "2026-12-23"})
    assert "0.9.1" in uc.cli_notice(conf, today="2026-12-23")
    conf.update.notify = "desktop"
    assert uc.cli_notice(conf, today="2030-01-01") is None


def test_no_notice_when_current(conf):
    seed(conf, latest="0.8.0")
    assert uc.cli_notice(conf) is None


def test_wants_check_and_notice():
    def ns(cmd, **kw):
        return argparse.Namespace(command=cmd, **kw)

    assert uc.wants_notice(ns("search", json=False))
    assert not uc.wants_notice(ns("search", json=True))
    assert uc.wants_check(ns("status", json=False)) and not uc.wants_notice(
        ns("status", json=False)
    )
    for cmd in ("mcp", "watch", "update", "service"):
        assert not uc.wants_check(ns(cmd))


def test_start_background_needs_tty_and_stale(conf, monkeypatch):
    calls = []
    monkeypatch.setattr(uc, "check_now", lambda cfg, **k: calls.append(k))
    monkeypatch.setattr("sys.stderr.isatty", lambda: False, raising=False)
    assert uc.start_background(conf) is None
    monkeypatch.setattr("sys.stderr.isatty", lambda: True, raising=False)
    bg = uc.start_background(conf)
    bg.join(5)
    assert calls == [{"timeout": uc.CLI_TIMEOUT}]
    seed(conf, checked_at=uc.time.time())
    assert uc.start_background(conf) is None
    conf.update.check = "off"
    assert uc.start_background(conf) is None


def test_watch_thread_starts_and_checks(conf, monkeypatch):
    done = threading.Event()
    monkeypatch.setattr(uc, "check_now", lambda cfg, **k: done.set())
    stop = threading.Event()
    t = uc.start_watch_thread(conf, stop)
    assert t is not None and done.wait(5)
    stop.set()
    t.join(5)
    conf.update.check = "off"
    assert uc.start_watch_thread(conf, stop) is None


def test_desktop_notify_once(conf, monkeypatch):
    sent = []
    monkeypatch.setattr(uc, "desktop_notify", lambda t, b: sent.append(b) or True)
    seed(conf, latest="0.9.0")
    assert not uc.notify_desktop_once(conf)  # notify = cli
    conf.update.notify = "desktop"
    assert uc.notify_desktop_once(conf)
    assert not uc.notify_desktop_once(conf)
    assert len(sent) == 1 and "0.9.0" in sent[0]


def test_desktop_notify_missing_binary(monkeypatch):
    monkeypatch.setattr(uc.shutil, "which", lambda name: None)
    assert uc.desktop_notify("t", "b") is False


def test_desktop_notify_runs_notify_send(monkeypatch):
    monkeypatch.setattr(uc.sys, "platform", "linux")
    monkeypatch.setattr(uc.shutil, "which", lambda name: "/usr/bin/" + name)
    seen = []

    class R:
        returncode = 0

    monkeypatch.setattr(uc.subprocess, "run", lambda cmd, **k: seen.append(cmd) or R())
    assert uc.desktop_notify("t", "b")
    assert seen[0][0] == "notify-send"


def test_cache_corrupt_or_missing(conf):
    assert uc.load_cache(conf.data_dir) == {}
    conf.data_dir.mkdir(parents=True)
    uc.cache_path(conf.data_dir).write_text("[1]")
    assert uc.load_cache(conf.data_dir) == {}
    uc.cache_path(conf.data_dir).write_text("{bad")
    assert uc.load_cache(conf.data_dir) == {}
    assert json.dumps({}) == "{}"


def test_status_header_line(tmp_path, monkeypatch, capsys):
    from coderag.cli import main

    cfg = tmp_path / "c.toml"
    data = tmp_path / "d"
    cfg.write_text(f'data_dir = "{data.as_posix()}"\n')
    monkeypatch.setenv("CODERAG_CONFIG", str(cfg))
    uc.save_cache(data, {"latest": "0.9.0"})
    assert main(["status", "--no-color"]) == 0
    assert capsys.readouterr().out.startswith("update available: 0.9.0 (you have 0.8.0)")
    assert main(["status", "--plain"]) == 0
    assert capsys.readouterr().out.startswith("update available: 0.9.0")
    assert main(["status", "--json"]) == 0
    assert "update available" in json.loads(capsys.readouterr().out)["update_notice"]
    uc.save_cache(data, {"latest": "0.8.0"})
    assert main(["status", "--no-color"]) == 0
    assert "update available" not in capsys.readouterr().out


def test_cli_stderr_notice_gated_on_tty(tmp_path, monkeypatch, capsys):
    from coderag import cli

    cfgf = tmp_path / "c.toml"
    data = tmp_path / "d"
    cfgf.write_text(f'data_dir = "{data.as_posix()}"\n')
    monkeypatch.setenv("CODERAG_CONFIG", str(cfgf))
    monkeypatch.setattr(cli, "_dispatch", lambda args: 0)
    uc.save_cache(data, {"latest": "0.9.0", "checked_at": uc.time.time()})
    monkeypatch.setattr("sys.stderr.isatty", lambda: False, raising=False)
    assert cli.main(["gain"]) == 0
    assert "update available" not in capsys.readouterr().err
    monkeypatch.setattr("sys.stderr.isatty", lambda: True, raising=False)
    assert cli.main(["gain", "--json"]) == 0
    assert "update available" not in capsys.readouterr().err
    assert cli.main(["gain"]) == 0
    assert "update available: 0.9.0" in capsys.readouterr().err
    assert cli.main(["gain"]) == 0  # once a day
    assert "update available" not in capsys.readouterr().err
