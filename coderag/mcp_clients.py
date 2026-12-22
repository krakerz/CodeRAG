"""`coderag mcp-install <client>`: register `coderag mcp` in an MCP client's config."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from coderag import paths

SERVER_NAME = "coderag"


class McpInstallError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Result:
    status: str  # "written" | "already" | "printed" | "ran"
    target: str  # config file path, or the command for claude-code
    snippet: str


def coderag_command() -> str:
    """Absolute path of the running coderag: `~/.local/bin/coderag` when that is this install."""
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable)
        link = Path.home() / ".local" / "bin" / "coderag"
        if link.exists() and link.resolve() == exe.resolve():
            return str(link)
        return str(exe)
    argv0 = sys.argv[0]
    if os.sep not in argv0:
        return shutil.which(argv0) or shutil.which("coderag") or os.path.abspath(argv0)
    return os.path.abspath(argv0)


def _config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def _app_support(name: str) -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / name
    if sys.platform == "win32":
        return paths.appdata() / name
    return _config_home() / name


def _standard(cmd: str) -> dict[str, Any]:
    return {"command": cmd, "args": ["mcp"]}


def _vscode(cmd: str) -> dict[str, Any]:
    return {"type": "stdio", **_standard(cmd)}


def _opencode(cmd: str) -> dict[str, Any]:
    return {"type": "local", "command": [cmd, "mcp"], "enabled": True}


@dataclass(frozen=True, slots=True)
class JsonClient:
    description: str
    user_path: Callable[[], Path]
    key: str
    entry: Callable[[str], dict[str, Any]]
    project_path: Callable[[], Path] | None = None


def _agy_config() -> Path:
    # Antigravity's CLI keeps it in ~/.gemini/config/; older/IDE-only installs use antigravity/.
    base = Path.home() / ".gemini"
    for sub in ("config", "antigravity"):
        if (base / sub / "mcp_config.json").exists():
            return base / sub / "mcp_config.json"
    return base / ("config" if (base / "config").is_dir() else "antigravity") / "mcp_config.json"


JSON_CLIENTS: dict[str, JsonClient] = {
    "agy": JsonClient(
        "Antigravity / agy (~/.gemini/config/mcp_config.json)",
        _agy_config,
        "mcpServers",
        _standard,
    ),
    "opencode": JsonClient(
        'OpenCode (opencode.json, "mcp")',
        lambda: _config_home() / "opencode" / "opencode.json",
        "mcp",
        _opencode,
        lambda: Path.cwd() / "opencode.json",
    ),
    "gemini-cli": JsonClient(
        "Gemini CLI (~/.gemini/settings.json)",
        lambda: Path.home() / ".gemini" / "settings.json",
        "mcpServers",
        _standard,
        lambda: Path.cwd() / ".gemini" / "settings.json",
    ),
    "cursor": JsonClient(
        "Cursor (~/.cursor/mcp.json)",
        lambda: Path.home() / ".cursor" / "mcp.json",
        "mcpServers",
        _standard,
        lambda: Path.cwd() / ".cursor" / "mcp.json",
    ),
    "vscode": JsonClient(
        'VS Code (user mcp.json, "servers")',
        lambda: _app_support("Code") / "User" / "mcp.json",
        "servers",
        _vscode,
        lambda: Path.cwd() / ".vscode" / "mcp.json",
    ),
    "claude-desktop": JsonClient(
        "Claude Desktop (claude_desktop_config.json)",
        lambda: _app_support("Claude") / "claude_desktop_config.json",
        "mcpServers",
        _standard,
    ),
}

CLIENT_HELP = {
    "claude-code": "Claude Code (runs `claude mcp add`, or prints it)",
    "codex": "Codex CLI (~/.codex/config.toml, [mcp_servers.coderag])",
    **{n: c.description for n, c in JSON_CLIENTS.items()},
    "generic": "any other client: prints the standard mcpServers JSON",
}
CLIENT_ORDER = ["claude-code", "codex", "opencode", "gemini-cli", "agy", "cursor", "vscode",
                "claude-desktop", "generic"]  # fmt: skip


def list_clients() -> list[tuple[str, str]]:
    return [(n, CLIENT_HELP[n]) for n in CLIENT_ORDER]


def generic_snippet(cmd: str) -> str:
    return json.dumps({"mcpServers": {SERVER_NAME: _standard(cmd)}}, indent=2)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise McpInstallError(f"{path}: {e}") from e
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise McpInstallError(
            f"{path} is not valid JSON ({e}); fix it or add the server by hand, nothing was written"
        ) from e
    if not isinstance(data, dict):
        raise McpInstallError(f"{path}: top level is not a JSON object; nothing was written")
    return data


def _backup_and_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".coderag.bak"))
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _install_json(c: JsonClient, path: Path, cmd: str, print_only: bool) -> Result:
    entry = c.entry(cmd)
    snippet = json.dumps({c.key: {SERVER_NAME: entry}}, indent=2)
    if print_only:
        return Result("printed", str(path), snippet)
    data = _read_json(path)
    section = data.setdefault(c.key, {})
    if not isinstance(section, dict):
        raise McpInstallError(f"{path}: '{c.key}' is not an object; nothing was written")
    if section.get(SERVER_NAME) == entry:
        return Result("already", str(path), snippet)
    section[SERVER_NAME] = entry
    _backup_and_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return Result("written", str(path), snippet)


def codex_block(cmd: str) -> str:
    return f'[mcp_servers.{SERVER_NAME}]\ncommand = {json.dumps(cmd)}\nargs = ["mcp"]\n'


_HEADER = re.compile(rf"^\[mcp_servers\.{SERVER_NAME}\][ \t]*(#.*)?$", re.M)
_ANY_HEADER = re.compile(r"^\[", re.M)


def _merge_codex(text: str, block: str) -> tuple[str, bool]:
    """(new text, changed): replace only our table, leave everything else byte for byte."""
    m = _HEADER.search(text)
    if not m:
        sep = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
        return text + sep + block, True
    nxt = _ANY_HEADER.search(text, m.end())
    end = nxt.start() if nxt else len(text)
    if text[m.start() : end].strip() == block.strip():
        return text, False
    tail = text[end:]
    return text[: m.start()] + block + ("\n" + tail if tail else ""), True


def _install_codex(path: Path, cmd: str, print_only: bool) -> Result:
    block = codex_block(cmd)
    if print_only:
        return Result("printed", str(path), block)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except OSError as e:
        raise McpInstallError(f"{path}: {e}") from e
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise McpInstallError(
            f"{path} is not valid TOML ({e}); fix it or add the server by hand, nothing was written"
        ) from e
    new, changed = _merge_codex(text, block)
    if not changed:
        return Result("already", str(path), block)
    tomllib.loads(new)  # never write something we couldn't parse back
    _backup_and_write(path, new)
    return Result("written", str(path), block)


def _install_claude_code(cmd: str, scope: str, print_only: bool) -> Result:
    argv = ["claude", "mcp", "add", "--scope", scope, SERVER_NAME, "--", cmd, "mcp"]
    shown = shlex.join(argv)
    claude = shutil.which("claude")
    if print_only or not claude:
        return Result("printed", shown, shown)
    try:
        have = subprocess.run(
            [claude, "mcp", "get", SERVER_NAME], capture_output=True, timeout=60, check=False
        )
        if have.returncode == 0:
            return Result("already", shown, shown)
        r = subprocess.run(
            [claude, *argv[1:]], capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise McpInstallError(f"`claude mcp add` failed: {e}; run it by hand: {shown}") from e
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip()
        raise McpInstallError(f"`claude mcp add` failed: {detail}; run it by hand: {shown}")
    return Result("ran", shown, shown)


def install(client: str, cmd: str, *, scope: str = "user", print_only: bool = False) -> Result:
    if client not in CLIENT_HELP:
        raise McpInstallError(f"unknown client {client!r}; try `coderag mcp-install --list`")
    if scope not in ("user", "project"):
        raise McpInstallError("--scope must be user or project")
    if client == "generic":
        return Result("printed", "(your client's MCP config)", generic_snippet(cmd))
    if client == "claude-code":
        return _install_claude_code(cmd, scope, print_only)
    if client == "codex":
        if scope == "project":
            raise McpInstallError("codex has no project scope here: use --scope user")
        return _install_codex(Path.home() / ".codex" / "config.toml", cmd, print_only)
    c = JSON_CLIENTS[client]
    if scope == "project":
        if c.project_path is None:
            raise McpInstallError(f"{client} has no project scope: use --scope user")
        return _install_json(c, c.project_path(), cmd, print_only)
    return _install_json(c, c.user_path(), cmd, print_only)
