import os
import shutil
import threading
import time

import pytest
from conftest import git_init, write

from coderag import indexer
from coderag.indexer import (
    IndexerError,
    IndexLocked,
    discover_repos,
    embed_text,
    index_paths,
    index_repo,
    prune_indexes,
    remove_repo_index,
    repo_lock,
)
from coderag.store import open_store

PY = "def alpha():\n    return 1\n\n\ndef beta():\n    return 2\n"


@pytest.fixture
def repo(cfg):
    r = git_init(cfg.projects_root / "app")
    write(r, "a.py", PY)
    write(r, "docs/readme.md", "# Title\n\nSome words about the project.\n")
    write(r, "blob.bin", b"\x00\x01\x02" * 50)
    write(r, "big.txt", "y" * (cfg.max_file_bytes + 1))
    write(r, ".env", "SECRET=1")
    return r


def rows(cfg, repo, sql):
    with open_store(indexer.index_path(cfg, repo)) as st:
        return st.db.execute(sql).fetchall()


def test_discover_repos(cfg):
    git_init(cfg.projects_root / "one")
    (cfg.projects_root / "two" / ".git").mkdir(parents=True)  # a .git dir
    (cfg.projects_root / "three").mkdir()
    (cfg.projects_root / "three" / ".git").write_text("gitdir: elsewhere\n")  # worktree file
    (cfg.projects_root / "notrepo").mkdir()
    (cfg.projects_root / ".hidden").mkdir()
    (cfg.projects_root / "plain.txt").write_text("file\n")
    git_init(cfg.projects_root / "hiiboss-selly")
    cfg.ignore_file.write_text("/hiiboss-selly/\n")
    names = [p.name for p in discover_repos(cfg)]
    assert names == ["notrepo", "one", "three", "two"]


def test_full_index_then_incremental(cfg, repo):
    s = index_repo(cfg, repo, embed=False)
    assert s.files_seen == 4  # .env is never a candidate; blob.bin and big.txt get skipped
    assert s.files_changed == 2
    assert s.files_skipped == 2  # blob.bin, big.txt
    assert s.chunks > 0 and s.symbols >= 2
    assert {r[0] for r in rows(cfg, repo, "SELECT path FROM files")} == {"a.py", "docs/readme.md"}
    assert rows(cfg, repo, "SELECT value FROM meta WHERE key='repo_path'")[0][0] == str(repo)

    again = index_repo(cfg, repo, embed=False)
    assert again.files_changed == 0 and again.chunks == 0

    time.sleep(0.01)
    write(repo, "a.py", PY + "\n\ndef gamma():\n    return 3\n")
    third = index_repo(cfg, repo, embed=False)
    assert third.files_changed == 1
    names = {r[0] for r in rows(cfg, repo, "SELECT name FROM symbols")}
    assert "gamma" in names


def test_touch_without_content_change_keeps_chunks(cfg, repo):
    index_repo(cfg, repo, embed=False)
    before = rows(cfg, repo, "SELECT id FROM chunks ORDER BY id")
    p = repo / "a.py"
    os.utime(p, (1_000_000, 1_000_000))
    s = index_repo(cfg, repo, embed=False)
    assert s.files_changed == 0 and s.chunks == 0
    assert rows(cfg, repo, "SELECT id FROM chunks ORDER BY id") == before
    assert rows(cfg, repo, "SELECT mtime FROM files WHERE path='a.py'")[0][0] == 1_000_000


def test_delete_and_newly_ignored_remove_rows(cfg, repo, embedder):
    index_repo(cfg, repo, embedder=embedder)
    assert rows(cfg, repo, "SELECT count(*) FROM chunk_vec")[0][0] > 0
    (repo / "a.py").unlink()
    write(repo, ".gitignore", "docs/\n")
    s = index_repo(cfg, repo, embedder=embedder)
    assert s.files_deleted == 2
    assert {r[0] for r in rows(cfg, repo, "SELECT path FROM files")} == {".gitignore"}
    assert rows(cfg, repo, "SELECT count(*) FROM symbols")[0][0] == 0
    assert (
        rows(cfg, repo, "SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH 'alpha'")[0][0] == 0
    )
    n_chunks = rows(cfg, repo, "SELECT count(*) FROM chunks")[0][0]
    assert rows(cfg, repo, "SELECT count(*) FROM chunk_vec")[0][0] == n_chunks


def test_file_becoming_binary_is_dropped(cfg, repo):
    index_repo(cfg, repo, embed=False)
    time.sleep(0.01)
    write(repo, "a.py", b"\x00\x01binary now" * 10)
    s = index_repo(cfg, repo, embed=False)
    assert s.files_deleted == 1
    assert rows(cfg, repo, "SELECT count(*) FROM files WHERE path='a.py'")[0][0] == 0


def test_fresh_rebuilds(cfg, repo):
    index_repo(cfg, repo, embed=False)
    with open_store(indexer.index_path(cfg, repo)) as st:
        st.set_meta("marker", "old")
    s = index_repo(cfg, repo, embed=False, fresh=True)
    assert s.files_changed == 2
    assert rows(cfg, repo, "SELECT count(*) FROM meta WHERE key='marker'")[0][0] == 0


def test_embedding_stores_vectors_and_uses_cache(cfg, repo, embedder, server):
    s = index_repo(cfg, repo, embedder=embedder)
    n = rows(cfg, repo, "SELECT count(*) FROM chunks")[0][0]
    assert s.embedded == n and s.pending == 0
    assert rows(cfg, repo, "SELECT count(*) FROM chunk_vec")[0][0] == n
    assert rows(cfg, repo, "SELECT value FROM meta WHERE key='embed_dim'")[0][0] == "4"
    sent = server.texts

    again = index_repo(cfg, repo, embedder=embedder)
    assert again.embedded == 0 and server.texts == sent

    # --fresh drops the index but the vectors would come from the cache: it is dropped too,
    # so a fresh index embeds again.
    index_repo(cfg, repo, embedder=embedder, fresh=True)
    assert server.texts > sent


def test_embed_text_header():
    assert embed_text("a.py", 3, 9, "alpha beta", "body") == "a.py:3-9 alpha beta\nbody"
    assert embed_text("a.py", 3, 9, "", "body") == "a.py:3-9\nbody"


def test_embed_unavailable_records_pending_and_later_fills(cfg, repo, embedder, server):
    server.down = True
    s = index_repo(cfg, repo, embedder=embedder)
    n = rows(cfg, repo, "SELECT count(*) FROM chunks")[0][0]
    assert s.embed_unavailable and s.pending == n and s.embedded == 0
    assert rows(cfg, repo, "SELECT value FROM meta WHERE key='pending'")[0][0] == str(n)
    assert rows(cfg, repo, "SELECT count(*) FROM chunks_fts")[0][0] == n  # keyword search works

    server.down = False
    s2 = index_repo(cfg, repo, embedder=embedder)
    assert s2.files_changed == 0 and s2.embedded == n and s2.pending == 0
    assert rows(cfg, repo, "SELECT value FROM meta WHERE key='pending'")[0][0] == "0"


def test_no_embed_leaves_pending(cfg, repo):
    s = index_repo(cfg, repo, embed=False)
    assert s.pending == s.chunks > 0 and s.embedded == 0


def test_model_mismatch_is_a_clear_error(cfg, repo, embedder):
    index_repo(cfg, repo, embedder=embedder)
    write(repo, "b.py", "def new_thing():\n    pass\n")
    cfg.embed.model = "other-model"
    with pytest.raises(IndexerError, match="--fresh"):
        index_repo(cfg, repo, embedder=embedder)


def test_dimension_mismatch_is_a_clear_error(cfg, repo, embedder):
    index_repo(cfg, repo, embed=False)
    with open_store(indexer.index_path(cfg, repo)) as st:
        st.ensure_vectors(cfg.embed.model, 8)  # as if built with an 8-d model
    with pytest.raises(IndexerError, match="--fresh"):
        index_repo(cfg, repo, embedder=embedder)


def test_lock_contention(cfg, repo):
    held = threading.Event()
    release = threading.Event()

    def hold():
        with repo_lock(cfg, repo):
            held.set()
            release.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    assert held.wait(5)
    try:
        with pytest.raises(IndexLocked):
            index_repo(cfg, repo, embed=False, wait=False)
        with pytest.raises(IndexLocked):
            index_paths(cfg, repo, ["a.py"], None, wait=False)
    finally:
        release.set()
        t.join()
    assert index_repo(cfg, repo, embed=False, wait=False).files_changed == 2


def test_index_paths(cfg, repo, embedder):
    index_repo(cfg, repo, embedder=embedder)
    time.sleep(0.01)
    write(repo, "a.py", PY + "\n\ndef delta():\n    return 4\n")
    write(repo, "new.py", "def fresh_one():\n    return 5\n")
    (repo / "docs" / "readme.md").unlink()
    write(repo, ".env", "SECRET=2")
    s = index_paths(cfg, repo, ["a.py", "new.py", "docs/readme.md", ".env", "nope.py"], embedder)
    assert s.files_changed == 2 and s.files_deleted == 1 and s.pending == 0
    paths = {r[0] for r in rows(cfg, repo, "SELECT path FROM files")}
    assert paths == {"a.py", "new.py"}
    n = rows(cfg, repo, "SELECT count(*) FROM chunks")[0][0]
    assert rows(cfg, repo, "SELECT count(*) FROM chunk_vec")[0][0] == n


def test_prune_indexes_missing_and_excluded(cfg, tmp_path):
    gone = cfg.projects_root / "gone"
    gone.mkdir()
    write(gone, "a.py", PY)
    index_repo(cfg, gone, embed=False)
    shutil.rmtree(gone)

    excluded = cfg.projects_root / "secret"
    excluded.mkdir()
    write(excluded, "a.py", PY)
    index_repo(cfg, excluded, embed=False)
    cfg.ignore_file.write_text("/secret/\n")

    outside = tmp_path / "elsewhere" / "ext"
    outside.mkdir(parents=True)
    write(outside, "a.py", PY)
    index_repo(cfg, outside, embed=False)
    shutil.rmtree(outside)

    # An index without repo_path metadata is left untouched.
    with open_store("nometa", cfg.data_dir):
        pass

    dry = prune_indexes(cfg, dry_run=True)
    assert [(e.name, e.reason) for e in dry] == [("ext", "missing"), ("gone", "missing")]
    assert indexer.index_path(cfg, gone).exists()
    assert indexer.index_path(cfg, outside).exists()

    # only_under_root keeps missing repos indexed outside projects_root.
    under = prune_indexes(cfg, only_under_root=True)
    assert [(e.name, e.reason) for e in under] == [("gone", "missing")]
    assert not indexer.index_path(cfg, gone).exists()
    assert indexer.index_path(cfg, outside).exists()
    assert indexer.index_path(cfg, excluded).exists()
    assert (cfg.data_dir / "nometa.sqlite").exists()

    # include_excluded=True prunes excluded repos under root; outside missing is also pruned.
    both = prune_indexes(cfg, include_excluded=True)
    assert [(e.name, e.reason) for e in both] == [("ext", "missing"), ("secret", "excluded")]
    assert not indexer.index_path(cfg, excluded).exists()
    assert not indexer.index_path(cfg, outside).exists()
    assert (cfg.data_dir / "nometa.sqlite").exists()


def test_prune_indexes_skips_when_root_missing(cfg):
    app = cfg.projects_root / "app"
    app.mkdir()
    write(app, "a.py", PY)
    index_repo(cfg, app, embed=False)
    shutil.rmtree(cfg.projects_root)
    assert prune_indexes(cfg) == []
    assert indexer.index_path(cfg, app).exists()


def test_prune_indexes_skips_locked(cfg):
    gone = cfg.projects_root / "gone"
    gone.mkdir()
    write(gone, "a.py", PY)
    index_repo(cfg, gone, embed=False)
    shutil.rmtree(gone)

    held = threading.Event()
    release = threading.Event()

    def hold():
        with repo_lock(cfg, gone):
            held.set()
            release.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    assert held.wait(5)
    try:
        assert prune_indexes(cfg, wait=False) == []
        assert indexer.index_path(cfg, gone).exists()
    finally:
        release.set()
        t.join()

    pruned = prune_indexes(cfg, wait=False)
    assert [e.name for e in pruned] == ["gone"]
    assert not indexer.index_path(cfg, gone).exists()


def test_remove_repo_index(cfg):
    app = cfg.projects_root / "app"
    app.mkdir()
    write(app, "a.py", PY)
    index_repo(cfg, app, embed=False)

    # Existing directory is never removed.
    assert remove_repo_index(cfg, "app") is None
    assert indexer.index_path(cfg, app).exists()

    # Missing directory removes the index.
    shutil.rmtree(app)
    removed = remove_repo_index(cfg, "app")
    assert removed == indexer.index_path(cfg, app)
    assert not removed.exists()
    assert remove_repo_index(cfg, "app") is None

    # Missing projects_root returns None without deleting.
    other = cfg.projects_root / "other"
    other.mkdir()
    write(other, "a.py", PY)
    index_repo(cfg, other, embed=False)
    shutil.rmtree(cfg.projects_root)
    assert remove_repo_index(cfg, "other") is None
    assert indexer.index_path(cfg, other).exists()
