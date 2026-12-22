from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import shutil
import sys
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path

from coderag import bench as bench_cmd
from coderag import gain as gain_cmd
from coderag import init_cmd, llama_install, osutil, paths, updatecheck
from coderag import service as service_cmd
from coderag import update as update_cmd
from coderag.config import Config, ConfigError, load_config
from coderag.embed import Embedder, EmbedError
from coderag.embed_server import run as run_embed_server
from coderag.ignore import Ignorer
from coderag.indexer import (
    IndexerError,
    IndexStats,
    discover_repos,
    index_repo,
    prune_indexes,
)
from coderag.querylog import logged
from coderag.search import Searcher, SearchError, SearchResult, format_result
from coderag.status_ui import (
    SORT_FIELDS,
    collect_status_report,
    render_status_json,
    render_status_plain,
    render_status_tui,
    should_color,
)
from coderag.store import StoreError
from coderag.version import __version__


def _prune(args: argparse.Namespace) -> int:
    cfg = load_config()
    entries = prune_indexes(cfg, include_excluded=args.excluded, dry_run=args.dry_run)
    if not entries:
        print("nothing to prune")
        return 0
    verb = "would prune" if args.dry_run else "pruned"
    for entry in entries:
        print(f"{verb} {entry.name} ({entry.reason}): {entry.path.name}")
    return 0


def _status(args: argparse.Namespace) -> int:
    cfg = load_config()
    report = collect_status_report(cfg, version=__version__, sort_by=args.sort)
    if args.plain:
        print(render_status_plain(report))
    elif args.json:
        print(render_status_json(report))
    else:
        width = shutil.get_terminal_size((100, 24)).columns
        print(render_status_tui(report, color=should_color(args.color), width=width))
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
        self.tty = sys.stderr.isatty() and osutil.enable_vt(sys.stderr)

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
        embedder = (
            stack.enter_context(Embedder(cfg.embed, data_dir=cfg.data_dir)) if embed else None
        )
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


def _search(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.WARNING, stream=sys.stderr, format="%(levelname)s %(message)s"
    )
    cfg = load_config()
    with Searcher(cfg) as searcher:
        runs = {
            "def": ("code_def", searcher.find_definition),
            "semantic": ("code_semantic", searcher.search_semantic),
            "hybrid": ("code_hybrid", searcher.search_hybrid),
            "lexical": ("code_search", searcher.search_lexical),
        }
        tool, fn = runs[args.mode]
        notes: list[str] = []

        def render(result: SearchResult) -> str:
            if not args.json:
                return format_result(result, args.mode)
            if result.note:
                notes.append(result.note)
            return json.dumps([dataclasses.asdict(h) for h in result.hits], indent=2)

        try:
            out = logged(
                cfg,
                source="cli",
                tool=tool,
                query=args.query,
                repo=args.repo,
                limit=args.limit,
                run=lambda: fn(args.query, args.repo, args.limit),
                render=render,
            )
        except (SearchError, EmbedError) as e:
            print(f"coderag search: {e}", file=sys.stderr)
            return 1
    print(out)
    for note in notes:
        print(note, file=sys.stderr)
    return 0


def _mcp(args: argparse.Namespace) -> int:
    from coderag import mcp_server

    if args.http:
        return mcp_server.run_http(args.host, args.port, args.allow_host)
    return mcp_server.run()


def _mcp_install(args: argparse.Namespace) -> int:
    from coderag import mcp_clients as mc

    if args.list or not args.client:
        for name, desc in mc.list_clients():
            print(f"{name:<15} {desc}")
        return 0 if args.list else 2
    try:
        r = mc.install(args.client, mc.coderag_command(), scope=args.scope, print_only=args.print)
    except mc.McpInstallError as e:
        print(f"coderag mcp-install: {e}", file=sys.stderr)
        return 1
    if r.status == "printed":
        if args.client == "claude-code":
            print(f"run: {r.snippet}")
        else:
            print(f"target: {r.target}\n{r.snippet}")
    elif r.status == "already":
        print(f"{args.client}: already configured ({r.target})")
    else:
        print(f"{args.client}: configured ({r.target}); restart the client")
    return 0


_LOG_ROLL_BYTES = 10 * 1024 * 1024


def _redirect_windowless(argv: Sequence[str]) -> None:
    """Send output to a log file when there is no console (the windowless coderag-svc.exe)."""
    # Without this, the first print() or log line would crash a service that has no stdout.
    if sys.stdout is not None and sys.stderr is not None:
        return
    command = next((a for a in argv if not a.startswith("-")), "coderag")
    log = paths.log_dir() / f"{command}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    if log.exists() and log.stat().st_size > _LOG_ROLL_BYTES:
        log.replace(log.with_name(log.name + ".1"))
    fh = open(log, "a", encoding="utf-8", buffering=1)  # noqa: SIM115 (lives as long as the process)
    sys.stdout = sys.stderr = fh


def main(argv: Sequence[str] | None = None) -> int:
    _redirect_windowless(sys.argv[1:] if argv is None else argv)
    osutil.force_utf8_output()
    parser = argparse.ArgumentParser(prog="coderag", description="Local code RAG.")
    parser.add_argument("--version", action="version", version=f"coderag {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    ix = sub.add_parser("index", help="index repos (incremental unless --fresh)")
    ix.add_argument("repos", nargs="*", help="repo names under the projects root, or paths")
    ix.add_argument("--all", action="store_true", help="every repo under the projects root")
    ix.add_argument("--fresh", action="store_true", help="drop the index and rebuild it")
    ix.add_argument("--no-embed", action="store_true", help="keyword index only")
    sp = sub.add_parser("search", help="search the indexes")
    sp.add_argument(
        "query", help="a name or phrase (lexical, def) or a question (semantic, hybrid)"
    )
    sp.add_argument("--repo", help="only this repo (name or slug)")
    sp.add_argument("--mode", choices=("lexical", "def", "semantic", "hybrid"), default="lexical")
    sp.add_argument("--limit", type=int, default=10)
    sp.add_argument("--json", action="store_true", help="print the hits as JSON")
    mc = sub.add_parser("mcp", help="run the MCP server (stdio, or Streamable HTTP with --http)")
    mc.add_argument("--http", action="store_true", help="serve http://HOST:PORT/mcp, not stdio")
    mc.add_argument(
        "--host", default="127.0.0.1", help="bind address with --http (default 127.0.0.1)"
    )
    mc.add_argument("--port", type=int, default=8184, help="port with --http (default 8184)")
    mc.add_argument(
        "--allow-host",
        action="append",
        default=[],
        metavar="NAME",
        help="extra Host header name to accept with --http (repeatable)",
    )
    mi = sub.add_parser("mcp-install", help="register the MCP server in an agent client")
    mi.add_argument("client", nargs="?", help="claude-code, codex, opencode, gemini-cli, ...")
    mi.add_argument("--list", action="store_true", help="list the supported clients")
    mi.add_argument("--print", action="store_true", help="show the config, write nothing")
    mi.add_argument("--scope", choices=("user", "project"), default="user")
    sub.add_parser("watch", help="keep all indexes current (file events)")
    pr = sub.add_parser("prune", help="remove indexes whose project folder no longer exists")
    pr.add_argument(
        "--excluded", action="store_true", help="also remove indexes excluded by the ignore file"
    )
    pr.add_argument(
        "--dry-run", action="store_true", help="show what would be removed without deleting"
    )
    st = sub.add_parser("status", help="show every index and whether the embed server answers")
    st_mode = st.add_mutually_exclusive_group()
    st_mode.add_argument("--plain", action="store_true", help="legacy tab-separated output")
    st_mode.add_argument("--json", action="store_true", help="print status as JSON")
    st_clr = st.add_mutually_exclusive_group()
    st_clr.add_argument(
        "--color", dest="color", action="store_true", default=None, help="force ANSI colors"
    )
    st_clr.add_argument(
        "--no-color", dest="color", action="store_false", help="disable ANSI colors"
    )
    st.add_argument(
        "--sort",
        choices=SORT_FIELDS,
        default="name",
        help="sort indexes by field (default: name)",
    )
    es = sub.add_parser("embed-server", help="run llama-server as the embedder")
    es.add_argument("--download-only", action="store_true", help="fetch the model and exit")
    es.add_argument("--print-cmd", action="store_true", help="print the command and exit")
    llama_install.add_parser(sub)
    update_cmd.add_parser(sub)
    bench_cmd.add_parser(sub)
    service_cmd.add_parser(sub)
    init_cmd.add_parser(sub)
    gain_cmd.add_parser(sub)
    args = parser.parse_args(argv)
    if not updatecheck.wants_check(args):
        return _dispatch(args)
    check = _start_update_check()
    try:
        return _dispatch(args)
    finally:
        _finish_update_check(check, notice=updatecheck.wants_notice(args))


def _start_update_check() -> updatecheck.BackgroundCheck | None:
    try:
        return updatecheck.start_background(load_config())
    except ConfigError:
        return None


def _finish_update_check(check: updatecheck.BackgroundCheck | None, *, notice: bool) -> None:
    if check is not None:
        check.join()
    if not notice or not sys.stderr.isatty():
        return
    try:
        notice = updatecheck.cli_notice(load_config())
    except ConfigError:
        return
    if notice:
        print(notice, file=sys.stderr)


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "init":
        return init_cmd.run(args)
    if args.command == "llama-install":
        return llama_install.run(args)
    if args.command == "update":
        return update_cmd.run(args)
    if args.command == "service":
        return service_cmd.run(args)
    if args.command == "bench":
        return bench_cmd.run(args)
    if args.command == "mcp-install":
        return _mcp_install(args)
    if args.command == "gain":
        return gain_cmd.run(args)
    try:
        if args.command == "embed-server":
            return run_embed_server(
                load_config(), download_only=args.download_only, print_cmd=args.print_cmd
            )
        if args.command == "index":
            return _index(args)
        if args.command == "watch":
            return _watch()
        if args.command == "prune":
            return _prune(args)
        if args.command == "search":
            return _search(args)
        if args.command == "mcp":
            return _mcp(args)
        return _status(args)
    except (ConfigError, IndexerError, StoreError) as e:
        print(f"coderag: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
