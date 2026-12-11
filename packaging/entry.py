"""PyInstaller entry point: the `coderag` console script, without the installed package."""

import sys

from coderag.cli import main

if __name__ == "__main__":
    sys.exit(main())
