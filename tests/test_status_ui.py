from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from coderag.cli import main
from coderag.status_ui import (
    RepoRow,
    StatusReport,
    format_bytes,
    format_relative_time,
    render_status_json,
    render_status_plain,
    render_status_tui,
    should_color,
    sort_repos,
)

_ANSI_RE = re.compile(r"\033\[[0-9;]*m")


def _sample_repos() -> list[RepoRow]:
    return [
        RepoRow(
            repo="alpha-service",
            slug="alpha-service",
            filename="alpha-service.sqlite",
            files=120,
            chunks=1500,
            symbols=420,
            vectors=1500,
            pending=0,
            model="nomic-embed-text-v1.5",
            dim=768,
            last_indexed_at="2026-12-12T00:50:00+00:00",
            size_bytes=4_300_000,
            schema_version=3,
        ),
        RepoRow(
            repo="beta-extremely-long-repository-name-for-truncation-testing",
            slug="beta-extremely-long-repository-name-for-truncation-testing",
            filename="beta-extremely-long-repository-name-for-truncation-testing.sqlite",
            files=60555,
            chunks=8500,
            symbols=1200,
            vectors=6500,
            pending=2000,
            model="nomic-embed-text-v1.5",
            dim=768,
            last_indexed_at="2026-12-10T01:00:00+00:00",
            size_bytes=12_500_000,
            schema_version=3,
        ),
    ]


def _sample_report(repos: list[RepoRow] | None = None) -> StatusReport:
    return StatusReport(
        version="0.6.0",
        data_dir=Path.home() / ".local/share/coderag",
        embed_port=23456,
        backends=[
            ("llama-server", "http://127.0.0.1:23456/v1", "up (active)"),
            ("lmstudio", "http://127.0.0.1:1234/v1", "up"),
            ("ollama", "", "not started yet: run `coderag embed-server`"),
            ("remote", "https://embed.example.com/v1", "unreachable (ConnectError)"),
        ],
        repos=_sample_repos() if repos is None else repos,
    )


def test_empty_state_renders_cleanly():
    report = StatusReport(
        version="0.6.0",
        data_dir=Path("/tmp/coderag-empty"),
        embed_port=None,
        backends=[("llama-server", "", "not started yet: run `coderag embed-server`")],
        repos=[],
    )
    out = render_status_tui(report, color=False, width=90)
    assert "╭─ CodeRAG 0.6.0" in out
    assert "0 repos · 0 files · 0 chunks · 0 symbols" in out
    assert "not chosen yet" in out
    assert "Embed      " not in out
    assert "◌ llama-server" in out
    assert "Indexes (0)" in out
    assert "no indexes" in out


def test_populated_multi_repo_table_and_glyphs():
    now = datetime(2026, 12, 12, 1, 0, 0, tzinfo=UTC)
    out = render_status_tui(_sample_report(), color=False, width=100, now=now)
    assert "2 repos · 60,675 files · 10,000 chunks · 1,620 symbols" in out
    assert "80.0% (8,000 / 10,000)" in out
    assert "█" in out and "░" in out
    assert "● llama-server" in out
    assert "○ lmstudio" in out
    assert "◌ ollama" in out
    assert "✕ remote" in out
    assert "Indexes (2)" in out
    assert "60,555" in out
    assert "4.1 M" in out
    assert "Total (2 repos)" in out
    assert "10m ago" in out
    assert "2d ago" in out


def test_format_relative_time():
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=UTC)
    assert format_relative_time(None, now=now) == "-"
    assert format_relative_time("not-a-date", now=now) == "-"
    assert format_relative_time((now - timedelta(seconds=20)).isoformat(), now=now) == "just now"
    assert format_relative_time((now - timedelta(minutes=12)).isoformat(), now=now) == "12m ago"
    assert format_relative_time((now - timedelta(hours=3)).isoformat(), now=now) == "3h ago"
    assert format_relative_time((now - timedelta(days=2)).isoformat(), now=now) == "2d ago"
    assert format_relative_time("2026-10-01T00:00:00+00:00", now=now) == "2026-10-01"


def test_format_bytes():
    assert format_bytes(0) == "0 B"
    assert format_bytes(512) == "512 B"
    assert format_bytes(1536) == "1.5 K"
    assert format_bytes(4_300_000) == "4.1 M"
    assert format_bytes(2_147_483_648) == "2.0 G"


def test_ansi_color_on_vs_off_and_no_color_env(monkeypatch):
    report = _sample_report()
    colored = render_status_tui(report, color=True, width=90)
    plain = render_status_tui(report, color=False, width=90)
    assert "\033[" in colored
    assert "\033[" not in plain
    assert _ANSI_RE.sub("", colored) == plain

    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("coderag.osutil.enable_vt", lambda stream: True)  # no console in CI
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert should_color() is True
    monkeypatch.setenv("NO_COLOR", "1")
    assert should_color() is False
    assert should_color(True) is True
    assert should_color(False) is False


def test_narrow_width_truncates_without_overflow():
    now = datetime(2026, 12, 12, 1, 0, 0, tzinfo=UTC)
    out = render_status_tui(_sample_report(), color=False, width=80, now=now)
    for line in out.splitlines():
        assert len(line) <= 80, f"line exceeded 80 cols ({len(line)}): {line!r}"
    assert "…" in out


def test_sort_orders():
    repos = _sample_repos()
    repos.append(
        RepoRow(
            repo="gamma",
            slug="gamma",
            filename="gamma.sqlite",
            files=5,
            chunks=50,
            symbols=10,
            vectors=50,
            pending=5,
            model=None,
            dim=None,
            last_indexed_at=None,
            size_bytes=1024,
            schema_version=3,
        )
    )
    assert [r.slug for r in sort_repos(repos, "name")] == [
        "alpha-service",
        "beta-extremely-long-repository-name-for-truncation-testing",
        "gamma",
    ]
    assert [r.slug for r in sort_repos(repos, "size")] == [
        "beta-extremely-long-repository-name-for-truncation-testing",
        "alpha-service",
        "gamma",
    ]
    assert [r.slug for r in sort_repos(repos, "vectors")] == [
        "beta-extremely-long-repository-name-for-truncation-testing",
        "alpha-service",
        "gamma",
    ]
    assert [r.slug for r in sort_repos(repos, "pending")] == [
        "beta-extremely-long-repository-name-for-truncation-testing",
        "gamma",
        "alpha-service",
    ]
    assert [r.slug for r in sort_repos(repos, "indexed")] == [
        "alpha-service",
        "beta-extremely-long-repository-name-for-truncation-testing",
        "gamma",
    ]


def test_render_plain_and_json():
    report = _sample_report()
    plain = render_status_plain(report)
    lines = plain.splitlines()
    assert lines[0] == f"data dir: {report.data_dir}"
    assert lines[1].startswith("alpha-service\talpha-service.sqlite\tfiles 120\t")
    assert "embed server port: 23456" in lines
    assert "embed server llama-server http://127.0.0.1:23456/v1: up (active)" in lines

    parsed = json.loads(render_status_json(report))
    assert parsed["version"] == "0.6.0"
    assert parsed["embed_port"] == 23456
    assert parsed["totals"]["repos"] == 2
    assert parsed["totals"]["pending"] == 2000
    assert len(parsed["backends"]) == 4
    assert parsed["repos"][0]["slug"] == "alpha-service"


def test_cli_status_flags(tmp_path, monkeypatch, capsys):
    from conftest import git_init, write

    root = tmp_path / "projects"
    for name in ("zeta", "alpha"):
        repo = git_init(root / name)
        write(repo, "a.py", f"def {name}():\n    return 1\n")
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        f'projects_root = "{root.as_posix()}"\ndata_dir = "{(tmp_path / "d").as_posix()}"\n'
        '[embed]\nurls = ["http://127.0.0.1:9/v1"]\n'
    )
    monkeypatch.setenv("CODERAG_CONFIG", str(cfg))
    assert main(["index", "zeta", "alpha", "--no-embed"]) == 0
    capsys.readouterr()

    assert main(["status", "--color"]) == 0
    assert "\033[" in capsys.readouterr().out

    assert main(["status", "--no-color", "--sort", "name"]) == 0
    no_color_out = capsys.readouterr().out
    assert "\033[" not in no_color_out
    assert no_color_out.index("alpha") < no_color_out.index("zeta")

    assert main(["status", "--json", "--sort", "pending"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [r["slug"] for r in data["repos"]] == ["alpha", "zeta"]
