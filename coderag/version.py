"""The running version: package metadata, or the VERSION file the frozen build bundles."""

from __future__ import annotations

import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def _read() -> str:
    try:
        return version("coderag")
    except PackageNotFoundError:
        pass
    bundled = Path(getattr(sys, "_MEIPASS", "")) / "VERSION"
    if getattr(sys, "frozen", False) and bundled.is_file():
        return bundled.read_text().strip()
    return "0.0.0+unknown"


__version__ = _read()
