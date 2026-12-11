"""Stdio MCP check of a built `coderag mcp`: initialize, list the tools, call code_search.

Stdlib only, so it runs with any python3 (the built app ships its own).
Usage: smoke_mcp.py <coderag binary> <query expected in the code_search result>
"""

import json
import subprocess
import sys

EXPECTED_TOOLS = {"code_search", "code_def", "code_hybrid", "code_status"}


def main(binary: str, query: str) -> int:
    proc = subprocess.Popen(
        [binary, "mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert proc.stdin and proc.stdout

    def send(msg: dict) -> None:
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def call(id_: int, method: str, params: dict) -> dict:
        send({"jsonrpc": "2.0", "id": id_, "method": method, "params": params})
        while True:
            line = proc.stdout.readline()
            if not line:
                raise SystemExit(f"mcp server closed stdout during {method}")
            msg = json.loads(line)
            if msg.get("id") == id_:
                if "error" in msg:
                    raise SystemExit(f"{method} failed: {msg['error']}")
                return msg["result"]

    try:
        call(
            1,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "smoke", "version": "0"},
            },
        )
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools = {t["name"] for t in call(2, "tools/list", {})["tools"]}
        if tools != EXPECTED_TOOLS:
            raise SystemExit(f"tools {sorted(tools)} != {sorted(EXPECTED_TOOLS)}")
        res = call(3, "tools/call", {"name": "code_search", "arguments": {"query": query}})
        text = "".join(c.get("text", "") for c in res["content"])
        if query not in text:
            raise SystemExit(f"code_search for {query!r} found nothing: {text[:200]}")
    finally:
        proc.kill()
        proc.wait()
    print(f"mcp ok: tools {sorted(tools)}, code_search hit")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
