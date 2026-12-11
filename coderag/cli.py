from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from contextlib import ExitStack, suppress
from pathlib import Path

import httpx

from coderag.config import Config, ConfigError, embed_api_key, load_config
from coderag.embed import Embedder
from coderag.embed_server import run as run_embed_server
from coderag.ignore import Ignorer
from coderag.indexer import (
    IndexerError,
    IndexStats,
    discover_repos,
    index_repo,
)
from coderag.store import StoreError, list_index_files, read_index_meta

NOT_IMPLEMENTED = ("search", "bench")


def _server_status(cfg: Config) -> list[str]:
    key = embed_api_key(cfg.embed)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    lines = []
    for url in cfg.embed.urls:
        try:
            r = httpx.get(url.rstrip("/") + "/models", headers=headers, timeout=3.0)
            state = "up" if r.status_code < 500 else f"HTTP {r.status_code}"
        except httpx.HTTPError as e:
            state = f"unreachable ({type(e).__name__})"
        lines.append(f"embed server {url}: {state}")
    return lines


def _size(path: Path) -> int:
    total = 0
    for suffix in ("", "-wal"):
        with suppress(OSError):
            total += Path(str(path) + suffix).stat().st_size
    return total


def _status() -> int:
    cfg = load_config()
    print(f"data dir: {cfg.data_dir}")
    files = list_index_files(cfg.data_dir) if cfg.data_dir.is_dir() else []
    if not files:
        print("no indexes")
    for f in files:
        m = read_index_meta(f.path)
        model = f"{m['embed_model']}/{m['embed_dim']}" if "embed_dim" in m else "-"
        print(
            f"{f.path.stem}\t{f.path.name}\tfiles {m.get('files', '-')}"
            f"\tchunks {m.get('chunks', '-')}\tsymbols {m.get('symbols', '-')}"
            f"\tvectors {m.get('vectors', '-')}\tpending {m.get('pending', '-')}"
            f"\tmodel {model}\tindexed {m.get('last_indexed_at', '-')}"
            f"\t{_size(f.path)} bytes\tschema v{f.schema_version or '?'}"
        )
    for line in _server_status(cfg):
        print(line)
    return 0


def _resolve_repos(cfg: Config, names: Sequence[str], all_: bool) -> list[Path]:
    ignorer = Ignorer(cfg)
    if all_:
        return discover_repos(cfg, ignorer)
    repos = []
    for n in names:
        is_path = "/" in n or n.startswith(("~", "."))
        repo = (Path(n).expanduser() if is_path else cfg.projects_root / n).resolve()
        if not repo.is_dir():
            raise IndexerError(f"{n}: not a directory (looked at {repo})")
        if repo.parent == cfg.projects_root.resolve() and ignorer.repo_excluded(repo.name):
            raise IndexerError(f"{repo.name}: excluded by {cfg.ignore_file}")
        repos.append(repo)
    return repos


class _Progress:
    """One updating line on a tty; nothing between the per-repo summaries otherwise."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.tty = sys.stderr.isatty()

    def __call__(self, phase: str, done: int, total: int) -> None:
        if self.tty:
            print(f"\r{self.name}: {phase} {done}/{total}\033[K", end="", file=sys.stderr)

    def clear(self) -> None:
        if self.tty:
            print("\r\033[K", end="", file=sys.stderr)


def _summary(name: str, s: IndexStats) -> str:
    out = (
        f"{name}: {s.files_seen} files ({s.files_changed} changed, {s.files_deleted} deleted,"
        f" {s.files_skipped} skipped), {s.chunks} chunks, {s.symbols} symbols,"
        f" keyword {s.keyword_s:.1f}s"
    )
    if s.embedded:
        rate = s.embedded / s.embed_s if s.embed_s else 0.0
        out += f"; embedded {s.embedded} in {s.embed_s:.1f}s ({rate:.0f} texts/s)"
    if s.pending:
        out += f"; {s.pending} pending"
    return out + f" [{s.seconds:.1f}s]"


def _index(args: argparse.Namespace) -> int:
    cfg = load_config()
    if not args.repos and not args.all:
        print("coderag index: name a repo or pass --all", file=sys.stderr)
        return 2
    repos = _resolve_repos(cfg, args.repos, args.all)
    embed = not args.no_embed
    failed = False
    with ExitStack() as stack:
        embedder = stack.enter_context(Embedder(cfg.embed)) if embed else None
        ignorer = Ignorer(cfg)
        for repo in repos:
            progress = _Progress(repo.name)
            try:
                s = index_repo(
                    cfg,
                    repo,
                    fresh=args.fresh,
                    embed=embed,
                    embedder=embedder,
                    progress=progress,
                    ignorer=ignorer,
                )
            except (IndexerError, StoreError) as e:
                progress.clear()
                print(f"{repo.name}: {e}", file=sys.stderr)
                failed = True
                continue
            progress.clear()
            print(_summary(repo.name, s), flush=True)
            if s.embed_unavailable and embed:
                print("embedder unavailable: skipping embeddings, chunks stay pending")
                embed = False
    return 1 if failed else 0


def _watch() -> int:
    from coderag.watch import run

    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    for noisy in ("httpx", "watchfiles"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return run(load_config())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="coderag", description="Local code RAG.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in NOT_IMPLEMENTED:
        sub.add_parser(name, help=f"{name} (not implemented yet)")
    ix = sub.add_parser("index", help="index repos (incremental unless --fresh)")
    ix.add_argument("repos", nargs="*", help="repo names under the projects root, or paths")
    ix.add_argument("--all", action="store_true", help="every repo under the projects root")
    ix.add_argument("--fresh", action="store_true", help="drop the index and rebuild it")
    ix.add_argument("--no-embed", action="store_true", help="keyword index only")
    sub.add_parser("watch", help="keep all indexes current (inotify)")
    sub.add_parser("status", help="show every index and whether the embed server answers")
    es = sub.add_parser("embed-server", help="run llama-server as the embedder")
    es.add_argument("--download-only", action="store_true", help="fetch the model and exit")
    es.add_argument("--print-cmd", action="store_true", help="print the command and exit")
    args = parser.parse_args(argv)
    if args.command in NOT_IMPLEMENTED:
        print(f"coderag {args.command}: not implemented yet", file=sys.stderr)
        return 2
    try:
        if args.command == "embed-server":
            return run_embed_server(
                load_config(), download_only=args.download_only, print_cmd=args.print_cmd
            )
        if args.command == "index":
            return _index(args)
        if args.command == "watch":
            return _watch()
        return _status()
    except (ConfigError, IndexerError, StoreError) as e:
        print(f"coderag: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
