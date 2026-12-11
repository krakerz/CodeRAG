"""PyInstaller entry point: the `coderag` console script, without the installed package."""

import os
import sys


def _restore_child_env() -> None:
    # The bootloader prepends _internal/ to LD_LIBRARY_PATH; children (llama-server, git,
    # systemctl) must not load our bundled libs. ld.so read the value at start-up, so
    # changing it now doesn't affect this process.
    for var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
        orig = os.environ.pop(var + "_ORIG", None)
        if orig is not None:
            os.environ[var] = orig
        elif var in os.environ and getattr(sys, "frozen", False):
            del os.environ[var]


_restore_child_env()

from coderag.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
