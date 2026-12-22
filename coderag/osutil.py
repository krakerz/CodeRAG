"""OS-specific helpers: repo file lock, console flags, ANSI on Windows, child-dies-with-parent."""

from __future__ import annotations

import logging
import subprocess
import sys
import time
from typing import IO, Any

log = logging.getLogger(__name__)

# Job handles must outlive the call, or KILL_ON_JOB_CLOSE fires at once.
_jobs: list[Any] = []


def lock(fh: IO[Any], *, wait: bool) -> None:
    """Exclusive lock; raises BlockingIOError when `wait` is False and it is held."""
    if sys.platform == "win32":
        import msvcrt

        while True:
            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if not wait:
                    raise BlockingIOError("locked") from None
                time.sleep(0.1)  # LK_LOCK gives up after 10 s
    else:
        import fcntl

        fcntl.flock(fh, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))


def unlock(fh: IO[Any]) -> None:
    if sys.platform == "win32":
        import msvcrt

        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fh, fcntl.LOCK_UN)


def no_window_flags() -> int:
    return subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0  # type: ignore[attr-defined]


def force_utf8_output() -> None:
    """Windows: a piped stdout/stderr defaults to the ANSI code page and the CLI's non-ASCII
    output (arrows, bars) then raises UnicodeEncodeError; switch both streams to UTF-8."""
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if enc != "utf8" and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def enable_vt(stream: IO[Any]) -> bool:
    """Turn on ANSI escape processing for a Windows console; True elsewhere."""
    if sys.platform != "win32":
        return True
    import ctypes
    from ctypes import wintypes

    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        handle = kernel32.GetStdHandle(-12 if stream is sys.stderr else -11)
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except (AttributeError, OSError):
        return False


def kill_with_parent(proc: subprocess.Popen[Any]) -> None:
    """Windows: put the child in a kill-on-close Job Object so it dies with this process."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    class _Basic(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("r_ops", "w_ops", "o_ops", "r_b", "w_b", "o_b")]

    class _Extended(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _Basic),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise OSError("CreateJobObjectW failed")
        info = _Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            wintypes.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise OSError("SetInformationJobObject failed")
        if not kernel32.AssignProcessToJobObject(
            wintypes.HANDLE(job),
            wintypes.HANDLE(int(proc._handle)),  # type: ignore[attr-defined]
        ):
            raise OSError("AssignProcessToJobObject failed")
        _jobs.append(job)
    except (AttributeError, OSError) as exc:
        log.warning("could not tie child to parent lifetime: %s", exc)
