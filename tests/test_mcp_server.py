from __future__ import annotations

import asyncio

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from test_search import AxisServer, build, make_embedder

from coderag.mcp_server import CodeRagTools, build_http_app, build_server, http_security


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


def _post(client, host, payload, headers=None):
    hdrs = {
        "Host": host,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        **(headers or {}),
    }
    return client.post("/mcp", json=payload, headers=hdrs)


def test_http_security_hosts():
    s = http_security("172.17.0.1", ["host.docker.internal"])
    assert s.enable_dns_rebinding_protection
    assert "172.17.0.1:*" in s.allowed_hosts
    assert "host.docker.internal:*" in s.allowed_hosts
    assert "127.0.0.1:*" in s.allowed_hosts
    assert "0.0.0.0:*" not in http_security("0.0.0.0").allowed_hosts
    assert "[::1]:*" in http_security("::1").allowed_hosts
    assert len(set(http_security("127.0.0.1").allowed_hosts)) == len(
        http_security("127.0.0.1").allowed_hosts
    )


def test_http_app_initialize_tools_and_host_check(tools):
    from starlette.testclient import TestClient

    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    }
    app = build_http_app("127.0.0.1", ["host.docker.internal"], tools[0])
    with TestClient(app) as client:
        r = _post(client, "host.docker.internal:8184", init)
        assert r.status_code == 200
        assert "coderag" in r.text
        sid = r.headers.get("mcp-session-id")
        sess = {"mcp-session-id": sid, "mcp-protocol-version": "2025-06-18"} if sid else {}
        _post(
            client,
            "127.0.0.1:8184",
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            sess,
        )
        r = _post(
            client, "127.0.0.1:8184", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, sess
        )
        assert r.status_code == 200
        for name in ("code_search", "code_def", "code_hybrid", "code_status"):
            assert name in r.text
        bad = _post(client, "evil.example:8184", init)
        assert bad.status_code in (400, 421)
