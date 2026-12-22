"""Run the embed server and the watcher as per-user background services."""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from coderag import mcp_clients

NAMES = ("embed", "watch")


class ServiceError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ServiceState:
    name: str
    installed: bool
    running: bool
    detail: str = ""


class Backend(Protocol):
    def install(self) -> None: ...
    def uninstall(self) -> None: ...
    def start(self, names: tuple[str, ...] = NAMES) -> None: ...
    def stop(self, names: tuple[str, ...] = NAMES) -> None: ...
    def status(self) -> list[ServiceState]: ...
    def stop_running(self) -> list[str]:
        """Stop the running services; returns their short names (`embed`) for a later start()."""
        ...

    def restart_running(self) -> list[str]:
        """Reload definitions and restart the running services; returns what was restarted."""
        ...


def backend(platform: str = sys.platform) -> Backend:
    if platform.startswith("linux"):
        return systemd.SystemdBackend()
    if platform == "darwin":
        return launchd.LaunchdBackend()
    if platform == "win32":
        return schtasks.SchtasksBackend()
    raise ServiceError(f"not supported on {platform} yet")


def service_command() -> list[str]:
    """argv prefix that runs this program; frozen Windows builds use the windowless exe."""
    exe = mcp_clients.coderag_command()
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        svc = Path(sys.executable).with_name("coderag-svc.exe")
        if svc.is_file():
            return [str(svc)]
    return [exe]


def add_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = subparsers.add_parser("service", help="run the embed server and watcher as services")
    actions = p.add_subparsers(dest="action", required=True)
    actions.add_parser("install", help="install and start both services")
    actions.add_parser("uninstall", help="stop and remove both services")
    for action, text in (("start", "start"), ("stop", "stop"), ("restart", "restart")):
        a = actions.add_parser(action, help=f"{text} the services")
        a.add_argument("names", nargs="*", metavar="name", help="any of: " + ", ".join(NAMES))
    actions.add_parser("status", help="show whether each service is installed and running")
    return p


def run(args: argparse.Namespace) -> int:
    try:
        be = backend()
        names = tuple(getattr(args, "names", None) or NAMES)
        if bad := [n for n in names if n not in NAMES]:
            raise ServiceError(f"unknown service {bad[0]!r} (choose from {', '.join(NAMES)})")
        match args.action:
            case "install":
                be.install()
            case "uninstall":
                be.uninstall()
            case "start":
                be.start(names)
            case "stop":
                be.stop(names)
            case "restart":
                be.stop(names)
                be.start(names)
            case "status":
                for s in be.status():
                    state = "installed" if s.installed else "not-installed"
                    up = "running" if s.running else "stopped"
                    print(f"{s.name:<6} {state}  {up}" + (f"  {s.detail}" if s.detail else ""))
    except ServiceError as e:
        print(f"coderag service: {e}", file=sys.stderr)
        return 2
    return 0


# Eager, so nothing is imported lazily from an install dir that a self-update has swapped.
# At the bottom because the backends import the names defined above.
from coderag.service import launchd, schtasks, systemd  # noqa: E402
