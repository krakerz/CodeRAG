"""inotify watcher: keeps every repo's index current and retries pending embeddings."""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from watchfiles import Change, watch

from coderag import updatecheck
from coderag.config import Config
from coderag.embed import Embedder
from coderag.ignore import Ignorer
from coderag.indexer import (
    IndexLocked,
    IndexStats,
    discover_repos,
    embed_repo,
    index_paths,
    index_repo,
    prune_indexes,
    remove_repo_index,
)

log = logging.getLogger(__name__)

DEBOUNCE_MS = 1500
TICK_MS = 5000  # wake-up when idle: stop requests, lock retries, pending-embedding retries
PENDING_RETRY_S = 300.0


@dataclass(slots=True)
class Plan:
    reindex: dict[str, set[str]] = field(default_factory=dict)  # repo name -> relpaths
    rescan: set[str] = field(default_factory=set)  # repos needing a full incremental pass
    new_repos: set[str] = field(default_factory=set)
    removed_repos: set[str] = field(default_factory=set)
    rescan_all: bool = False

    def __bool__(self) -> bool:
        return bool(
            self.reindex or self.rescan or self.new_repos or self.removed_repos or self.rescan_all
        )


def _roots(root: Path) -> tuple[Path, ...]:
    """The root and its realpath (FSEvents reports /private/var/... for /var/...)."""
    real = root.resolve()
    return (root,) if real == root else (root, real)


def _rel_parts(path: Path, roots: tuple[Path, ...]) -> tuple[str, ...] | None:
    """`path` relative to the first matching root; None when outside all of them."""
    for r in roots:
        try:
            return path.relative_to(r).parts
        except ValueError:
            pass
    if sys.platform == "win32":  # drive-letter and folder case may differ
        for r in roots:
            pp, rp = path.parts, r.parts
            if len(pp) >= len(rp) and all(
                os.path.normcase(a) == os.path.normcase(b) for a, b in zip(pp, rp, strict=False)
            ):
                return pp[len(rp) :]
    return None


def plan_events(
    changes: Iterable[tuple[Change, str]],
    root: Path,
    known: set[str],
    *,
    is_dir: Callable[[str], bool],
    excluded: Callable[[str], bool],
    ignored: Callable[[str, str], bool],
    ignore_file: Path | None = None,
) -> Plan:
    """Turn raw file events into per-repo actions. Pure apart from the callbacks."""
    plan = Plan()
    roots = _roots(root)
    for change, raw in changes:
        path = Path(raw)
        if ignore_file is not None and path == ignore_file:
            plan.rescan_all = True
            continue
        parts = _rel_parts(path, roots)
        if parts is None:
            continue
        if not parts:
            continue
        name = parts[0]
        if len(parts) == 1:
            if change is Change.deleted and name in known:
                plan.removed_repos.add(name)
            elif (
                name not in known
                and change is not Change.deleted
                and not name.startswith(".")
                and not excluded(name)
                and is_dir(name)
            ):
                plan.new_repos.add(name)
            continue
        if name.startswith(".") or excluded(name):
            continue
        if name not in known:
            if is_dir(name):
                plan.new_repos.add(name)
            continue
        rel = "/".join(parts[1:])
        if ignored(name, rel):
            continue
        if parts[-1] == ".gitignore":
            plan.rescan.add(name)
        plan.reindex.setdefault(name, set()).add(rel)
    # A rescan covers its repo's individual paths; a new repo is indexed whole; removed drops both.
    plan.rescan -= plan.removed_repos
    for name in plan.rescan | plan.new_repos | plan.removed_repos:
        plan.reindex.pop(name, None)
    return plan


def make_filter(cfg: Config, ignorer: Ignorer) -> Callable[[Change, str], bool]:
    """Early drop of events in ignored paths, before they reach the planner."""
    root = cfg.projects_root
    roots = _roots(root)

    def accept(change: Change, raw: str) -> bool:
        path = Path(raw)
        if path == cfg.ignore_file:
            return True
        parts = _rel_parts(path, roots)
        if parts is None:
            return False
        if not parts:
            return True
        if parts[0].startswith("."):
            return False
        if len(parts) <= 1:
            return True
        if ignorer.repo_excluded(parts[0]):
            return False
        return not ignorer.is_ignored(root / parts[0], "/".join(parts[1:]), is_dir=path.is_dir())

    return accept


class Watcher:
    def __init__(self, cfg: Config, embedder: Embedder, stop: threading.Event) -> None:
        self.cfg = cfg
        self.embedder = embedder
        self.stop = stop
        self.ignorer = Ignorer(cfg)
        self.repos: dict[str, Path] = {}
        self.pending: dict[str, int] = {}  # repo name -> chunks without a vector
        self.retry: set[str] = set()  # repos whose index was locked: full pass next tick
        self.last_pending_retry = time.monotonic()

    def _log_stats(self, name: str, what: str, s: IndexStats) -> None:
        log.info(
            "%s: %s, %d files changed, %d deleted, %d chunks, %d embedded, %d pending, %d ms",
            name,
            what,
            s.files_changed,
            s.files_deleted,
            s.chunks,
            s.embedded,
            s.pending,
            int(s.seconds * 1000),
        )
        self.pending[name] = s.pending

    def catch_up(self) -> None:
        """Keyword phase for every repo first, then embeddings, so search works early."""
        if self.cfg.projects_root.is_dir():
            for entry in prune_indexes(
                self.cfg,
                include_excluded=False,
                only_under_root=True,
                wait=False,
                ignorer=self.ignorer,
            ):
                self.pending.pop(entry.name, None)
                self.retry.discard(entry.name)
                log.info("%s: directory missing, index pruned", entry.name)
        repos = discover_repos(self.cfg, self.ignorer)
        self.repos = {r.name: r for r in repos}
        for repo in repos:
            if self.stop.is_set():
                return
            self._guard(repo.name, "catch-up", lambda r=repo: self._full(r, embed=False))
        self.embed_pending(list(self.repos))

    def _full(self, repo: Path, *, embed: bool) -> IndexStats:
        return index_repo(
            self.cfg,
            repo,
            embed=embed,
            embedder=self.embedder,
            wait=False,
            ignorer=self.ignorer,
        )

    def _guard(self, name: str, what: str, fn: Callable[[], IndexStats]) -> None:
        try:
            self._log_stats(name, what, fn())
        except IndexLocked:
            log.info("%s: index busy, retrying later", name)
            self.retry.add(name)
        except Exception:  # keep watching whatever one repo does
            log.exception("%s: %s failed", name, what)

    def embed_pending(self, names: Iterable[str]) -> None:
        for name in names:
            if self.stop.is_set():
                return
            repo = self.repos.get(name)
            if repo is None or self.pending.get(name, 1) == 0:
                continue
            try:
                s = embed_repo(self.cfg, repo, self.embedder, wait=False)
            except IndexLocked:
                continue
            except Exception:
                log.exception("%s: embedding failed", name)
                continue
            self._log_stats(name, "embed", s)
            if s.embed_unavailable:
                log.warning("embedder unavailable, will retry in %d s", PENDING_RETRY_S)
                return

    def apply(self, plan: Plan) -> None:
        if plan.rescan_all:
            self.catch_up()
        for name in sorted(plan.removed_repos):
            self.repos.pop(name, None)
            self.pending.pop(name, None)
            self.retry.discard(name)
            try:
                removed = remove_repo_index(self.cfg, name, wait=False)
            except IndexLocked:
                log.info("%s: directory removed, index busy; will prune on next scan", name)
            except Exception:
                log.exception("%s: prune failed", name)
            else:
                if removed is not None:
                    log.info("%s: directory removed, index pruned", name)
        for name in sorted(plan.new_repos):
            repo = self.cfg.projects_root / name
            self.repos[name] = repo
            self._guard(name, "new repo", lambda r=repo: self._full(r, embed=True))
        for name in sorted(plan.rescan):
            repo = self.repos[name]
            self._guard(name, "rescan", lambda r=repo: self._full(r, embed=True))
        for name, rels in sorted(plan.reindex.items()):
            self._reindex(name, rels)

    def _reindex(self, name: str, rels: set[str]) -> None:
        repo = self.repos[name]
        self._guard(
            name,
            "reindex",
            lambda: index_paths(
                self.cfg, repo, rels, self.embedder, wait=False, ignorer=self.ignorer
            ),
        )

    def retry_locked(self) -> None:
        names, self.retry = self.retry, set()
        for name in sorted(names & self.repos.keys()):
            self._guard(name, "retry", lambda r=self.repos[name]: self._full(r, embed=True))

    def events_to_plan(self, changes: set[tuple[Change, str]]) -> Plan:
        root = self.cfg.projects_root
        return plan_events(
            changes,
            root,
            set(self.repos),
            is_dir=lambda n: (root / n).is_dir(),
            excluded=self.ignorer.repo_excluded,
            ignored=lambda n, rel: self.ignorer.is_ignored(root / n, rel),
            ignore_file=self.cfg.ignore_file,
        )

    def run(self) -> None:
        self.catch_up()
        log.info("watching %s (%d repos)", self.cfg.projects_root, len(self.repos))
        flt = make_filter(self.cfg, self.ignorer)
        for changes in watch(
            self.cfg.projects_root,
            watch_filter=flt,
            debounce=DEBOUNCE_MS,
            rust_timeout=TICK_MS,
            yield_on_timeout=True,
            stop_event=self.stop,
            raise_interrupt=False,
        ):
            if self.stop.is_set():
                break
            if self.retry:
                self.retry_locked()
            if changes:
                self.apply(self.events_to_plan(changes))
            if time.monotonic() - self.last_pending_retry >= PENDING_RETRY_S:
                self.last_pending_retry = time.monotonic()
                self.embed_pending([n for n, p in self.pending.items() if p > 0])
        log.info("stopped")


def run(cfg: Config) -> int:
    stop = threading.Event()
    sigs = [signal.SIGTERM, signal.SIGINT]
    if hasattr(signal, "SIGBREAK"):  # Windows console close / Ctrl+Break
        sigs.append(signal.SIGBREAK)
    for sig in sigs:
        signal.signal(sig, lambda *_: stop.set())
    updatecheck.start_watch_thread(cfg, stop)
    with Embedder(cfg.embed, data_dir=cfg.data_dir) as embedder:
        Watcher(cfg, embedder, stop).run()
    return 0
