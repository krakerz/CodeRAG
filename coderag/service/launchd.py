"""launchd LaunchAgents: `coderag service` on macOS."""

from __future__ import annotations

import os
import plistlib
import subprocess
from collections.abc import Callable
from pathlib import Path

from coderag import paths
from coderag.service import NAMES, ServiceError, ServiceState, service_command

LABEL_PREFIX = "rie_zel.coderag."
_SUBCOMMAND = {"embed": "embed-server", "watch": "watch"}


def label(name: str) -> str:
    return LABEL_PREFIX + name


def agents_dir() -> Path:
    return Path("~/Library/LaunchAgents").expanduser()


def default_argv() -> list[str]:
    """The program to run: the ~/.local/bin/coderag link when it exists, else this program."""
    link = Path("~/.local/bin/coderag").expanduser()
    return [str(link)] if link.exists() else service_command()


def render_plist(name: str, argv: list[str], log_dir: Path) -> bytes:
    log = str(log_dir / f"{name}.log")
    plist: dict[str, object] = {
        "Label": label(name),
        "ProgramArguments": [*argv, _SUBCOMMAND[name]],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 5,
        "ProcessType": "Background",
        "EnvironmentVariables": {
            "PATH": ":".join(
                [
                    str(Path("~/.local/bin").expanduser()),
                    "/opt/homebrew/bin",
                    "/usr/local/bin",
                    "/usr/bin",
                    "/bin",
                ]
            )
        },
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }
    if name == "watch":
        plist["LowPriorityIO"] = True
        plist["Nice"] = 10
    return plistlib.dumps(plist)


def launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["launchctl", *args], capture_output=True, text=True, timeout=60, check=False
    )


class LaunchdBackend:
    def __init__(
        self,
        run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        agents: Path | None = None,
        argv: list[str] | None = None,
        log_dir: Path | None = None,
        uid: int | None = None,
    ) -> None:
        self._run = run or (lambda *a: launchctl(*a))
        self._agents = agents
        self._argv = argv
        self._log_dir = log_dir
        self._uid = uid

    def _domain(self) -> str:
        return f"gui/{os.getuid() if self._uid is None else self._uid}"

    def _target(self, name: str) -> str:
        return f"{self._domain()}/{label(name)}"

    def _plist(self, name: str) -> Path:
        return (self._agents or agents_dir()) / f"{label(name)}.plist"

    def _ctl(self, *args: str) -> subprocess.CompletedProcess[str]:
        try:
            return self._run(*args)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ServiceError(f"launchctl {' '.join(args)}: {e}") from e

    def _must(self, *args: str) -> None:
        r = self._ctl(*args)
        if r.returncode != 0:
            detail = (r.stderr or "").strip()
            raise ServiceError(
                f"launchctl {' '.join(args)} failed" + (f": {detail}" if detail else "")
            )

    def _write(self, name: str) -> None:
        log_dir = self._log_dir or paths.log_dir("darwin")
        plist = self._plist(name)
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            plist.parent.mkdir(parents=True, exist_ok=True)
            plist.write_bytes(render_plist(name, self._argv or default_argv(), log_dir))
        except OSError as e:
            raise ServiceError(f"couldn't write {plist}: {e}") from e

    def _load(self, name: str) -> None:
        # bootout first: bootstrap fails when an older definition is still loaded.
        self._ctl("bootout", self._target(name))
        self._must("bootstrap", self._domain(), str(self._plist(name)))

    def _running(self, name: str) -> bool:
        r = self._ctl("print", self._target(name))
        return r.returncode == 0 and "state = running" in (r.stdout or "")

    def _loaded(self, name: str) -> bool:
        return self._ctl("print", self._target(name)).returncode == 0

    def install(self) -> None:
        for n in NAMES:
            self._write(n)
            self._load(n)

    def uninstall(self) -> None:
        for n in NAMES:
            # Not loaded is fine: the goal is that it's gone.
            self._ctl("bootout", self._target(n))
            try:
                self._plist(n).unlink(missing_ok=True)
            except OSError as e:
                raise ServiceError(f"couldn't remove {self._plist(n)}: {e}") from e

    def start(self, names: tuple[str, ...] = NAMES) -> None:
        for n in names:
            if not self._plist(n).is_file():
                raise ServiceError(f"{n} isn't installed (run `coderag service install`)")
            # stop() unloads the agent (a plain kill would be restarted by KeepAlive).
            if not self._loaded(n):
                self._must("bootstrap", self._domain(), str(self._plist(n)))
            self._must("kickstart", self._target(n))

    def stop(self, names: tuple[str, ...] = NAMES) -> None:
        for n in names:
            self._ctl("bootout", self._target(n))

    def status(self) -> list[ServiceState]:
        return [ServiceState(n, self._plist(n).is_file(), self._running(n)) for n in NAMES]

    def stop_running(self) -> list[str]:
        stopped = [n for n in NAMES if self._running(n)]
        for n in stopped:
            self._must("bootout", self._target(n))
        return stopped

    def restart_running(self) -> list[str]:
        restarted = [n for n in NAMES if self._running(n)]
        for n in restarted:
            # Rewrite and reload, so an updated program path or plist takes effect.
            self._write(n)
            self._load(n)
        return restarted
