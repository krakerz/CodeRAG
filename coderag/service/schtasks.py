"""Windows Task Scheduler: `coderag service` on Windows (per-user logon task, no admin)."""

from __future__ import annotations

import csv
import getpass
import io
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from xml.sax.saxutils import escape

from coderag import osutil
from coderag.service import NAMES, ServiceError, ServiceState, service_command

FOLDER = "\\CodeRAG"
_SUBCOMMAND = {"embed": "embed-server", "watch": "watch"}


def task_name(name: str) -> str:
    return f"{FOLDER}\\{name}"


def current_user() -> str:
    domain, user = os.environ.get("USERDOMAIN"), os.environ.get("USERNAME")
    return f"{domain}\\{user}" if domain and user else (user or getpass.getuser())


def render_task_xml(name: str, exe: str, args: str, user: str) -> str:
    u, cmd, a = escape(user), escape(exe), escape(args)
    priority = "\n    <Priority>7</Priority>" if name == "watch" else ""
    return f"""\
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>CodeRAG {escape(name)} service</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{u}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{u}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Hidden>true</Hidden>{priority}
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{cmd}</Command>
      <Arguments>{a}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def schtasks(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["schtasks", *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        creationflags=osutil.no_window_flags(),
    )


class SchtasksBackend:
    def __init__(
        self,
        run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        argv: list[str] | None = None,
        user: str | None = None,
    ) -> None:
        self._run = run or (lambda *a: schtasks(*a))
        self._argv = argv
        self._user = user

    def _ctl(self, *args: str) -> subprocess.CompletedProcess[str]:
        try:
            return self._run(*args)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ServiceError(f"schtasks {' '.join(args)}: {e}") from e

    def _must(self, *args: str) -> None:
        r = self._ctl(*args)
        if r.returncode != 0:
            detail = (r.stderr or r.stdout or "").strip()
            raise ServiceError(
                f"Task Scheduler refused ({detail or 'exit ' + str(r.returncode)}); "
                "see README › Windows services"
            )

    def _query(self, name: str) -> tuple[bool, bool]:
        """(installed, running) from `schtasks /Query`; a missing task makes it fail."""
        r = self._ctl("/Query", "/TN", task_name(name), "/FO", "CSV", "/NH")
        if r.returncode != 0:
            return False, False
        rows = list(csv.reader(io.StringIO(r.stdout or "")))
        status = rows[0][2] if rows and len(rows[0]) > 2 else ""
        return True, status.strip().lower() == "running"

    def install(self) -> None:
        argv = self._argv or service_command()
        if Path(argv[0]).name.lower() != "coderag-svc.exe":
            print(
                "coderag service: not the windowless coderag-svc.exe, so a console window "
                "will stay open while the services run",
                file=sys.stderr,
            )
        user = self._user or current_user()
        for n in NAMES:
            xml = render_task_xml(
                n, argv[0], subprocess.list2cmdline([*argv[1:], _SUBCOMMAND[n]]), user
            )
            fd, tmp = tempfile.mkstemp(suffix=".xml")
            try:
                with os.fdopen(fd, "w", encoding="utf-16") as fh:
                    fh.write(xml)
                self._must("/Create", "/TN", task_name(n), "/XML", tmp, "/F")
            except OSError as e:
                raise ServiceError(f"couldn't write the task definition: {e}") from e
            finally:
                Path(tmp).unlink(missing_ok=True)
            self._must("/Run", "/TN", task_name(n))

    def uninstall(self) -> None:
        for n in NAMES:
            if not self._query(n)[0]:
                continue
            self._ctl("/End", "/TN", task_name(n))
            self._must("/Delete", "/TN", task_name(n), "/F")

    def start(self, names: tuple[str, ...] = NAMES) -> None:
        for n in names:
            self._must("/Run", "/TN", task_name(n))

    def stop(self, names: tuple[str, ...] = NAMES) -> None:
        for n in names:
            # /End fails when the task isn't running: already stopped is fine.
            self._ctl("/End", "/TN", task_name(n))

    def status(self) -> list[ServiceState]:
        return [ServiceState(n, *self._query(n)) for n in NAMES]

    def stop_running(self) -> list[str]:
        stopped = [n for n in NAMES if self._query(n)[1]]
        for n in stopped:
            self._must("/End", "/TN", task_name(n))
        return stopped

    def restart_running(self) -> list[str]:
        restarted = self.stop_running()
        self.start(tuple(restarted))
        return restarted
