from __future__ import annotations

import hashlib
import re
import struct
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import sqlite_vec

from coderag._sqlite import sqlite3
from coderag.config import load_config


class StoreError(RuntimeError):
    pass


@dataclass(slots=True)
class ChunkIn:
    start_line: int
    end_line: int
    kind: str
    text: str
    symbol: str = ""  # space-separated names defined in the chunk; feeds FTS

    @property
    def text_hash(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()


@dataclass(slots=True)
class SymbolIn:
    name: str
    kind: str
    start_line: int
    end_line: int
    chunk_id: int | None = None


@dataclass(slots=True)
class IndexInfo:
    path: Path
    size: int
    schema_version: int | None  # None: unreadable or not a CodeRAG index


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug:
        raise StoreError(f"cannot derive an index name from {name!r}")
    return slug


def cache_key(model: str, text: str) -> str:
    return hashlib.sha256(f"{model}\0{text}".encode()).hexdigest()


def _pack(vec: Sequence[float]) -> bytes:
    return sqlite_vec.serialize_float32(list(vec))


def _unpack(blob: bytes) -> list[float]:
    return list(struct.unpack(f"{len(blob) // 4}f", blob))


# One statement per entry: executescript() COMMITs, which would break the migration savepoint.
_M1_STATEMENTS = (
    """CREATE TABLE files (
        id INTEGER PRIMARY KEY,
        path TEXT NOT NULL UNIQUE,
        mtime REAL NOT NULL,
        size INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        lang TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE chunks (
        id INTEGER PRIMARY KEY,
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        start_line INTEGER NOT NULL,
        end_line INTEGER NOT NULL,
        kind TEXT NOT NULL DEFAULT '',
        symbol TEXT NOT NULL DEFAULT '',
        text TEXT NOT NULL,
        text_hash TEXT NOT NULL
    )""",
    "CREATE INDEX chunks_file ON chunks(file_id)",
    """CREATE TABLE symbols (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT '',
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        start_line INTEGER NOT NULL,
        end_line INTEGER NOT NULL,
        chunk_id INTEGER REFERENCES chunks(id) ON DELETE CASCADE
    )""",
    "CREATE INDEX symbols_name ON symbols(name)",
    "CREATE INDEX symbols_file ON symbols(file_id)",
    # Plain (not external-content) FTS5: path and symbol names are not columns of chunks, so
    # rowid = chunks.id is kept by insert_chunks plus this trigger (it also fires on CASCADE).
    "CREATE VIRTUAL TABLE chunks_fts USING fts5(text, path, symbols)",
    """CREATE TRIGGER chunks_fts_delete AFTER DELETE ON chunks BEGIN
        DELETE FROM chunks_fts WHERE rowid = old.id;
    END""",
    "CREATE TABLE embed_cache (key TEXT PRIMARY KEY, vector BLOB NOT NULL)",
)


def _m1_initial(db: sqlite3.Connection) -> None:
    for stmt in _M1_STATEMENTS:
        db.execute(stmt)


# Append only; the list index + 1 is the schema version.
MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [_m1_initial]


class Store:
    def __init__(self, db: sqlite3.Connection, path: Path) -> None:
        self.db = db
        self.path = path

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def tx(self) -> Iterator[None]:
        # Savepoints nest, so every method can be its own unit and still compose.
        self.db.execute("SAVEPOINT coderag")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK TO coderag")
            self.db.execute("RELEASE coderag")
            raise
        self.db.execute("RELEASE coderag")

    def get_meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    @property
    def schema_version(self) -> int:
        return int(self.get_meta("schema_version") or 0)

    def _has_vec_table(self) -> bool:
        return (
            self.db.execute("SELECT 1 FROM sqlite_master WHERE name = 'chunk_vec'").fetchone()
            is not None
        )

    def _chunk_ids(self, file_id: int) -> list[int]:
        rows = self.db.execute("SELECT id FROM chunks WHERE file_id = ?", (file_id,))
        return [r[0] for r in rows]

    def _clear_file(self, file_id: int) -> None:
        if self._has_vec_table():
            self.db.executemany(
                "DELETE FROM chunk_vec WHERE rowid = ?", [(i,) for i in self._chunk_ids(file_id)]
            )
        self.db.execute("DELETE FROM symbols WHERE file_id = ?", (file_id,))
        self.db.execute("DELETE FROM chunks WHERE file_id = ?", (file_id,))

    def upsert_file(self, path: str, mtime: float, size: int, sha256: str, lang: str = "") -> int:
        """Insert or update a file row, dropping its old chunks, symbols and vectors."""
        with self.tx():
            row = self.db.execute("SELECT id FROM files WHERE path = ?", (path,)).fetchone()
            if row is None:
                cur = self.db.execute(
                    "INSERT INTO files(path, mtime, size, sha256, lang) VALUES (?, ?, ?, ?, ?)",
                    (path, mtime, size, sha256, lang),
                )
                assert cur.lastrowid is not None
                return cur.lastrowid
            file_id = row[0]
            self._clear_file(file_id)
            self.db.execute(
                "UPDATE files SET mtime = ?, size = ?, sha256 = ?, lang = ? WHERE id = ?",
                (mtime, size, sha256, lang, file_id),
            )
            return file_id

    def get_file(self, path: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM files WHERE path = ?", (path,)).fetchone()

    def delete_file(self, path: str) -> bool:
        with self.tx():
            row = self.db.execute("SELECT id FROM files WHERE path = ?", (path,)).fetchone()
            if row is None:
                return False
            self._clear_file(row[0])
            self.db.execute("DELETE FROM files WHERE id = ?", (row[0],))
            return True

    def insert_chunks(self, file_id: int, chunks: Iterable[ChunkIn]) -> list[int]:
        with self.tx():
            row = self.db.execute("SELECT path FROM files WHERE id = ?", (file_id,)).fetchone()
            if row is None:
                raise StoreError(f"insert_chunks: no file with id {file_id}")
            ids = []
            for c in chunks:
                cur = self.db.execute(
                    "INSERT INTO chunks(file_id, start_line, end_line, kind, symbol, text,"
                    " text_hash) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (file_id, c.start_line, c.end_line, c.kind, c.symbol, c.text, c.text_hash),
                )
                assert cur.lastrowid is not None
                self.db.execute(
                    "INSERT INTO chunks_fts(rowid, text, path, symbols) VALUES (?, ?, ?, ?)",
                    (cur.lastrowid, c.text, row[0], c.symbol),
                )
                ids.append(cur.lastrowid)
            return ids

    def insert_symbols(self, file_id: int, symbols: Iterable[SymbolIn]) -> None:
        self.db.executemany(
            "INSERT INTO symbols(name, kind, file_id, start_line, end_line, chunk_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [(s.name, s.kind, file_id, s.start_line, s.end_line, s.chunk_id) for s in symbols],
        )

    def touch_file(self, path: str, mtime: float, size: int) -> None:
        self.db.execute("UPDATE files SET mtime = ?, size = ? WHERE path = ?", (mtime, size, path))

    def file_states(self) -> dict[str, tuple[float, int, str]]:
        rows = self.db.execute("SELECT path, mtime, size, sha256 FROM files")
        return {r[0]: (r[1], r[2], r[3]) for r in rows}

    def count(self, table: str) -> int:
        assert table in ("files", "chunks", "symbols")
        return self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def count_vectors(self) -> int:
        if not self._has_vec_table():
            return 0
        return self.db.execute("SELECT count(*) FROM chunk_vec").fetchone()[0]

    def count_missing_vectors(self) -> int:
        # Vectors are only ever stored for existing chunks and dropped with them, so the
        # difference is exact; the NOT EXISTS lookup over vec0 is ~100x slower.
        return self.count("chunks") - self.count_vectors()

    def chunks_missing_vectors(self, limit: int) -> list[sqlite3.Row]:
        """Chunks without a vector row (id, path, start_line, end_line, symbol, text)."""
        sql = (
            "SELECT c.id, f.path, c.start_line, c.end_line, c.symbol, c.text"
            " FROM chunks c JOIN files f ON f.id = c.file_id"
        )
        if self._has_vec_table():
            sql += " WHERE NOT EXISTS (SELECT 1 FROM chunk_vec v WHERE v.rowid = c.id)"
        return self.db.execute(sql + " ORDER BY c.id LIMIT ?", (limit,)).fetchall()

    def put_cached_vectors(self, model: str, items: dict[str, Sequence[float]]) -> None:
        """Cache vectors keyed by sha256(model + text); `items` maps text to vector."""
        self.db.executemany(
            "INSERT OR REPLACE INTO embed_cache(key, vector) VALUES (?, ?)",
            [(cache_key(model, t), _pack(v)) for t, v in items.items()],
        )

    def get_cached_vectors(self, model: str, texts: Iterable[str]) -> dict[str, list[float]]:
        """Cached vectors for the texts that have one; misses are absent from the result.

        One query per batch of keys instead of one per text, so a long mostly-cached
        text list isn't N+1'd. Keys are batched at 500 to stay well inside sqlite's
        999-parameter limit.
        """
        out: dict[str, list[float]] = {}
        keys: list[str] = []
        key_to_text: dict[str, str] = {}
        for t in dict.fromkeys(texts):
            k = cache_key(model, t)
            if k not in key_to_text:
                key_to_text[k] = t
                keys.append(k)
        for i in range(0, len(keys), 500):
            chunk = keys[i : i + 500]
            placeholders = ", ".join("?" * len(chunk))
            rows = self.db.execute(
                f"SELECT key, vector FROM embed_cache WHERE key IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                out[key_to_text[row[0]]] = _unpack(row[1])
        return out

    def ensure_vectors(self, model: str, dim: int) -> None:
        """Fix model and dimension on first use; later calls must match."""
        stored_dim = self.get_meta("embed_dim")
        stored_model = self.get_meta("embed_model")
        if stored_dim is None:
            self.db.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS chunk_vec USING vec0("
                f"embedding float[{int(dim)}])"
            )
            self.set_meta("embed_dim", str(dim))
            self.set_meta("embed_model", model)
            return
        if int(stored_dim) != dim:
            raise StoreError(
                f"vector dimension {dim} does not match this index ({stored_dim}, model"
                f" {stored_model!r}); reindex with --fresh to change the model"
            )
        if stored_model != model:
            raise StoreError(
                f"index was built with model {stored_model!r}, got {model!r};"
                " reindex with --fresh to change the model"
            )

    def insert_vectors(self, model: str, items: Sequence[tuple[int, Sequence[float]]]) -> None:
        """Store chunk vectors. The first call fixes the model and dimension of this index."""
        if not items:
            return
        with self.tx():
            dim = len(items[0][1])
            bad = next((cid for cid, v in items if len(v) != dim), None)
            if bad is not None:
                raise StoreError(f"vectors in one batch differ in dimension (chunk {bad})")
            self.ensure_vectors(model, dim)
            self.db.executemany(
                "INSERT INTO chunk_vec(rowid, embedding) VALUES (?, ?)",
                [(cid, _pack(v)) for cid, v in items],
            )

    def knn(self, vector: Sequence[float], k: int) -> list[tuple[int, float]]:
        """Nearest chunks as (chunk_id, distance), closest first."""
        if not self._has_vec_table():
            return []
        dim = int(self.get_meta("embed_dim") or 0)
        if len(vector) != dim:
            raise StoreError(f"query vector dimension {len(vector)} does not match index ({dim})")
        rows = self.db.execute(
            "SELECT rowid, distance FROM chunk_vec WHERE embedding MATCH ? AND k = ?"
            " ORDER BY distance",
            (_pack(vector), k),
        )
        return [(r[0], r[1]) for r in rows]


def _migrate(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    row = db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    current = int(row[0]) if row else 0
    if current > len(MIGRATIONS):
        raise StoreError(
            f"index schema version {current} is newer than this CodeRAG ({len(MIGRATIONS)})"
        )
    for version, migration in enumerate(MIGRATIONS[current:], start=current + 1):
        db.execute("SAVEPOINT migrate")
        try:
            migration(db)
            db.execute(
                "INSERT INTO meta(key, value) VALUES ('schema_version', ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(version),),
            )
            if version == 1:
                db.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES ('created_at', ?)",
                    (datetime.now(UTC).isoformat(timespec="seconds"),),
                )
        except BaseException:
            db.execute("ROLLBACK TO migrate")
            db.execute("RELEASE migrate")
            raise
        db.execute("RELEASE migrate")


def open_store(repo: str | Path, data_dir: Path | None = None) -> Store:
    """Open (creating and migrating) a repo's index: a Path is used as is, a str is a repo
    name turned into `<data_dir>/<slug>.sqlite`."""
    if isinstance(repo, Path):
        path = repo
    else:
        path = (data_dir or load_config().data_dir) / f"{slugify(repo)}.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None: we manage transactions with savepoints (Store.tx).
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA foreign_keys = ON")
        if not hasattr(db, "enable_load_extension"):
            raise StoreError(
                "this Python's sqlite3 was built without extension loading; use a Python"
                " whose sqlite3 supports enable_load_extension"
            )
        db.enable_load_extension(True)
        sqlite_vec.load(db)
        db.enable_load_extension(False)
        _migrate(db)
    except BaseException:
        db.close()
        raise
    return Store(db, path)


def list_index_files(data_dir: Path) -> list[IndexInfo]:
    out = []
    for p in sorted(data_dir.glob("*.sqlite")):
        version: int | None = None
        try:
            db = sqlite3.connect(f"{p.as_uri()}?mode=ro", uri=True)
            try:
                row = db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
                version = int(row[0]) if row else None
            finally:
                db.close()
        except (sqlite3.Error, ValueError):
            pass
        out.append(IndexInfo(path=p, size=p.stat().st_size, schema_version=version))
    return out


def read_index_meta(path: Path) -> dict[str, str]:
    """The meta table of an index, read-only (no migration, no extension); {} if unreadable."""
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        try:
            return {k: v for k, v in db.execute("SELECT key, value FROM meta")}
        finally:
            db.close()
    except sqlite3.Error:
        return {}
