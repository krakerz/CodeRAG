"""MCP server (stdio) exposing the search modes to coding agents."""

from __future__ import annotations

import logging
from collections.abc import Callable

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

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


def run() -> int:
    # stdout carries the protocol: logs go to stderr only.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "mcp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    build_server().run("stdio")
    return 0
