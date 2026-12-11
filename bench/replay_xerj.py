"""Replay historical xerj MCP queries against CodeRAG indexes to measure parity.

Extracts real xerj_search / xerj_hybrid_search / xerj_def tool calls and their
returned hits from Claude Code session logs, filters to repos indexed by both
xerj and CodeRAG (always excluding hiiboss-selly), replays them through
CodeRAG's Searcher, and writes JSON + Markdown parity reports.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from coderag.config import load_config
from coderag.search import Searcher
from coderag.store import slugify

EXCLUDED_REPO = "hiiboss-selly"

TOOL_TO_MODE: dict[str, str] = {
    "mcp__xerj__xerj_search": "lexical",
    "mcp__xerj__xerj_code_search": "lexical",
    "mcp__xerj__xerj_hybrid_search": "hybrid",
    "mcp__xerj__xerj_def": "def",
}

_TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__"})
_TEST_DOT_RE = re.compile(r"\.(test|spec)\.[^.]+$", re.IGNORECASE)
_TEST_UNDERSCORE_RE = re.compile(r"_test\.[^.]+$", re.IGNORECASE)
_TEST_SUFFIXES = ("Tests.cs", "Test.kt", "Test.java", "Test.cs")


@dataclass(slots=True)
class ReplayQuery:
    mode: str  # "lexical" | "hybrid" | "def"
    repo: str | None  # CodeRAG slug or None for cross-repo
    query: str
    xerj_files: list[str]  # normalized "slug/rel_path", unique, order-preserved
    timestamp: str = ""
    source: str = "claude_log"


@dataclass(slots=True)
class ExtractionStats:
    files_scanned: int = 0
    tool_calls_seen: int = 0
    skipped_unpaired: int = 0
    skipped_unparseable: int = 0
    skipped_zero_hits: int = 0
    skipped_excluded_repo: int = 0
    skipped_non_overlapping: int = 0
    deduped_count: int = 0


@dataclass(slots=True)
class QueryOutcome:
    mode: str
    repo: str | None
    query: str
    xerj_top3: list[str]
    coderag_top3: list[str]
    hit_at_1: bool
    hit_at_3: bool
    hit_at_10: bool
    mrr_at_10: float
    top3_overlap_at_10: bool
    test_rank1_coderag: bool
    test_rank1_xerj: bool
    latency_ms: float
    degraded: bool = False
    note: str = ""


@dataclass(slots=True)
class ReplayReport:
    label: str
    mode_filter: str
    limit: int
    no_embed: bool
    overlapping_repos: list[str]
    extraction: dict[str, int]
    overall: dict[str, Any]
    by_mode: dict[str, dict[str, Any]]
    misses: list[dict[str, Any]] = field(default_factory=list)
    sample: list[dict[str, Any]] = field(default_factory=list)


def normalize_path(repo: str, rel_path: str) -> str:
    """Normalize a (repo, rel_path) pair into '<slug>/<rel_path>' with forward slashes."""
    rel = rel_path.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.lstrip("/")
    return f"{slugify(repo)}/{rel}"


def normalize_ax_path(ax_path: str) -> tuple[str, str] | None:
    """Parse an 'ax_path' ('repo/rel/path') into (repo_slug, normalized_path)."""
    cleaned = ax_path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    repo_part, sep, rel_part = cleaned.partition("/")
    if not sep or not repo_part or not rel_part:
        return None
    try:
        repo_slug = slugify(repo_part)
    except Exception:
        return None
    return repo_slug, f"{repo_slug}/{rel_part}"


def is_test_path(path: str) -> bool:
    """Return True if path looks like a test file or sits inside a test directory."""
    posix = path.replace("\\", "/")
    parts = PurePosixPath(posix).parts
    if any(part.lower() in _TEST_DIR_NAMES for part in parts[:-1]):
        return True
    name = parts[-1] if parts else ""
    if not name:
        return False
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if _TEST_UNDERSCORE_RE.search(name):
        return True
    if _TEST_DOT_RE.search(name):
        return True
    return name.endswith(_TEST_SUFFIXES)


def is_wildcard_index(index: str | None) -> bool:
    """Return True when the xerj index parameter targets all repos."""
    if index is None:
        return True
    stripped = index.strip()
    return stripped in ("", "*", "ax-*")


def resolve_repo_slug(name_or_pattern: str | None, coderag_slugs: set[str]) -> str | None:
    """Map an 'ax-<name>' dir or 'ax-<slug>-*' index pattern to a CodeRAG slug.

    Strips 'ax-' and finds the longest matching CodeRAG slug on a '-' or end boundary.
    """
    if not name_or_pattern:
        return None
    cleaned = name_or_pattern.strip().lower()
    if cleaned in ("", "*", "ax-*"):
        return None
    if cleaned.startswith("ax-"):
        cleaned = cleaned[3:]
    for slug in sorted(coderag_slugs, key=len, reverse=True):
        if cleaned == slug or cleaned.startswith(f"{slug}-"):
            return slug
    return None


def discover_overlapping_repos(coderag_data_dir: Path, xerj_data_dir: Path) -> set[str]:
    """Return repo slugs present in both CodeRAG (*.sqlite) and xerj (ax-*), minus exclusions."""
    coderag_slugs = (
        {p.stem for p in coderag_data_dir.glob("*.sqlite")}
        if coderag_data_dir.is_dir()
        else set()
    )
    coderag_slugs.discard(EXCLUDED_REPO)
    if not coderag_slugs or not xerj_data_dir.is_dir():
        return set()
    overlapping: set[str] = set()
    for entry in xerj_data_dir.iterdir():
        if entry.name.startswith("ax-"):
            slug = resolve_repo_slug(entry.name, coderag_slugs)
            if slug and slug != EXCLUDED_REPO:
                overlapping.add(slug)
    return overlapping


def _mentions_excluded(
    *,
    index: str | None = None,
    query: str = "",
    repo: str | None = None,
    paths: list[str] | None = None,
) -> bool:
    needle = EXCLUDED_REPO
    if index and needle in index.lower():
        return True
    if repo and needle in repo.lower():
        return True
    if needle in query.lower():
        return True
    return any(needle in p.lower() for p in (paths or ()))


def _extract_hybrid_query(tool_input: dict[str, Any]) -> str | None:
    queries = tool_input.get("queries")
    if isinstance(queries, list):
        for item in queries:
            if not isinstance(item, dict):
                continue
            sem = item.get("query", {}).get("semantic")
            if isinstance(sem, dict) and isinstance(sem.get("query"), str) and sem["query"].strip():
                return sem["query"].strip()
        for item in queries:
            if not isinstance(item, dict):
                continue
            match = item.get("query", {}).get("match")
            if (
                isinstance(match, dict)
                and isinstance(match.get("body"), str)
                and match["body"].strip()
            ):
                return match["body"].strip()
    q = tool_input.get("query")
    if isinstance(q, str) and q.strip():
        return q.strip()
    return None


def _extract_query_text(mode: str, tool_input: dict[str, Any]) -> str | None:
    if mode == "hybrid":
        return _extract_hybrid_query(tool_input)
    for key in ("query", "symbol", "name"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _parse_tool_result_hits(content: Any) -> list[tuple[str, str]] | None:
    """Return list of (repo_slug, normalized_path) from tool_result content, or None on error."""
    text: str | None = None
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = [
            b["text"]
            for b in content
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        ]
        if parts:
            text = "\n".join(parts)
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    hits_obj = payload.get("hits")
    if not isinstance(hits_obj, dict):
        return None
    hits_list = hits_obj.get("hits")
    if not isinstance(hits_list, list):
        return None

    parsed: list[tuple[str, str]] = []
    for item in hits_list:
        if not isinstance(item, dict):
            continue
        src = item.get("_source")
        if not isinstance(src, dict):
            continue
        ax_path = src.get("ax_path")
        if not isinstance(ax_path, str):
            continue
        norm = normalize_ax_path(ax_path)
        if norm is not None:
            parsed.append(norm)
    return parsed


def _iter_message_blocks(record: dict[str, Any]) -> list[dict[str, Any]]:
    msg = record.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("content"), list):
        return [b for b in msg["content"] if isinstance(b, dict)]
    if isinstance(record.get("content"), list):
        return [b for b in record["content"] if isinstance(b, dict)]
    if record.get("type") in ("tool_use", "tool_result"):
        return [record]
    return []


def extract_queries_from_logs(
    claude_logs_dir: Path,
    overlapping_repos: set[str],
) -> tuple[list[ReplayQuery], ExtractionStats]:
    """Scan Claude Code JSONL logs, pair tool_use/tool_result, filter, and deduplicate."""
    stats = ExtractionStats()
    dedup: dict[tuple[str, str | None, str], tuple[tuple[str, float, int], ReplayQuery]] = {}

    if not claude_logs_dir.is_dir():
        return [], stats

    log_files = sorted(claude_logs_dir.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    for path in log_files:
        stats.files_scanned += 1
        file_mtime = path.stat().st_mtime
        pending: dict[str, tuple[str, dict[str, Any], str]] = {}

        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue

        for line_idx, raw in enumerate(lines):
            if not raw.strip():
                continue
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue

            ts = str(record.get("timestamp") or "")
            for block in _iter_message_blocks(record):
                btype = block.get("type")
                if btype == "tool_use":
                    name = block.get("name", "")
                    mode = TOOL_TO_MODE.get(name)
                    tool_id = block.get("id")
                    tool_input = block.get("input")
                    if mode and isinstance(tool_id, str) and isinstance(tool_input, dict):
                        stats.tool_calls_seen += 1
                        pending[tool_id] = (mode, tool_input, ts)
                elif btype == "tool_result":
                    tool_id = block.get("tool_use_id")
                    if not isinstance(tool_id, str) or tool_id not in pending:
                        continue
                    mode, tool_input, call_ts = pending.pop(tool_id)
                    if block.get("is_error"):
                        stats.skipped_unparseable += 1
                        continue

                    query_text = _extract_query_text(mode, tool_input)
                    index_pat = tool_input.get("index")
                    if index_pat is not None and not isinstance(index_pat, str):
                        index_pat = str(index_pat)

                    if not query_text:
                        stats.skipped_unparseable += 1
                        continue

                    parsed_hits = _parse_tool_result_hits(block.get("content"))
                    if parsed_hits is None:
                        stats.skipped_unparseable += 1
                        continue
                    if not parsed_hits:
                        stats.skipped_zero_hits += 1
                        continue

                    raw_paths = [p for _, p in parsed_hits]
                    if _mentions_excluded(index=index_pat, query=query_text, paths=raw_paths):
                        stats.skipped_excluded_repo += 1
                        continue

                    if is_wildcard_index(index_pat):
                        repo_slug: str | None = None
                        top1_repo = parsed_hits[0][0]
                        if top1_repo not in overlapping_repos:
                            stats.skipped_non_overlapping += 1
                            continue
                    else:
                        repo_slug = resolve_repo_slug(index_pat, overlapping_repos)
                        if repo_slug is None or repo_slug not in overlapping_repos:
                            stats.skipped_non_overlapping += 1
                            continue

                    unique_files = list(dict.fromkeys(raw_paths))
                    key = (mode, repo_slug, query_text.strip())
                    order_key = (call_ts or ts, file_mtime, line_idx)
                    prev = dedup.get(key)
                    if prev is None or order_key >= prev[0]:
                        dedup[key] = (
                            order_key,
                            ReplayQuery(
                                mode=mode,
                                repo=repo_slug,
                                query=query_text.strip(),
                                xerj_files=unique_files,
                                timestamp=call_ts or ts,
                                source="claude_log",
                            ),
                        )

        stats.skipped_unpaired += len(pending)

    queries = [item[1] for item in dedup.values()]
    stats.deduped_count = len(queries)
    return queries, stats


def load_extra_queries(extra_path: Path) -> list[ReplayQuery]:
    """Load supplementary queries from a JSONL file."""
    out: list[ReplayQuery] = []
    for raw in extra_path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        obj = json.loads(raw)
        mode = obj["mode"]
        if mode not in ("lexical", "hybrid", "def"):
            raise ValueError(f"unsupported extra query mode: {mode!r}")
        repo = obj.get("repo")
        query = str(obj["query"]).strip()
        raw_files = [str(f) for f in obj.get("xerj_files", [])]
        if _mentions_excluded(repo=repo, query=query, paths=raw_files):
            continue
        norm_files: list[str] = []
        for f in raw_files:
            norm = normalize_ax_path(f)
            if norm is not None:
                norm_files.append(norm[1])
        unique_files = list(dict.fromkeys(norm_files))
        if not query or not unique_files:
            continue
        repo_slug = slugify(repo) if repo else None
        out.append(
            ReplayQuery(
                mode=mode,
                repo=repo_slug,
                query=query,
                xerj_files=unique_files,
                source="extra",
            )
        )
    return out


def merge_queries(base: list[ReplayQuery], extra: list[ReplayQuery]) -> list[ReplayQuery]:
    """Merge extra queries into base, deduplicating by (mode, repo, query)."""
    merged: dict[tuple[str, str | None, str], ReplayQuery] = {
        (q.mode, q.repo, q.query): q for q in base
    }
    for q in extra:
        merged[(q.mode, q.repo, q.query)] = q
    return list(merged.values())


def evaluate_query(
    q: ReplayQuery,
    coderag_files: list[str],
    latency_ms: float,
    degraded: bool = False,
    note: str = "",
) -> QueryOutcome:
    """Score a single replayed query against xerj's returned files."""
    xerj_top1 = q.xerj_files[0]
    xerj_top3 = q.xerj_files[:3]

    hit_1 = bool(coderag_files) and coderag_files[0] == xerj_top1
    hit_3 = xerj_top1 in coderag_files[:3]
    hit_10 = xerj_top1 in coderag_files[:10]

    mrr = 0.0
    for idx, f in enumerate(coderag_files[:10], start=1):
        if f == xerj_top1:
            mrr = 1.0 / idx
            break

    top3_overlap = bool(set(xerj_top3) & set(coderag_files[:10]))
    test_cr = bool(coderag_files) and is_test_path(coderag_files[0])
    test_xj = is_test_path(xerj_top1)

    return QueryOutcome(
        mode=q.mode,
        repo=q.repo,
        query=q.query,
        xerj_top3=xerj_top3,
        coderag_top3=coderag_files[:3],
        hit_at_1=hit_1,
        hit_at_3=hit_3,
        hit_at_10=hit_10,
        mrr_at_10=mrr,
        top3_overlap_at_10=top3_overlap,
        test_rank1_coderag=test_cr,
        test_rank1_xerj=test_xj,
        latency_ms=latency_ms,
        degraded=degraded,
        note=note,
    )


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * pct
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def compute_metrics(outcomes: list[QueryOutcome]) -> dict[str, Any]:
    """Compute aggregate parity and latency metrics for a list of outcomes."""
    n = len(outcomes)
    if n == 0:
        return {
            "n": 0,
            "hit@1": 0.0,
            "hit@3": 0.0,
            "hit@10": 0.0,
            "mrr@10": 0.0,
            "top3_overlap@10": 0.0,
            "test_rank1_coderag": 0.0,
            "test_rank1_xerj": 0.0,
            "latency_ms": {"p50": 0.0, "p95": 0.0, "mean": 0.0},
        }
    latencies = sorted(o.latency_ms for o in outcomes)
    return {
        "n": n,
        "hit@1": round(sum(o.hit_at_1 for o in outcomes) / n, 4),
        "hit@3": round(sum(o.hit_at_3 for o in outcomes) / n, 4),
        "hit@10": round(sum(o.hit_at_10 for o in outcomes) / n, 4),
        "mrr@10": round(sum(o.mrr_at_10 for o in outcomes) / n, 4),
        "top3_overlap@10": round(sum(o.top3_overlap_at_10 for o in outcomes) / n, 4),
        "test_rank1_coderag": round(sum(o.test_rank1_coderag for o in outcomes) / n, 4),
        "test_rank1_xerj": round(sum(o.test_rank1_xerj for o in outcomes) / n, 4),
        "latency_ms": {
            "p50": round(_percentile(latencies, 0.50), 2),
            "p95": round(_percentile(latencies, 0.95), 2),
            "mean": round(sum(latencies) / n, 2),
        },
    }


def stratified_sample(
    outcomes: list[QueryOutcome],
    k: int = 30,
    seed: int = 42,
) -> list[QueryOutcome]:
    """Deterministically sample up to k outcomes, balancing repos and hits/misses."""
    if k <= 0 or not outcomes:
        return []
    if len(outcomes) <= k:
        return sorted(outcomes, key=lambda o: (o.repo or "", o.mode, o.query))

    rng = random.Random(seed)
    buckets: dict[tuple[str, bool], list[QueryOutcome]] = defaultdict(list)
    for o in outcomes:
        buckets[(o.repo or "<all>", o.hit_at_3)].append(o)

    keys = sorted(buckets.keys())
    for key in keys:
        buckets[key].sort(key=lambda o: (o.mode, o.query))
        rng.shuffle(buckets[key])

    picked: list[QueryOutcome] = []
    while len(picked) < k:
        progressed = False
        for key in keys:
            if buckets[key]:
                picked.append(buckets[key].pop())
                progressed = True
                if len(picked) >= k:
                    break
        if not progressed:
            break
    return picked


def run_replay(
    queries: list[ReplayQuery],
    searcher: Searcher,
    limit: int = 10,
    no_embed: bool = False,
) -> list[QueryOutcome]:
    """Execute each query against CodeRAG's Searcher and collect outcomes."""
    outcomes: list[QueryOutcome] = []
    for q in queries:
        if no_embed and q.mode == "hybrid":
            continue
        t0 = time.perf_counter()
        if q.mode == "lexical":
            res = searcher.search_lexical(q.query, repo=q.repo, limit=limit)
        elif q.mode == "hybrid":
            res = searcher.search_hybrid(q.query, repo=q.repo, limit=limit)
        elif q.mode == "def":
            res = searcher.find_definition(q.query, repo=q.repo, limit=limit)
        else:
            continue
        latency_ms = (time.perf_counter() - t0) * 1000.0
        coderag_files = [normalize_path(h.repo, h.path) for h in res.hits]
        outcomes.append(
            evaluate_query(
                q,
                coderag_files,
                latency_ms=latency_ms,
                degraded=res.degraded,
                note=res.note,
            )
        )
    return outcomes


def build_report(
    *,
    label: str,
    mode_filter: str,
    limit: int,
    no_embed: bool,
    overlapping_repos: set[str],
    extraction: ExtractionStats,
    outcomes: list[QueryOutcome],
    sample_size: int,
) -> ReplayReport:
    """Assemble the structured ReplayReport."""
    by_mode: dict[str, dict[str, Any]] = {}
    for mode in ("lexical", "hybrid", "def"):
        mode_outcomes = [o for o in outcomes if o.mode == mode]
        if mode_outcomes:
            by_mode[mode] = compute_metrics(mode_outcomes)

    misses = [
        {
            "mode": o.mode,
            "repo": o.repo,
            "query": o.query,
            "hit_at_10": o.hit_at_10,
            "xerj_top3": o.xerj_top3,
            "coderag_top3": o.coderag_top3,
            "degraded": o.degraded,
        }
        for o in outcomes
        if not o.hit_at_3
    ]

    sample_outcomes = stratified_sample(outcomes, k=sample_size, seed=42)
    sample = [
        {
            "mode": o.mode,
            "repo": o.repo,
            "query": o.query,
            "hit_at_3": o.hit_at_3,
            "hit_at_10": o.hit_at_10,
            "xerj_top1": o.xerj_top3[0] if o.xerj_top3 else "",
            "coderag_top1": o.coderag_top3[0] if o.coderag_top3 else "",
        }
        for o in sample_outcomes
    ]

    return ReplayReport(
        label=label,
        mode_filter=mode_filter,
        limit=limit,
        no_embed=no_embed,
        overlapping_repos=sorted(overlapping_repos),
        extraction=asdict(extraction),
        overall=compute_metrics(outcomes),
        by_mode=by_mode,
        misses=misses,
        sample=sample,
    )


def _md_escape(text: str, max_len: int = 60) -> str:
    cleaned = " ".join(text.split()).replace("|", "\\|")
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1] + "…"
    return cleaned


def render_markdown(report: ReplayReport) -> str:
    """Render a ReplayReport to a human-readable Markdown summary."""
    lines: list[str] = [
        f"# Xerj Replay Parity Report ({report.label})",
        "",
        f"- Mode filter: `{report.mode_filter}` | Limit: `{report.limit}`"
        f" | No-embed: `{report.no_embed}`",
        f"- Overlapping repos ({len(report.overlapping_repos)}): "
        f"{', '.join(report.overlapping_repos) or 'none'}",
        "",
        "## Summary Metrics",
        "",
        "| Scope | N | Hit@1 | Hit@3 | Hit@10 | MRR@10 | Top3@10 "
        "| Test@1 (CR) | Test@1 (Xerj) | p50 ms | p95 ms |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    rows: list[tuple[str, dict[str, Any]]] = [("overall", report.overall)]
    for mode, m in report.by_mode.items():
        rows.append((mode, m))
    for scope, m in rows:
        lat = m["latency_ms"]
        lines.append(
            f"| {scope} | {m['n']} | {m['hit@1']:.1%} | {m['hit@3']:.1%} | {m['hit@10']:.1%} "
            f"| {m['mrr@10']:.3f} | {m['top3_overlap@10']:.1%} "
            f"| {m['test_rank1_coderag']:.1%} | {m['test_rank1_xerj']:.1%} "
            f"| {lat['p50']:.1f} | {lat['p95']:.1f} |"
        )

    lines.extend(
        [
            "",
            "## Extraction Stats",
            "",
            *(f"- `{k}`: {v}" for k, v in report.extraction.items()),
            "",
            f"## Stratified Sample ({len(report.sample)} queries)",
            "",
            "| # | Mode | Repo | Query | Hit@3 | Hit@10 | Xerj Top-1 | CodeRAG Top-1 |",
            "| ---: | --- | --- | --- | :---: | :---: | --- | --- |",
        ]
    )
    for idx, row in enumerate(report.sample, start=1):
        lines.append(
            f"| {idx} | {row['mode']} | {row['repo'] or '<all>'} "
            f"| {_md_escape(row['query'])} "
            f"| {'Y' if row['hit_at_3'] else 'N'} "
            f"| {'Y' if row['hit_at_10'] else 'N'} "
            f"| `{_md_escape(row['xerj_top1'], 50)}` "
            f"| `{_md_escape(row['coderag_top1'], 50)}` |"
        )

    if report.misses:
        lines.extend(
            [
                "",
                f"## Misses (xerj top-1 not in CodeRAG top-3: {len(report.misses)})",
                "",
            ]
        )
        for miss in report.misses[:50]:
            lines.append(
                f"- **[{miss['mode']}]** `{miss['repo'] or '<all>'}` "
                f"`{_md_escape(miss['query'], 80)}` (hit@10={miss['hit_at_10']}) — "
                f"xerj={miss['xerj_top3'][:2]} vs cr={miss['coderag_top3'][:2]}"
            )

    lines.append("")
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Replay historical xerj MCP queries against CodeRAG indexes."
    )
    parser.add_argument(
        "--label",
        default="baseline",
        help="Output label for bench/results/replay-<label>.*",
    )
    parser.add_argument(
        "--claude-logs",
        type=Path,
        default=Path.home() / ".claude/projects",
        help="Directory containing Claude Code *.jsonl session logs",
    )
    parser.add_argument(
        "--xerj-data",
        type=Path,
        default=Path.home() / "Projects/xerj-data-neural",
        help="Directory containing xerj ax-* index folders",
    )
    parser.add_argument(
        "--extra-queries",
        type=Path,
        default=None,
        help="Optional JSONL file of additional queries",
    )
    parser.add_argument(
        "--mode",
        choices=("all", "lexical", "hybrid", "def"),
        default="all",
        help="Filter queries by mode",
    )
    parser.add_argument("--limit", type=int, default=10, help="Result limit per query")
    parser.add_argument(
        "--sample",
        type=int,
        default=30,
        help="Stratified sample size for MD report",
    )
    parser.add_argument(
        "--no-embed",
        action="store_true",
        help="Skip hybrid queries when no embedder is available",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    cfg = load_config()
    overlapping = discover_overlapping_repos(cfg.data_dir, args.xerj_data)
    queries, stats = extract_queries_from_logs(args.claude_logs, overlapping)
    if args.extra_queries is not None:
        queries = merge_queries(queries, load_extra_queries(args.extra_queries))
    if args.mode != "all":
        queries = [q for q in queries if q.mode == args.mode]

    with Searcher(cfg) as searcher:
        outcomes = run_replay(queries, searcher, limit=args.limit, no_embed=args.no_embed)

    report = build_report(
        label=args.label,
        mode_filter=args.mode,
        limit=args.limit,
        no_embed=args.no_embed,
        overlapping_repos=overlapping,
        extraction=stats,
        outcomes=outcomes,
        sample_size=args.sample,
    )

    out_dir = Path(__file__).resolve().parent / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"replay-{args.label}.json"
    md_path = out_dir / f"replay-{args.label}.md"
    json_path.write_text(json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")

    m = report.overall
    print(
        f"Replayed {m['n']} queries -> {json_path} & {md_path} "
        f"(hit@1={m['hit@1']:.1%}, hit@3={m['hit@3']:.1%}, "
        f"hit@10={m['hit@10']:.1%}, mrr@10={m['mrr@10']:.3f})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
