"""Keyword indexing of one repo, then embedding of the chunks that have no vector yet."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from coderag import osutil
from coderag.chunker import chunk_file
from coderag.config import Config
from coderag.embed import Embedder, EmbedUnavailable
from coderag.ignore import Ignorer, looks_binary
from coderag.store import Store, StoreError, open_store, read_index_meta, slugify

log = logging.getLogger(__name__)

Progress = Callable[[str, int, int], None]  # (phase: "keyword" | "embed", done, total)

TX_FILES = 200  # files per write transaction
EMBED_ROUND = 512  # chunks per embedding round; each round is committed


class IndexerError(RuntimeError):
    pass


class IndexLocked(IndexerError):
    """Another process is writing this repo's index."""


@dataclass(slots=True)
class IndexStats:
    files_seen: int = 0
    files_changed: int = 0
    files_deleted: int = 0
    files_skipped: int = 0  # unreadable, binary or too large
    chunks: int = 0  # chunks written in this run
    symbols: int = 0
    embedded: int = 0
    pending: int = 0  # chunks still without a vector at the end
    embed_unavailable: bool = False
    keyword_s: float = 0.0
    embed_s: float = 0.0
    seconds: float = 0.0


@dataclass(slots=True, frozen=True)
class PruneEntry:
    name: str
    path: Path
    reason: str


def _is_under_root(repo: Path, root: Path) -> bool:
    parent = repo.parent
    real_root = root.resolve()
    candidates = (root,) if real_root == root else (root, real_root)
    if parent in candidates:
        return True
    if sys.platform == "win32":
        norm_parent = os.path.normcase(str(parent))
        return any(norm_parent == os.path.normcase(str(r)) for r in candidates)
    return False


def discover_repos(cfg: Config, ignorer: Ignorer | None = None) -> list[Path]:
    ignorer = ignorer or Ignorer(cfg)
    try:
        entries = sorted(os.scandir(cfg.projects_root), key=lambda e: e.name)
    except OSError:
        return []
    return [
        Path(e.path)
        for e in entries
        if e.is_dir() and not e.name.startswith(".") and not ignorer.repo_excluded(e.name)
    ]


def index_path(cfg: Config, repo: Path) -> Path:
    return cfg.data_dir / f"{slugify(repo.name)}.sqlite"


@contextmanager
def repo_lock(cfg: Config, repo: Path, *, wait: bool = True) -> Iterator[None]:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cfg.data_dir / f"{slugify(repo.name)}.lock"
    with open(lock_path, "a") as fh:
        try:
            osutil.lock(fh, wait=wait)
        except BlockingIOError:
            raise IndexLocked(f"{repo.name}: another coderag process is indexing it") from None
        try:
            yield
        finally:
            osutil.unlock(fh)


def embed_text(path: str, start: int, end: int, symbol: str, text: str) -> str:
    """What gets embedded for a chunk; search embeds queries against this same shape."""
    header = f"{path}:{start}-{end}"
    if symbol:
        header += f" {symbol}"
    return f"{header}\n{text}"


def _remove_index(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def prune_indexes(
    cfg: Config,
    *,
    include_excluded: bool = False,
    dry_run: bool = False,
    wait: bool = True,
    ignorer: Ignorer | None = None,
    only_under_root: bool = False,
) -> list[PruneEntry]:
    if not cfg.data_dir.is_dir():
        return []
    ignorer = ignorer or Ignorer(cfg)
    root_exists = cfg.projects_root.is_dir()
    pruned: list[PruneEntry] = []
    for p in sorted(cfg.data_dir.glob("*.sqlite")):
        meta = read_index_meta(p)
        raw = meta.get("repo_path")
        if not raw:
            continue
        repo = Path(raw)
        under_root = _is_under_root(repo, cfg.projects_root)
        if only_under_root and not under_root:
            continue
        if under_root and not root_exists:
            continue  # never wipe indexes when projects_root is missing or unmounted
        if not repo.is_dir():
            reason = "missing"
        elif include_excluded and under_root and ignorer.repo_excluded(repo.name):
            reason = "excluded"
        else:
            continue
        if not dry_run:
            try:
                with repo_lock(cfg, repo, wait=wait):
                    if reason == "missing" and repo.is_dir():
                        continue
                    _remove_index(p)
            except IndexLocked:
                log.info("%s: index busy, skipping prune", repo.name)
                continue
        pruned.append(PruneEntry(name=repo.name, path=p, reason=reason))
    return pruned


def remove_repo_index(cfg: Config, name: str, *, wait: bool = False) -> Path | None:
    if not cfg.projects_root.is_dir():
        return None
    repo = cfg.projects_root / name
    if repo.is_dir():
        return None
    path = index_path(cfg, repo)
    if not path.exists():
        return None
    with repo_lock(cfg, repo, wait=wait):
        if repo.is_dir():
            return None
        _remove_index(path)
    return path


def _forget(store: Store, rel: str, stats: IndexStats) -> None:
    if store.delete_file(rel):
        stats.files_deleted += 1


def _index_file(
    cfg: Config,
    store: Store,
    repo: Path,
    rel: str,
    known: tuple[float, int, str] | None,
    stats: IndexStats,
) -> None:
    """Bring one file's rows in line with the work tree. `known` = (mtime, size, sha256)."""
    full = repo / rel
    try:
        st = os.stat(full)
    except OSError:
        if known:
            _forget(store, rel, stats)
        else:
            stats.files_skipped += 1
        return
    if known and known[0] == st.st_mtime and known[1] == st.st_size:
        return
    if st.st_size > cfg.max_file_bytes:
        stats.files_skipped += 1
        if known:
            _forget(store, rel, stats)
        return
    try:
        data = full.read_bytes()
    except OSError:
        stats.files_skipped += 1
        if known:
            _forget(store, rel, stats)
        return
    if looks_binary(data):
        stats.files_skipped += 1
        if known:
            _forget(store, rel, stats)
        return
    digest = hashlib.sha256(data).hexdigest()
    if known and known[2] == digest:
        store.touch_file(rel, st.st_mtime, st.st_size)
        return
    try:
        result = chunk_file(rel, data.decode("utf-8", errors="replace"))
    except Exception:  # one pathological file must not block the whole repo
        log.warning("%s/%s: chunking failed, skipped", repo.name, rel, exc_info=True)
        stats.files_skipped += 1
        return
    with store.tx():
        file_id = store.upsert_file(rel, st.st_mtime, st.st_size, digest, result.lang or "")
        ids = store.insert_chunks(file_id, result.chunks)
        symbols = []
        for sym, idx in result.symbols:
            sym.chunk_id = ids[idx]
            symbols.append(sym)
        store.insert_symbols(file_id, symbols)
    stats.files_changed += 1
    stats.chunks += len(result.chunks)
    stats.symbols += len(symbols)


def _batches(items: list[str], size: int) -> Iterator[list[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _finish_meta(store: Store, repo: Path, stats: IndexStats) -> None:
    stats.pending = store.count_missing_vectors()
    with store.tx():
        store.set_meta("last_indexed_at", datetime.now(UTC).isoformat(timespec="seconds"))
        store.set_meta("repo_path", str(repo))
        store.set_meta("files", str(store.count("files")))
        store.set_meta("chunks", str(store.count("chunks")))
        store.set_meta("symbols", str(store.count("symbols")))
        store.set_meta("vectors", str(store.count_vectors()))
        store.set_meta("pending", str(stats.pending))


def _embed_phase(
    cfg: Config,
    store: Store,
    repo: Path,
    embedder: Embedder,
    stats: IndexStats,
    progress: Progress | None,
) -> None:
    start = time.monotonic()
    try:
        _embed_rounds(store, repo, embedder, stats, progress)
    except EmbedUnavailable as e:
        stats.embed_unavailable = True
        log.warning("%s: embedder unavailable, embeddings stay pending (%s)", repo.name, e)
    stats.embed_s += time.monotonic() - start


def _embed_rounds(
    store: Store,
    repo: Path,
    embedder: Embedder,
    stats: IndexStats,
    progress: Progress | None,
) -> None:
    total = store.count_missing_vectors()
    if total == 0:
        return
    model, dim = embedder.probe()
    try:
        store.ensure_vectors(model, dim)
    except StoreError as e:
        raise IndexerError(f"{e} (run `coderag index {repo.name} --fresh`)") from e
    # Fallback backends are checked against this vector (see Embedder._verify).
    if (stored := store.get_meta("probe_vector")) is None and embedder.probe_vector:
        store.set_meta("probe_vector", json.dumps(embedder.probe_vector))
    elif stored:
        with suppress(ValueError):
            embedder.set_reference_probe(json.loads(stored))
    done = 0
    while done < total and (rows := store.chunks_missing_vectors(EMBED_ROUND)):
        texts = [
            embed_text(r["path"], r["start_line"], r["end_line"], r["symbol"], r["text"])
            for r in rows
        ]
        vectors = embedder.embed_with_cache(store, texts)
        store.insert_vectors(model, [(r["id"], v) for r, v in zip(rows, vectors, strict=True)])
        done += len(rows)
        stats.embedded += len(rows)
        if progress:
            progress("embed", done, total)


def _run_embed(
    cfg: Config,
    store: Store,
    repo: Path,
    embedder: Embedder | None,
    embed: bool,
    stats: IndexStats,
    progress: Progress | None,
) -> None:
    if not embed:
        return
    if embedder is None:
        with Embedder(cfg.embed, data_dir=cfg.data_dir) as own:
            _embed_phase(cfg, store, repo, own, stats, progress)
    else:
        _embed_phase(cfg, store, repo, embedder, stats, progress)


def index_repo(
    cfg: Config,
    repo: Path,
    *,
    fresh: bool = False,
    embed: bool = True,
    embedder: Embedder | None = None,
    progress: Progress | None = None,
    wait: bool = True,
    ignorer: Ignorer | None = None,
) -> IndexStats:
    started = time.monotonic()
    ignorer = ignorer or Ignorer(cfg)
    stats = IndexStats()
    with repo_lock(cfg, repo, wait=wait):
        path = index_path(cfg, repo)
        if fresh:
            _remove_index(path)
        with open_store(path) as store:
            candidates = ignorer.candidate_files(repo)
            known = store.file_states()
            stats.files_seen = len(candidates)
            for rel in sorted(known.keys() - set(candidates)):
                _forget(store, rel, stats)
            for n, batch in enumerate(_batches(candidates, TX_FILES)):
                with store.tx():
                    for rel in batch:
                        _index_file(cfg, store, repo, rel, known.get(rel), stats)
                if progress:
                    progress("keyword", min((n + 1) * TX_FILES, len(candidates)), len(candidates))
            stats.keyword_s = time.monotonic() - started
            _finish_meta(store, repo, stats)
            _run_embed(cfg, store, repo, embedder, embed, stats, progress)
            _finish_meta(store, repo, stats)
    stats.seconds = time.monotonic() - started
    return stats


def index_paths(
    cfg: Config,
    repo: Path,
    relpaths: Iterable[str],
    embedder: Embedder | None,
    *,
    progress: Progress | None = None,
    wait: bool = True,
    ignorer: Ignorer | None = None,
) -> IndexStats:
    """Reindex just these files (watcher path); no embedder means keyword only."""
    started = time.monotonic()
    ignorer = ignorer or Ignorer(cfg)
    stats = IndexStats()
    rels = sorted(set(relpaths))
    with repo_lock(cfg, repo, wait=wait), open_store(index_path(cfg, repo)) as store:
        known = store.file_states()
        stats.files_seen = len(rels)
        with store.tx():
            for rel in rels:
                if ignorer.is_ignored(repo, rel):
                    if rel in known:
                        _forget(store, rel, stats)
                    stats.files_skipped += 1
                    continue
                _index_file(cfg, store, repo, rel, known.get(rel), stats)
        stats.keyword_s = time.monotonic() - started
        _finish_meta(store, repo, stats)
        if embedder is not None:
            _run_embed(cfg, store, repo, embedder, True, stats, progress)
            _finish_meta(store, repo, stats)
    stats.seconds = time.monotonic() - started
    return stats


def embed_repo(
    cfg: Config,
    repo: Path,
    embedder: Embedder,
    *,
    progress: Progress | None = None,
    wait: bool = True,
) -> IndexStats:
    """Embedding phase only (watcher start-up and its retry of pending chunks)."""
    started = time.monotonic()
    stats = IndexStats()
    with repo_lock(cfg, repo, wait=wait), open_store(index_path(cfg, repo)) as store:
        _run_embed(cfg, store, repo, embedder, True, stats, progress)
        _finish_meta(store, repo, stats)
    stats.embed_s = stats.seconds = time.monotonic() - started
    return stats
