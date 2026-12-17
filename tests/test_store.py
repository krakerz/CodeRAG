import sqlite3

import pytest

from coderag import store as store_mod
from coderag.store import ChunkIn, StoreError, SymbolIn, list_index_files, open_store, slugify


@pytest.fixture
def st(tmp_path):
    with open_store("My Repo", tmp_path) as s:
        yield s


def add_file(st, path="src/app.py", chunks=None):
    fid = st.upsert_file(path, 1.0, 10, "abc", "python")
    chunks = chunks or [ChunkIn(1, 5, "function", "def parse_config(): pass", "parse_config")]
    return fid, st.insert_chunks(fid, chunks)


def count(st, table):
    return st.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_slug_and_path(tmp_path):
    assert slugify("My_Repo.2") == "my-repo-2"
    with open_store("My_Repo.2", tmp_path) as s:
        assert s.path == tmp_path / "my-repo-2.sqlite"


def test_create_and_migrate_idempotent(tmp_path):
    with open_store("r", tmp_path) as s:
        v, created = s.schema_version, s.get_meta("created_at")
        assert v == len(store_mod.MIGRATIONS) and created
        assert s.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert s.db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with open_store("r", tmp_path) as s:
        assert s.schema_version == v
        assert s.get_meta("created_at") == created


def test_migrations_applied_in_order(tmp_path, monkeypatch):
    with open_store("r", tmp_path):
        pass

    def m2(db):
        db.execute("CREATE TABLE extra (x)")

    monkeypatch.setattr(store_mod, "MIGRATIONS", [*store_mod.MIGRATIONS, m2])
    with open_store("r", tmp_path) as s:
        assert s.schema_version == 2
        assert s.db.execute("SELECT 1 FROM sqlite_master WHERE name='extra'").fetchone()


def test_newer_schema_refused(tmp_path):
    with open_store("r", tmp_path) as s:
        s.set_meta("schema_version", "99")
    with pytest.raises(StoreError, match="newer"):
        open_store("r", tmp_path)


def test_upsert_replaces_old_rows(st):
    fid, _ = add_file(st)
    fid2 = st.upsert_file("src/app.py", 2.0, 11, "def", "python")
    assert fid2 == fid
    assert count(st, "chunks") == 0 and count(st, "chunks_fts") == 0
    assert st.get_file("src/app.py")["sha256"] == "def"


def test_fts_by_symbol_and_path(st):
    add_file(st)
    add_file(st, "lib/other.py", [ChunkIn(1, 2, "function", "x = 1", "helper")])
    q = "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?"
    by_symbol = st.db.execute(q, ("symbols:parse_config",)).fetchall()
    assert len(by_symbol) == 1
    by_path = st.db.execute(q, ("path:lib",)).fetchall()
    assert len(by_path) == 1 and by_path[0][0] != by_symbol[0][0]
    assert len(st.db.execute(q, ("parse_config",)).fetchall()) == 1


def test_delete_cascades_fts_symbols_vec(st):
    fid, ids = add_file(st)
    st.insert_symbols(fid, [SymbolIn("parse_config", "function", 1, 5, ids[0])])
    st.insert_vectors("m", [(ids[0], [1.0, 0.0, 0.0])])
    _, keep_ids = add_file(st, "keep.py")
    st.insert_vectors("m", [(keep_ids[0], [0.0, 1.0, 0.0])])
    assert st.delete_file("src/app.py") is True
    assert st.delete_file("src/app.py") is False
    assert count(st, "files") == 1 and count(st, "chunks") == 1
    assert count(st, "symbols") == 0
    assert count(st, "chunks_fts") == 1
    assert count(st, "chunk_vec") == 1
    assert [i for i, _ in st.knn([1.0, 0.0, 0.0], 5)] == keep_ids


def test_raw_file_row_delete_cascades_fts(st):
    add_file(st)
    st.db.execute("DELETE FROM files")
    assert count(st, "chunks") == 0 and count(st, "chunks_fts") == 0


def test_upsert_clears_vectors(st):
    _, ids = add_file(st)
    st.insert_vectors("m", [(ids[0], [1.0, 0.0])])
    st.upsert_file("src/app.py", 2.0, 11, "def")
    assert count(st, "chunk_vec") == 0


def test_knn_nearest(st):
    chunks = [ChunkIn(i, i, "block", f"t{i}") for i in range(3)]
    _, ids = add_file(st, chunks=chunks)
    vecs = [[1.0, 0.0], [0.0, 1.0], [0.7, 0.7]]
    st.insert_vectors("m", list(zip(ids, vecs, strict=True)))
    assert st.get_meta("embed_dim") == "2" and st.get_meta("embed_model") == "m"
    hits = st.knn([0.9, 0.1], 3)
    assert [i for i, _ in hits] == [ids[0], ids[2], ids[1]]
    assert hits[0][1] < hits[1][1] < hits[2][1]


def test_knn_without_vectors_is_empty(st):
    assert st.knn([1.0], 3) == []


def test_dim_and_model_mismatch(st):
    _, ids = add_file(st, chunks=[ChunkIn(1, 1, "b", "a"), ChunkIn(2, 2, "b", "b")])
    st.insert_vectors("m", [(ids[0], [1.0, 0.0])])
    with pytest.raises(StoreError, match="dimension 3 does not match"):
        st.insert_vectors("m", [(ids[1], [1.0, 0.0, 0.0])])
    with pytest.raises(StoreError, match="model"):
        st.insert_vectors("other", [(ids[1], [1.0, 0.0])])
    with pytest.raises(StoreError, match="dimension"):
        st.knn([1.0], 1)
    assert count(st, "chunk_vec") == 1


def test_mixed_dims_in_one_batch_rejected(st):
    _, ids = add_file(st, chunks=[ChunkIn(1, 1, "b", "a"), ChunkIn(2, 2, "b", "b")])
    with pytest.raises(StoreError, match="differ"):
        st.insert_vectors("m", [(ids[0], [1.0, 0.0]), (ids[1], [1.0])])
    assert st.get_meta("embed_dim") is None


def test_embed_cache_hit_and_miss(st):
    st.put_cached_vectors("m1", {"hello": [0.5, 0.25], "world": [1.0, 2.0]})
    got = st.get_cached_vectors("m1", ["hello", "world", "hello", "missing"])
    assert got == {"hello": [0.5, 0.25], "world": [1.0, 2.0]}
    assert st.get_cached_vectors("m2", ["hello"]) == {}


def test_tx_rolls_back(st):
    with pytest.raises(RuntimeError), st.tx():
        st.set_meta("k", "v")
        raise RuntimeError
    assert st.get_meta("k") is None


def test_list_index_files(tmp_path):
    with open_store("a", tmp_path):
        pass
    (tmp_path / "junk.sqlite").write_text("not a db")
    infos = {i.path.name: i for i in list_index_files(tmp_path)}
    assert infos["a.sqlite"].schema_version == 1 and infos["a.sqlite"].size > 0
    assert infos["junk.sqlite"].schema_version is None


def test_open_by_path(tmp_path):
    p = tmp_path / "sub" / "x.sqlite"
    with open_store(p) as s:
        assert s.path == p
    assert sqlite3.connect(p).execute("SELECT count(*) FROM files").fetchone()[0] == 0
