"""MCP server (stdio) exposing the search modes to coding agents."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from coderag.config import Config, load_config
from coderag.embed import Embedder, EmbedError
from coderag.querylog import logged
from coderag.search import (
    Searcher,
    SearchError,
    SearchResult,
    format_result,
    format_status,
)
from coderag.store import StoreError
from coderag.updatecheck import update_notice

log = logging.getLogger(__name__)

INSTRUCTIONS = (
    "Search the user's local code (one index per repo under ~/Projects). Use code_def for"
    " 'where is X defined', code_search for a known name or exact phrase, code_hybrid for a"
    " description or question. Results are passages with repo/path:line, not whole files;"
    " read the file for more."
)

_FORMAT = (
    "Returns a header line (hit count, degraded note) and one block per hit: "
    "`<repo>/<path>:<line> [<kind> <symbol>] (lines a-b)` followed by the passage in a fenced "
    "block. `repo` limits the search to one repo (name, any case); `limit` is the number of hits."
)

SEARCH_DOC = (
    "Keyword code search, definition-first: for a single identifier (`ProviderNames`, "
    "`Store.upsert_file`, `std::fs`) the defining chunks come first, then BM25 matches over code, "
    "paths and symbol names. Use it when you know a name or an exact phrase (quote a phrase with "
    "double quotes). Several words must all match, else any. " + _FORMAT
)
DEF_DOC = (
    "Where is a symbol (function, class, method, type, const) defined? Exact name first, then "
    "case-insensitive, then prefix; qualified names like `Store.upsert_file` match their last "
    "segment. Only the symbol table is searched, so it never returns usages. " + _FORMAT
)
HYBRID_DOC = (
    "Meaning-based code search for a description or a question ('how are binary files skipped', "
    "'where do we retry failed requests'): fuses keyword (BM25) and embedding results with "
    "reciprocal rank fusion, and boosts definitions of code names mentioned in the question. If "
    "the embedding server is unreachable it falls back to keyword results and says so in the "
    "header. " + _FORMAT
)
STATUS_DOC = (
    "Per-repo index status: files, chunks, symbols, vectors, pending embeddings, model, last "
    "indexed time, and whether the embedding server answers. Use it to check that a repo is "
    "indexed and how fresh it is."
)


_Boot = tuple[str, tuple[int, int, int]]  # frozen exe path + (st_ino, st_mtime_ns, st_size)
_reconnect_logged = False
_new_version: str | None = None


def _exe_id(path: str) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def boot_snapshot() -> _Boot | None:
    """Frozen builds only: `coderag update` swaps the install under a running server."""
    if not getattr(sys, "frozen", False):
        return None
    path = os.path.realpath(sys.executable)
    ident = _exe_id(path)
    return (path, ident) if ident else None


def _replaced(boot: _Boot | None) -> bool:
    return boot is not None and _exe_id(boot[0]) != boot[1]


def _new_build_version(path: str) -> str:
    """The new build's version, asked once of the executable; 'a new build' if that fails."""
    global _new_version
    if _new_version is None:
        _new_version = "a new build"
        try:
            out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=5)
            if m := re.search(r"\d+\.\d+\.\d+\S*", out.stdout):
                _new_version = m.group(0)
        except (OSError, subprocess.SubprocessError):
            pass
    return _new_version


def _reconnect_error(boot: _Boot) -> ToolError:
    global _reconnect_logged
    if not _reconnect_logged:
        _reconnect_logged = True
        log.warning("coderag was updated since this MCP server started; it needs a reconnect")
    msg = (
        f"coderag was updated (now {_new_build_version(boot[0])}) since this MCP server started;"
        " reconnect it (Claude Code: /mcp -> coderag -> reconnect, or restart the session)"
    )
    return ToolError(msg)


def _guarded[T](fn: Callable[[], T], boot: _Boot | None = None) -> T:
    if boot is not None and _replaced(boot):
        raise _reconnect_error(boot)
    try:
        return fn()
    except ToolError:
        raise
    except (SearchError, StoreError, EmbedError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:  # never crash the server: the agent reads the message instead
        # A lazy import from a swapped install fails as zlib/ImportError: only blame the update
        # when the executable really changed, a genuine import bug keeps its own message.
        if _replaced(boot):
            raise _reconnect_error(boot) from e
        log.warning("tool failed: %s", e, exc_info=True)
        raise ToolError(str(e) or type(e).__name__) from e


class CodeRagTools:
    """The four tools as plain methods, so tests can call them without a client."""

    def __init__(
        self,
        cfg: Config | None = None,
        embedder: Embedder | None = None,
        source: str = "mcp-stdio",
    ) -> None:
        self.cfg = cfg or load_config()
        self.source = source
        self.boot = boot_snapshot()
        # Created lazily by the Searcher, once, and kept for the server's lifetime.
        self.searcher = Searcher(self.cfg, embedder)

    def code_search(self, query: str, repo: str | None = None, limit: int = 10) -> str:
        run = lambda: self.searcher.search_lexical(query, repo, limit)  # noqa: E731
        return self._run(run, "lexical", "code_search", query, repo, limit)

    def code_def(self, symbol: str, repo: str | None = None, limit: int = 10) -> str:
        run = lambda: self.searcher.find_definition(symbol, repo, limit)  # noqa: E731
        return self._run(run, "def", "code_def", symbol, repo, limit)

    def code_hybrid(self, question: str, repo: str | None = None, limit: int = 10) -> str:
        run = lambda: self.searcher.search_hybrid(question, repo, limit)  # noqa: E731
        return self._run(run, "hybrid", "code_hybrid", question, repo, limit)

    def code_status(self) -> str:
        def status() -> str:
            text = format_status(self.searcher.status())
            notice = update_notice(self.cfg)
            return f"{notice}\n\n{text}" if notice else text

        return _guarded(status, self.boot)

    def _run(
        self,
        fn: Callable[[], SearchResult],
        mode: str,
        tool: str,
        query: str,
        repo: str | None,
        limit: int,
    ) -> str:
        return _guarded(
            lambda: logged(
                self.cfg,
                source=self.source,
                tool=tool,
                query=query,
                repo=repo,
                limit=limit,
                run=fn,
                render=lambda r: format_result(r, mode),
            ),
            self.boot,
        )


def build_server(tools: CodeRagTools | None = None, source: str = "mcp-stdio") -> MCPServer:
    tools = tools or CodeRagTools(source=source)
    server = MCPServer("coderag", instructions=INSTRUCTIONS)
    server.tool(name="code_search", description=SEARCH_DOC)(tools.code_search)
    server.tool(name="code_def", description=DEF_DOC)(tools.code_def)
    server.tool(name="code_hybrid", description=HYBRID_DOC)(tools.code_hybrid)
    server.tool(name="code_status", description=STATUS_DOC)(tools.code_status)
    return server


DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8184
HTTP_PATH = "/mcp"
_LOOPBACK = ("127.0.0.1", "localhost", "[::1]")


def _bracket(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def http_security(host: str, allow_hosts: list[str] | None = None) -> TransportSecuritySettings:
    """DNS-rebinding protection: loopback, the bind address and each `--allow-host` (any port)."""
    names = list(_LOOPBACK)
    bind = _bracket(host)
    if bind not in names and bind not in ("0.0.0.0", "[::]"):
        names.append(bind)
    names += [_bracket(h) for h in allow_hosts or [] if h]
    names = list(dict.fromkeys(names))
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{n}:*" for n in names],
        allowed_origins=[f"http://{n}:*" for n in names],
    )


def build_http_app(
    host: str = DEFAULT_HTTP_HOST,
    allow_hosts: list[str] | None = None,
    tools: CodeRagTools | None = None,
):
    """The Streamable HTTP ASGI app (serves `HTTP_PATH`)."""
    return build_server(tools, "mcp-http").streamable_http_app(
        streamable_http_path=HTTP_PATH,
        host=host,
        transport_security=http_security(host, allow_hosts),
    )


def _setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "mcp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def run() -> int:
    # stdout carries the protocol: logs go to stderr only.
    _setup_logging()
    build_server().run("stdio")
    return 0


def run_http(
    host: str = DEFAULT_HTTP_HOST,
    port: int = DEFAULT_HTTP_PORT,
    allow_hosts: list[str] | None = None,
) -> int:
    """Serve Streamable HTTP at http://host:port/mcp. No auth: use loopback or the docker bridge."""
    import uvicorn

    _setup_logging()
    app = build_http_app(host, allow_hosts)
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0
