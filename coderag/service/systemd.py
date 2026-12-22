"""systemd user units: `coderag service` on Linux, and the unit refresh done by `coderag update`."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from coderag.service import NAMES, ServiceError, ServiceState

SERVICES = ("coderag-embed.service", "coderag-watch.service")

# Must equal contrib/*.service byte for byte (tests/test_service.py checks it).
EMBED_UNIT = """\
# Embedding server for CodeRAG (llama.cpp llama-server).
# Install: copy to ~/.config/systemd/user/, then
#   systemctl --user daemon-reload
#   systemctl --user enable --now coderag-embed.service
# Expects `coderag` at ~/.local/bin/coderag (install.sh or `uv tool install .`); llama-server must
# be on the service's PATH too, unless embed.server.binary is set in the config.
[Unit]
Description=CodeRAG embedding server (llama-server)

[Service]
ExecStart=%h/.local/bin/coderag embed-server
Restart=on-failure
RestartSec=5
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin

[Install]
WantedBy=default.target
"""

WATCH_UNIT = """\
# File watcher for CodeRAG: keeps every repo's index current (incremental on start, then inotify).
# Install: copy to ~/.config/systemd/user/, then
#   systemctl --user daemon-reload
#   systemctl --user enable --now coderag-watch.service
# Expects `coderag` at ~/.local/bin/coderag (install.sh or `uv tool install .`).
[Unit]
Description=CodeRAG index watcher
Wants=coderag-embed.service
After=coderag-embed.service

[Service]
ExecStart=%h/.local/bin/coderag watch
Restart=on-failure
RestartSec=5
Nice=10
IOSchedulingClass=idle
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin

[Install]
WantedBy=default.target
"""

UNIT_TEXT = {"coderag-embed.service": EMBED_UNIT, "coderag-watch.service": WATCH_UNIT}


def unit_dir() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config").expanduser()
    return base / "systemd" / "user"


def refresh_units(contrib: Path, dest: Path | None = None) -> list[str]:
    """Copy shipped systemd user units from `contrib` into `dest`; returns copied unit names."""
    if not contrib.is_dir() or contrib.is_symlink():
        return []
    target = dest or unit_dir()
    copied: list[str] = []
    for unit in SERVICES:
        src = contrib / unit
        if not src.is_file() or src.is_symlink():
            continue
        try:
            target.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target / unit)
            copied.append(unit)
        except OSError as e:
            print(f"coderag update: couldn't refresh {unit}: {e}", file=sys.stderr)
    return copied


def systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", "--user", *args], capture_output=True, text=True, timeout=60, check=False
    )


def restart_services() -> list[str]:
    """Reload systemd user units and restart the ones that are running."""
    if not shutil.which("systemctl"):
        return []
    try:
        systemctl("daemon-reload")
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"coderag update: couldn't reload systemd units: {e}", file=sys.stderr)
    restarted = []
    for unit in SERVICES:
        try:
            if systemctl("is-active", "--quiet", unit).returncode != 0:
                continue
            if systemctl("restart", unit).returncode == 0:
                restarted.append(unit)
            else:
                print(f"coderag update: couldn't restart {unit}", file=sys.stderr)
        except (OSError, subprocess.TimeoutExpired) as e:
            print(f"coderag update: couldn't restart {unit}: {e}", file=sys.stderr)
    return restarted


def _unit(name: str) -> str:
    return f"coderag-{name}.service"


class SystemdBackend:
    def __init__(
        self,
        run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        units: Path | None = None,
    ) -> None:
        # Late-bound default, so tests can patch the module-level systemctl.
        self._run = run or (lambda *a: systemctl(*a))
        self._units = units

    def _ctl(self, *args: str) -> subprocess.CompletedProcess[str]:
        try:
            return self._run(*args)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ServiceError(f"systemctl {' '.join(args)}: {e}") from e

    def _must(self, *args: str) -> None:
        r = self._ctl(*args)
        if r.returncode != 0:
            detail = (r.stderr or "").strip()
            raise ServiceError(
                f"systemctl {' '.join(args)} failed" + (f": {detail}" if detail else "")
            )

    def _active(self, name: str) -> bool:
        return self._ctl("is-active", "--quiet", _unit(name)).returncode == 0

    def _dir(self) -> Path:
        return self._units or unit_dir()

    def install(self) -> None:
        target = self._dir()
        try:
            target.mkdir(parents=True, exist_ok=True)
            for unit, text in UNIT_TEXT.items():
                (target / unit).write_text(text)
        except OSError as e:
            raise ServiceError(f"couldn't write the units to {target}: {e}") from e
        self._must("daemon-reload")
        for unit in SERVICES:
            self._must("enable", "--now", unit)

    def uninstall(self) -> None:
        for unit in SERVICES:
            # Not installed or not enabled is fine: the goal is that it's gone.
            self._ctl("disable", "--now", unit)
        for unit in SERVICES:
            try:
                (self._dir() / unit).unlink(missing_ok=True)
            except OSError as e:
                raise ServiceError(f"couldn't remove {unit}: {e}") from e
        self._must("daemon-reload")

    def start(self, names: tuple[str, ...] = NAMES) -> None:
        for n in names:
            self._must("start", _unit(n))

    def stop(self, names: tuple[str, ...] = NAMES) -> None:
        for n in names:
            self._must("stop", _unit(n))

    def status(self) -> list[ServiceState]:
        return [ServiceState(n, (self._dir() / _unit(n)).is_file(), self._active(n)) for n in NAMES]

    def stop_running(self) -> list[str]:
        stopped = []
        for n in NAMES:
            if self._active(n):
                self._must("stop", _unit(n))
                stopped.append(n)
        return stopped

    def restart_running(self) -> list[str]:
        """Returns unit names (`coderag-embed.service`), as `coderag update` prints them."""
        return restart_services()
