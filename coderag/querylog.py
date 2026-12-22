"""Append-only JSONL log of searches, read back by `coderag gain`."""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from coderag.config import Config
from coderag.search import Hit, SearchResult
from coderag.store import read_index_meta

log = logging.getLogger(__name__)

LOG_NAME = "query-log.jsonl"
ROTATED_NAME = "query-log.1.jsonl"
ROTATE_BYTES = 10 * 1024 * 1024

# data dir -> {repo name: repo root}; refreshed when a hit's repo isn't known yet.
_roots: dict[Path, dict[str, Path]] = {}


def log_path(data_dir: Path) -> Path:
    return data_dir / LOG_NAME


def _load_roots(data_dir: Path) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for p in sorted(data_dir.glob("*.sqlite")):
        rp = read_index_meta(p).get("repo_path")
        if rp:
            out[Path(rp).name] = Path(rp)
    _roots[data_dir] = out
    return out


def _file_chars(data_dir: Path, hits: list[Hit]) -> int:
    """Bytes of the distinct hit files on disk: what reading them instead would have cost."""
    roots = _roots.get(data_dir) or _load_roots(data_dir)
    total = 0
    for repo, path in {(h.repo, h.path) for h in hits}:
        if repo not in roots:
            roots = _load_roots(data_dir)
        root = roots.get(repo)
        try:
            if root:
                total += (root / path).stat().st_size
        except OSError:
            pass
    return total


def _append(path: Path, line: str, rotate_bytes: int = ROTATE_BYTES) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.stat().st_size >= rotate_bytes:
            os.replace(path, path.with_name(ROTATED_NAME))
    except FileNotFoundError:
        pass
    # One O_APPEND write per line: concurrent MCP processes can't interleave inside a line.
    # O_BINARY: Windows would otherwise write \r\n.
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o644)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


def record(
    cfg: Config,
    *,
    source: str,
    tool: str,
    query: str,
    repo: str | None,
    limit: int,
    started: float,
    result: SearchResult | None = None,
    returned_chars: int = 0,
    error: str | None = None,
) -> None:
    """Append one entry; never raises, the search must not suffer from its log."""
    if not cfg.query_log:
        return
    try:
        hits = result.hits if result else []
        entry = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "tool": tool,
            "query": query,
            "repo": repo,
            "limit": limit,
            "hits": len(hits),
            "files": len({(h.repo, h.path) for h in hits}),
            "returned_chars": returned_chars,
            "file_chars": _file_chars(cfg.data_dir, hits) if hits else 0,
            "latency_ms": round((time.monotonic() - started) * 1000),
            "degraded": bool(result and result.degraded),
            "error": error,
            "source": source,
        }
        _append(log_path(cfg.data_dir), json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        log.debug("query log write failed: %s", e)


def logged(
    cfg: Config,
    *,
    source: str,
    tool: str,
    query: str,
    repo: str | None,
    limit: int,
    run: Callable[[], SearchResult],
    render: Callable[[SearchResult], str],
) -> str:
    """Run a search, render it and log the call (errors too, then re-raised)."""
    started = time.monotonic()
    try:
        result = run()
        text = render(result)
    except Exception as e:
        record(
            cfg,
            source=source,
            tool=tool,
            query=query,
            repo=repo,
            limit=limit,
            started=started,
            error=str(e) or type(e).__name__,
        )
        raise
    record(
        cfg,
        source=source,
        tool=tool,
        query=query,
        repo=repo,
        limit=limit,
        started=started,
        result=result,
        returned_chars=len(text),
    )
    return text
