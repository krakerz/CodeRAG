"""Per-OS locations: XDG-style on Linux and macOS, APPDATA/LOCALAPPDATA on Windows."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path


def appdata(env: Mapping[str, str] = os.environ) -> Path:
    return Path(env.get("APPDATA") or "~/AppData/Roaming").expanduser()


def localappdata(env: Mapping[str, str] = os.environ) -> Path:
    return Path(env.get("LOCALAPPDATA") or "~/AppData/Local").expanduser()


def config_file(platform: str = sys.platform, env: Mapping[str, str] = os.environ) -> Path:
    if platform == "win32":
        return appdata(env) / "coderag" / "config.toml"
    return Path("~/.config/coderag/config.toml").expanduser()


def data_dir(platform: str = sys.platform, env: Mapping[str, str] = os.environ) -> Path:
    if platform == "win32":
        return localappdata(env) / "coderag" / "data"
    return Path("~/.local/share/coderag").expanduser()


def install_root(platform: str = sys.platform, env: Mapping[str, str] = os.environ) -> Path:
    if platform == "win32":
        return localappdata(env) / "Programs" / "coderag"
    return Path("~/.local/opt/coderag").expanduser()


def bin_dir(platform: str = sys.platform, env: Mapping[str, str] = os.environ) -> Path:
    if platform == "win32":
        return install_root(platform, env)
    return Path("~/.local/bin").expanduser()


def llama_prefix(platform: str = sys.platform, env: Mapping[str, str] = os.environ) -> Path:
    if platform == "win32":
        return localappdata(env) / "coderag" / "llama.cpp"
    return Path("~/.local/opt/llama.cpp").expanduser()


def log_dir(platform: str = sys.platform, env: Mapping[str, str] = os.environ) -> Path:
    if platform == "win32":
        return localappdata(env) / "coderag" / "logs"
    if platform == "darwin":
        return Path("~/Library/Logs/coderag").expanduser()
    return data_dir(platform, env) / "logs"


def exe_name(name: str, platform: str = sys.platform) -> str:
    return name + ".exe" if platform == "win32" else name
