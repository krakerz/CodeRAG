import sys

from coderag import cli, paths


def test_redirects_to_a_log_when_there_is_no_console(monkeypatch, tmp_path):
    logs = tmp_path / "logs"
    monkeypatch.setattr(paths, "log_dir", lambda *a, **k: logs)
    monkeypatch.setattr(sys, "stdout", None)
    cli._redirect_windowless(["--flag", "watch"])
    try:
        print("hello")
        sys.stderr.flush()
        assert sys.stderr is sys.stdout
        assert (logs / "watch.log").read_text(encoding="utf-8") == "hello\n"
    finally:
        sys.stdout.close()


def test_rolls_a_big_log(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "log_dir", lambda *a, **k: tmp_path)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(cli, "_LOG_ROLL_BYTES", 5)
    (tmp_path / "coderag.log").write_text("0123456789")
    cli._redirect_windowless([])
    try:
        assert (tmp_path / "coderag.log.1").read_text() == "0123456789"
        assert (tmp_path / "coderag.log").read_text() == ""
    finally:
        sys.stdout.close()


def test_untouched_with_a_console(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "log_dir", lambda *a, **k: tmp_path / "nope")
    before = sys.stdout
    cli._redirect_windowless(["watch"])
    assert sys.stdout is before and not (tmp_path / "nope").exists()
