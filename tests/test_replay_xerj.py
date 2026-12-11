"""Unit tests for bench/replay_xerj.py."""

from __future__ import annotations

import json
from pathlib import Path

from bench import replay_xerj as rx


def _make_hits_result(*ax_paths: str) -> str:
    return json.dumps(
        {
            "hits": {
                "hits": [{"_source": {"ax_path": p}} for p in ax_paths],
            }
        }
    )


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def test_normalize_path_and_ax_path() -> None:
    assert rx.normalize_path("EmbyClientPlus", "./src\\Player.rs") == "embyclientplus/src/Player.rs"
    assert rx.normalize_path("ocr-translation", "/src/mod.rs") == "ocr-translation/src/mod.rs"

    assert rx.normalize_ax_path("EmbyClientPlus/src/awake.rs") == (
        "embyclientplus",
        "embyclientplus/src/awake.rs",
    )
    assert rx.normalize_ax_path("./ocr-translation/src/translate/mod.rs") == (
        "ocr-translation",
        "ocr-translation/src/translate/mod.rs",
    )
    assert rx.normalize_ax_path("no_slash") is None


def test_is_test_path() -> None:
    positives = [
        "coderag/tests/test_search.py",
        "repo/test/unit.rs",
        "repo/src/__tests__/App.tsx",
        "repo/src/test_utils.py",
        "repo/pkg/handler_test.go",
        "repo/src/button.test.tsx",
        "repo/src/button.spec.js",
        "repo/CoreTests.cs",
        "repo/ParserTest.kt",
        "repo/ParserTest.java",
        "repo/ParserTest.cs",
    ]
    for p in positives:
        assert rx.is_test_path(p), f"expected test path: {p}"

    negatives = [
        "coderag/coderag/search.py",
        "repo/src/contest.py",
        "repo/src/latest.rs",
        "repo/src/testing_helpers.py",
    ]
    for p in negatives:
        assert not rx.is_test_path(p), f"unexpected test path: {p}"


def test_resolve_repo_slug_and_discover_overlap(tmp_path: Path) -> None:
    slugs = {"foo", "foo-bar", "ocr-translation", "embyclientplus"}
    assert rx.resolve_repo_slug("ax-foo-bar-123", slugs) == "foo-bar"
    assert rx.resolve_repo_slug("ax-foo-*", slugs) == "foo"
    assert rx.resolve_repo_slug("ax-ocr-translation-*", slugs) == "ocr-translation"
    assert rx.resolve_repo_slug("ax-*", slugs) is None
    assert rx.resolve_repo_slug("*", slugs) is None
    assert rx.resolve_repo_slug("ax-unknown-*", slugs) is None

    cr_dir = tmp_path / "coderag"
    xj_dir = tmp_path / "xerj"
    cr_dir.mkdir()
    xj_dir.mkdir()
    for name in ("ocr-translation", "foo-bar", "hiiboss-selly", "only-coderag"):
        (cr_dir / f"{name}.sqlite").write_text("")
    for name in ("ax-ocr-translation-01", "ax-foo-bar", "ax-hiiboss-selly", "ax-only-xerj"):
        (xj_dir / name).mkdir()

    assert rx.discover_overlapping_repos(cr_dir, xj_dir) == {"foo-bar", "ocr-translation"}


def test_extract_queries_from_logs_pairing_filtering_and_dedup(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    overlapping = {"ocr-translation", "coderag"}

    records = [
        # 1. Lexical search (older)
        {
            "timestamp": "2026-12-01T10:00:00Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "mcp__xerj__xerj_search",
                        "input": {"query": "ProviderNames", "index": "ax-ocr-translation-*"},
                    }
                ],
            },
        },
        {
            "timestamp": "2026-12-01T10:00:01Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": [
                            {"type": "text", "text": _make_hits_result("ocr-translation/old.rs")}
                        ],
                    }
                ],
            },
        },
        # 2. Same lexical query (newer) -> should win dedup
        {
            "timestamp": "2026-12-02T10:00:00Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t2",
                        "name": "mcp__xerj__xerj_search",
                        "input": {"query": "ProviderNames", "index": "ax-ocr-translation-*"},
                    }
                ],
            },
        },
        {
            "timestamp": "2026-12-02T10:00:01Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t2",
                        "content": [
                            {
                                "type": "text",
                                "text": _make_hits_result(
                                    "ocr-translation/src/providers.rs",
                                    "ocr-translation/src/providers.rs",
                                    "ocr-translation/src/mod.rs",
                                ),
                            }
                        ],
                    }
                ],
            },
        },
        # 3. Same lexical query with 0 hits -> must NOT overwrite t2
        {
            "timestamp": "2026-12-03T10:00:00Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t3",
                        "name": "mcp__xerj__xerj_search",
                        "input": {"query": "ProviderNames", "index": "ax-ocr-translation-*"},
                    }
                ],
            },
        },
        {
            "timestamp": "2026-12-03T10:00:01Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t3",
                        "content": [{"type": "text", "text": _make_hits_result()}],
                    }
                ],
            },
        },
        # 4. Hybrid query with queries list (semantic preferred over match) + wildcard index
        {
            "timestamp": "2026-12-02T11:00:00Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t4",
                        "name": "mcp__xerj__xerj_hybrid_search",
                        "input": {
                            "index": "ax-*",
                            "queries": [
                                {"query": {"match": {"body": "bm25 fallback"}}},
                                {
                                    "query": {
                                        "semantic": {
                                            "field": "body",
                                            "query": "how does RRF work",
                                            "k": 10,
                                        }
                                    }
                                },
                            ],
                        },
                    }
                ],
            },
        },
        {
            "timestamp": "2026-12-02T11:00:01Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t4",
                        "content": _make_hits_result("CodeRAG/coderag/search.py"),
                    }
                ],
            },
        },
        # 5. Excluded hiiboss-selly via hit path
        {
            "timestamp": "2026-12-02T12:00:00Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t5",
                        "name": "mcp__xerj__xerj_def",
                        "input": {"query": "OrderService", "index": "ax-*"},
                    }
                ],
            },
        },
        {
            "timestamp": "2026-12-02T12:00:01Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t5",
                        "content": _make_hits_result("hiiboss-selly/src/order.ts"),
                    }
                ],
            },
        },
        # 6. Non-overlapping repo
        {
            "timestamp": "2026-12-02T13:00:00Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t6",
                        "name": "mcp__xerj__xerj_code_search",
                        "input": {"query": "Something", "index": "ax-unindexed-*"},
                    }
                ],
            },
        },
        {
            "timestamp": "2026-12-02T13:00:01Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t6",
                        "content": _make_hits_result("unindexed/a.py"),
                    }
                ],
            },
        },
    ]

    _write_jsonl(logs_dir / "proj" / "session.jsonl", records)
    queries, stats = rx.extract_queries_from_logs(logs_dir, overlapping)

    assert stats.tool_calls_seen == 6
    assert stats.skipped_zero_hits == 1
    assert stats.skipped_excluded_repo == 1
    assert stats.skipped_non_overlapping == 1
    assert stats.deduped_count == 2

    by_mode = {q.mode: q for q in queries}
    assert by_mode["lexical"].repo == "ocr-translation"
    assert by_mode["lexical"].xerj_files == [
        "ocr-translation/src/providers.rs",
        "ocr-translation/src/mod.rs",
    ]
    assert by_mode["hybrid"].repo is None
    assert by_mode["hybrid"].query == "how does RRF work"
    assert by_mode["hybrid"].xerj_files == ["coderag/coderag/search.py"]


def test_metrics_stratified_sample_and_markdown() -> None:
    q1 = rx.ReplayQuery(
        mode="lexical",
        repo="coderag",
        query="Searcher",
        xerj_files=["coderag/coderag/search.py", "coderag/coderag/cli.py"],
    )
    q2 = rx.ReplayQuery(
        mode="hybrid",
        repo="ocr-translation",
        query="translate image",
        xerj_files=["ocr-translation/src/translate.rs"],
    )

    o1 = rx.evaluate_query(
        q1,
        ["coderag/tests/test_search.py", "coderag/coderag/search.py"],
        latency_ms=10.0,
    )
    o2 = rx.evaluate_query(
        q2,
        ["ocr-translation/src/other.rs"],
        latency_ms=30.0,
    )

    assert not o1.hit_at_1
    assert o1.hit_at_3
    assert o1.hit_at_10
    assert o1.mrr_at_10 == 0.5
    assert o1.top3_overlap_at_10
    assert o1.test_rank1_coderag
    assert not o1.test_rank1_xerj

    assert not o2.hit_at_10
    assert o2.mrr_at_10 == 0.0

    m = rx.compute_metrics([o1, o2])
    assert m["n"] == 2
    assert m["hit@1"] == 0.0
    assert m["hit@3"] == 0.5
    assert m["hit@10"] == 0.5
    assert m["mrr@10"] == 0.25
    assert m["top3_overlap@10"] == 0.5
    assert m["test_rank1_coderag"] == 0.5
    assert m["test_rank1_xerj"] == 0.0
    assert m["latency_ms"]["p50"] == 20.0
    assert m["latency_ms"]["mean"] == 20.0

    sample_a = rx.stratified_sample([o1, o2], k=1, seed=42)
    sample_b = rx.stratified_sample([o1, o2], k=1, seed=42)
    assert [s.query for s in sample_a] == [s.query for s in sample_b]

    report = rx.build_report(
        label="test",
        mode_filter="all",
        limit=10,
        no_embed=False,
        overlapping_repos={"coderag", "ocr-translation"},
        extraction=rx.ExtractionStats(deduped_count=2),
        outcomes=[o1, o2],
        sample_size=2,
    )
    assert len(report.misses) == 1
    md = rx.render_markdown(report)
    assert "# Xerj Replay Parity Report (test)" in md
    assert "| # | Mode | Repo | Query |" in md
