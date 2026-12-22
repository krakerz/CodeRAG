"""Non-intrusive update check: a cached daily lookup of the latest release, shown as a notice."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any

import httpx

from coderag.config import Config
from coderag.update import (
    UpdateError,
    advice,
    detect_install,
    fetch_latest,
    find_token,
    parse_version,
)
from coderag.version import __version__

log = logging.getLogger(__name__)

CACHE_NAME = "update-check.json"
INTERVALS = {"daily": 24 * 3600, "weekly": 7 * 24 * 3600}
RETRY_AFTER = 3600  # after a failed lookup, so an offline machine isn't retried on every command
CLI_TIMEOUT = 2.0
# Commands that start a background check; `status` shows the notice in its own header, the
# others get a stderr line. The rest are services, installers or machine-readable.
NOTICE_COMMANDS = frozenset({"index", "search", "gain"})
CHECK_COMMANDS = NOTICE_COMMANDS | {"status"}


def cache_path(data_dir: Path) -> Path:
    return data_dir / CACHE_NAME


def disabled(cfg: Config, env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return cfg.update.check == "off" or bool(env.get("CODERAG_NO_UPDATE_CHECK") or env.get("CI"))


def load_cache(data_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads(cache_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_cache(data_dir: Path, cache: dict[str, Any]) -> None:
    path = cache_path(data_dir)
    tmp = path.with_name(path.name + ".tmp")
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(cache, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as e:
        log.debug("update-check cache not written: %s", e)


def is_stale(cfg: Config, cache: dict[str, Any], now: float | None = None) -> bool:
    now = time.time() if now is None else now
    interval = INTERVALS.get(cfg.update.check, INTERVALS["daily"])
    checked, attempted = cache.get("checked_at"), cache.get("attempted_at")
    if isinstance(checked, (int, float)) and now - checked < interval:
        return False
    return not (isinstance(attempted, (int, float)) and now - attempted < RETRY_AFTER)


def check_now(cfg: Config, *, timeout: float = 30.0, now: float | None = None) -> bool:
    """Look up the latest release and cache it; True on success. Never raises.

    Plain fetch (no ETag): fetch_latest doesn't expose response headers, and once a day is well
    within the API limits. A failure keeps the cached version and only records the attempt."""
    now = time.time() if now is None else now
    cache = load_cache(cfg.data_dir)
    cache["attempted_at"] = now
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            release = fetch_latest(client, find_token())
    except Exception as e:  # a background check must never take the caller down
        log.debug("update check failed: %s", e, exc_info=not isinstance(e, UpdateError))
        save_cache(cfg.data_dir, cache)
        return False
    if release is not None:
        cache.update(latest=release.version, checked_at=now, current=__version__)
    save_cache(cfg.data_dir, cache)
    return release is not None


class BackgroundCheck:
    def __init__(self, cfg: Config, timeout: float) -> None:
        self._thread = threading.Thread(
            target=check_now, args=(cfg,), kwargs={"timeout": timeout}, daemon=True
        )
        self._thread.start()

    def join(self, timeout: float = CLI_TIMEOUT) -> None:
        self._thread.join(timeout)


def start_background(cfg: Config, *, timeout: float = CLI_TIMEOUT) -> BackgroundCheck | None:
    """A daemon-thread check when enabled, on a TTY and the cache is stale; None otherwise."""
    if disabled(cfg) or not sys.stderr.isatty() or not is_stale(cfg, load_cache(cfg.data_dir)):
        return None
    return BackgroundCheck(cfg, timeout)


def newer_version(cache: dict[str, Any], current: str | None = None) -> str | None:
    latest = cache.get("latest")
    if not isinstance(latest, str):
        return None
    try:
        return latest if parse_version(latest) > parse_version(current or __version__) else None
    except UpdateError:
        return None


def _how_to_update() -> str:
    install = detect_install()
    return "`coderag update`" if install.kind == "archive" else advice(install)


def _format(latest: str) -> str:
    return f"update available: {latest} (you have {__version__}) — {_how_to_update()}"


def update_notice(cfg: Config) -> str | None:
    """The one-line notice when the cache holds a newer release. Reads the cache only."""
    if disabled(cfg) or cfg.update.notify == "off":
        return None
    latest = newer_version(load_cache(cfg.data_dir))
    return _format(latest) if latest else None


def cli_notice(cfg: Config, today: str | None = None) -> str | None:
    """update_notice for stderr, at most once a day per new version (recorded in the cache)."""
    if cfg.update.notify != "cli":
        return None
    text = update_notice(cfg)
    if text is None:
        return None
    cache = load_cache(cfg.data_dir)
    latest = newer_version(cache)
    today = today or date.today().isoformat()
    seen = cache.setdefault("last_notified", {})
    if not isinstance(seen, dict) or latest is None or seen.get(latest) == today:
        return None
    seen[latest] = today
    save_cache(cfg.data_dir, cache)
    return text


def wants_check(args: Any) -> bool:
    return args.command in CHECK_COMMANDS and not getattr(args, "json", False)


def wants_notice(args: Any) -> bool:
    return args.command in NOTICE_COMMANDS and wants_check(args)


def desktop_notify(title: str, body: str) -> bool:
    """Best effort: notify-send on Linux, osascript on macOS; nothing on Windows."""
    if sys.platform == "darwin":
        cmd = [
            "osascript",
            "-e",
            f"display notification {json.dumps(body)} with title {json.dumps(title)}",
        ]
    elif sys.platform.startswith("linux"):
        cmd = ["notify-send", "--app-name=coderag", title, body]
    else:
        return False
    if not shutil.which(cmd[0]):
        return False
    try:
        return subprocess.run(cmd, capture_output=True, timeout=10, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def notify_desktop_once(cfg: Config) -> bool:
    """With notify = "desktop": one desktop notification per new version."""
    if disabled(cfg) or cfg.update.notify != "desktop":
        return False
    cache = load_cache(cfg.data_dir)
    latest = newer_version(cache)
    seen = cache.setdefault("last_notified", {})
    key = f"{latest}@desktop"
    if latest is None or not isinstance(seen, dict) or key in seen:
        return False
    if not desktop_notify("CodeRAG update available", _format(latest)):
        return False
    seen[key] = date.today().isoformat()
    save_cache(cfg.data_dir, cache)
    return True


def watch_loop(cfg: Config, stop: threading.Event) -> None:
    """For `coderag watch`: check when the cache is stale (so at start, then each interval)."""
    while not stop.is_set():
        if not disabled(cfg):
            if is_stale(cfg, load_cache(cfg.data_dir)):
                check_now(cfg)
            notify_desktop_once(cfg)
        stop.wait(RETRY_AFTER)


def start_watch_thread(cfg: Config, stop: threading.Event) -> threading.Thread | None:
    if disabled(cfg):
        return None
    t = threading.Thread(target=watch_loop, args=(cfg, stop), name="update-check", daemon=True)
    t.start()
    return t
