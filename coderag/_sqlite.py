"""The sqlite3 module to use: the stdlib one, unless it was built without extension loading
(uv's python-build-standalone on macOS), then sqlean.py, a drop-in copy that has it. sqlite-vec
needs `enable_load_extension`. Everything that opens an index imports `sqlite3` from here, so
connections and exception classes come from the same module."""

import sqlite3 as _stdlib

if hasattr(_stdlib.Connection, "enable_load_extension"):
    sqlite3 = _stdlib
else:
    try:
        import sqlean as sqlite3
    except ImportError:  # store.open_index reports the missing support
        sqlite3 = _stdlib

__all__ = ["sqlite3"]
