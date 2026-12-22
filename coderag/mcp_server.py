"""MCP server (stdio) exposing the search modes to coding agents."""

from __future__ import annotations

import logging
from collections.abc import Callable

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from coderag.config import Config, load_config
from coderag.embed import Embedder, EmbedError
from coderag.search import (
    Searcher,
    SearchError,
    SearchResult,
    format_result,
    format_status,
)
from coderag.store import StoreError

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


def _guarded[T](fn: Callable[[], T]) -> T:
    try:
        return fn()
    except ToolError:
        raise
    except (SearchError, StoreError, EmbedError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:  # never crash the server: the agent reads the message instead
        log.warning("tool failed: %s", e, exc_info=True)
        raise ToolError(str(e) or type(e).__name__) from e


class CodeRagTools:
    """The four tools as plain methods, so tests can call them without a client."""

    def __init__(self, cfg: Config | None = None, embedder: Embedder | None = None) -> None:
        self.cfg = cfg or load_config()
        # Created lazily by the Searcher, once, and kept for the server's lifetime.
        self.searcher = Searcher(self.cfg, embedder)

    def code_search(self, query: str, repo: str | None = None, limit: int = 10) -> str:
        return self._run(lambda: self.searcher.search_lexical(query, repo, limit), "lexical")

    def code_def(self, symbol: str, repo: str | None = None, limit: int = 10) -> str:
        return self._run(lambda: self.searcher.find_definition(symbol, repo, limit), "def")

    def code_hybrid(self, question: str, repo: str | None = None, limit: int = 10) -> str:
        return self._run(lambda: self.searcher.search_hybrid(question, repo, limit), "hybrid")

    def code_status(self) -> str:
        return _guarded(lambda: format_status(self.searcher.status()))

    def _run(self, fn: Callable[[], SearchResult], mode: str) -> str:
        return _guarded(lambda: format_result(fn(), mode))


def build_server(tools: CodeRagTools | None = None) -> MCPServer:
    tools = tools or CodeRagTools()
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
    return build_server(tools).streamable_http_app(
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
