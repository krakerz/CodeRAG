from __future__ import annotations

import asyncio

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from test_search import AxisServer, build, make_embedder

from coderag.mcp_server import CodeRagTools, build_server


@pytest.fixture
def tools(cfg):
    server = AxisServer()
    with make_embedder(cfg, server) as emb:
        build(cfg, "BetaLib", {"lib.py": "def slugify(name):\n    return name.lower()\n"}, emb)
        build(cfg, "AlphaApp", {"a.py": "def handle_gamma():\n    return 'gamma'\n"}, emb)
        yield CodeRagTools(cfg, emb), server


def test_code_search_text(tools):
    out = tools[0].code_search("slugify")
    assert out.startswith("1 hit (lexical)\n\nBetaLib/lib.py:1 [function slugify] (lines 1-2)\n")
    assert "```python\ndef slugify(name):" in out


def test_code_def_and_repo_filter(tools):
    assert "AlphaApp/a.py:1" in tools[0].code_def("handle_gamma", repo="alphaapp")
    assert tools[0].code_def("handle_gamma", repo="BetaLib").startswith("0 hits")


def test_code_hybrid_and_degraded_note(tools):
    t, server = tools
    out = t.code_hybrid("where is gamma handled")
    assert out.splitlines()[0].endswith("hits (hybrid)")
    assert out.split("\n\n")[1].startswith("AlphaApp/a.py:1 [function handle_gamma]")
    server.down = True
    assert "degraded: embedder unavailable" in t.code_hybrid("where is gamma handled")


def test_code_status(tools):
    out = tools[0].code_status()
    assert "BetaLib: files 1" in out and "AlphaApp: files 1" in out


def test_errors_become_tool_errors(tools):
    with pytest.raises(ToolError, match="no index for repo 'nope'"):
        tools[0].code_search("x", repo="nope")


def test_in_process_client_session(tools):
    async def go():
        async with Client(build_server(tools[0])) as client:
            listed = await client.list_tools()
            found = await client.call_tool("code_search", {"query": "slugify", "limit": 1})
            bad = await client.call_tool("code_def", {"symbol": "x", "repo": "nope"})
            return listed, found, bad

    listed, found, bad = asyncio.run(go())
    assert sorted(t.name for t in listed.tools) == [
        "code_def",
        "code_hybrid",
        "code_search",
        "code_status",
    ]
    assert not found.is_error and "BetaLib/lib.py:1" in found.content[0].text
    assert bad.is_error and "no index for repo" in bad.content[0].text
