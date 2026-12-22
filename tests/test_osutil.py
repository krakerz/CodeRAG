import subprocess
import sys

import pytest

from coderag import osutil

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX behaviour")


@posix
def test_lock_nonblocking_conflict_and_unlock(tmp_path):
    p = tmp_path / "x.lock"
    with open(p, "a") as a, open(p, "a") as b:
        osutil.lock(a, wait=False)
        with pytest.raises(BlockingIOError):
            osutil.lock(b, wait=False)
        osutil.unlock(a)
        osutil.lock(b, wait=False)
        osutil.unlock(b)


@posix
def test_posix_noops():
    assert osutil.no_window_flags() == 0
    assert osutil.enable_vt(sys.stdout) is True
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        assert osutil.kill_with_parent(proc) is None
    finally:
        proc.wait()
