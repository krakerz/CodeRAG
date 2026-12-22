from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from test_search import build

from coderag import querylog
from coderag.cli import main
from coderag.gain import aggregate, read_entries, render, to_json
from coderag.mcp_server import CodeRagTools
from coderag.search import Hit, SearchError

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def entry(days_ago=0, **kw):
    e = {
        "ts": (NOW - timedelta(days=days_ago)).isoformat(),
        "tool": "code_search",
        "query": "q",
        "repo": None,
        "limit": 10,
        "hits": 1,
        "files": 1,
        "returned_chars": 400,
        "file_chars": 4000,
        "latency_ms": 10,
        "degraded": False,
        "error": None,
        "source": "cli",
    }
    e.update(kw)
    return e


def test_aggregate_rates_and_tokens():
    rep = aggregate(
        [
            entry(),
            entry(hits=0, files=0, file_chars=0, query="Nope"),
            entry(hits=0, file_chars=0, query="nope "),
            entry(error="boom", hits=0, file_chars=0),
            entry(tool="code_hybrid", degraded=True),
        ],
        now=NOW,
    )
    t = rep.total
    assert (t.calls, t.hit_calls, t.misses, t.errors, t.degraded) == (5, 2, 2, 1, 1)
    assert t.hit_rate == 40.0
    assert rep.by_tool["code_hybrid"].calls == 1
    assert rep.top_misses == [("nope", 2)]
    assert (rep.returned_tokens, rep.file_tokens, rep.saved_tokens) == (500, 2000, 1500)
    assert rep.saved_pct == 75.0


def test_days_and_repo_filters_and_daily_buckets():
    es = [entry(0, repo="A"), entry(1, repo="a"), entry(5, repo="B"), entry(40, repo="A")]
    assert aggregate(es, days=30, now=NOW).total.calls == 3
    assert aggregate(es, days=2, now=NOW).total.calls == 2
    assert aggregate(es, days=30, repo="a", now=NOW).total.calls == 2
    days = aggregate(es, days=30, now=NOW).by_day
    assert sorted(d.isoformat() for d in days) == ["2026-12-15", "2026-12-19", "2026-12-20"]


def test_render_empty_and_full():
    assert "No searches logged yet" in render(aggregate([], now=NOW))
    out = render(aggregate([entry(), entry(hits=0, file_chars=0)], now=NOW), misses=True)
    assert "hit rate 50.0%" in out
    assert "█" in out and "░" in out
    assert "Top missed queries" in out
    assert json.loads(to_json(aggregate([entry()], now=NOW)))["total"]["calls"] == 1


def test_read_entries_skips_garbage_and_reads_rotated(tmp_path):
    (tmp_path / querylog.ROTATED_NAME).write_text(json.dumps(entry(query="old")) + "\n")
    (tmp_path / querylog.LOG_NAME).write_text("not json\n" + json.dumps(entry(query="new")) + "\n")
    assert [e["query"] for e in read_entries(tmp_path)] == ["old", "new"]


@pytest.fixture
def tools(cfg):
    build(cfg, "BetaLib", {"lib.py": "def slugify(name):\n    return name.lower()\n"}, None)
    return CodeRagTools(cfg)


def lines(cfg):
    return [json.loads(x) for x in querylog.log_path(cfg.data_dir).read_text().splitlines()]


def test_logs_hit_miss_and_error(cfg, tools):
    tools.code_search("slugify")
    tools.code_search("zzzznothing", repo="BetaLib", limit=3)
    with pytest.raises(Exception):  # noqa: B017
        tools.code_search("x", repo="nonexistent-repo")
    hit, miss, err = lines(cfg)
    assert (hit["tool"], hit["hits"], hit["files"], hit["source"]) == (
        "code_search",
        1,
        1,
        "mcp-stdio",
    )
    assert hit["file_chars"] == (cfg.projects_root / "BetaLib" / "lib.py").stat().st_size
    assert hit["returned_chars"] > 0 and hit["error"] is None and hit["ts"].endswith("+00:00")
    assert (miss["hits"], miss["repo"], miss["limit"], miss["file_chars"]) == (0, "BetaLib", 3, 0)
    assert err["error"] and err["hits"] == 0


def test_log_switch_off(cfg, tools):
    cfg.query_log = False
    tools.code_search("slugify")
    assert not querylog.log_path(cfg.data_dir).exists()


def test_logging_failure_never_raises(cfg, tools, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(querylog, "_append", boom)
    assert tools.code_search("slugify").startswith("1 hit")


def test_rotation(tmp_path):
    p = tmp_path / querylog.LOG_NAME
    querylog._append(p, "a\n", rotate_bytes=3)
    querylog._append(p, "b\n", rotate_bytes=3)
    assert p.read_text() == "a\nb\n"
    querylog._append(p, "c\n", rotate_bytes=3)
    assert (tmp_path / querylog.ROTATED_NAME).read_text() == "a\nb\n"
    assert p.read_text() == "c\n"


def test_missing_file_skipped_in_file_chars(cfg):
    h = Hit("Gone", "x.py", 1, 1, 1, "", "", "p", 1.0, "bm25")
    assert querylog._file_chars(cfg.data_dir, [h]) == 0


def test_cli_search_logged_and_gain(cfg, monkeypatch, capsys):
    build(cfg, "BetaLib", {"lib.py": "def slugify(name):\n    return name.lower()\n"}, None)
    monkeypatch.setattr("coderag.cli.load_config", lambda: cfg)
    monkeypatch.setattr("coderag.gain.load_config", lambda: cfg)
    assert main(["search", "slugify"]) == 0
    assert main(["search", "zzzznothing"]) == 0
    assert [e["source"] for e in lines(cfg)] == ["cli", "cli"]
    capsys.readouterr()
    assert main(["gain", "--misses"]) == 0
    out = capsys.readouterr().out
    assert "calls 2" in out and "zzzznothing" in out
    assert main(["gain", "--json", "--repo", "other"]) == 0
    assert json.loads(capsys.readouterr().out)["total"]["calls"] == 0


def test_searcherror_type_is_logged_as_error(cfg):
    def run():
        raise SearchError("bad")

    with pytest.raises(SearchError):
        querylog.logged(
            cfg, source="cli", tool="code_def", query="q", repo=None, limit=1, run=run, render=str
        )
    assert lines(cfg)[0]["error"] == "bad"
