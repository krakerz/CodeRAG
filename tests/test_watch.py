import os
import shutil
import threading
from pathlib import Path

from watchfiles import Change

from coderag.ignore import Ignorer
from coderag.indexer import index_path, index_repo
from coderag.watch import Plan, Watcher, make_filter, plan_events

ROOT = Path("/p")


def plan(
    changes, known=("app",), dirs=("app", "newrepo", "plain"), excluded=("secret",), ignored=()
):
    return plan_events(
        [(c, str(ROOT / p)) for c, p in changes],
        ROOT,
        set(known),
        is_dir=lambda n: n in dirs,
        excluded=lambda n: n in excluded,
        ignored=lambda n, rel: rel in ignored,
        ignore_file=ROOT / ".coderagignore",
    )


def test_groups_paths_by_repo():
    p = plan(
        [
            (Change.modified, "app/a.py"),
            (Change.added, "app/sub/b.py"),
            (Change.deleted, "app/c.py"),
            (Change.modified, "app/a.py"),
        ]
    )
    assert p.reindex == {"app": {"a.py", "sub/b.py", "c.py"}}
    assert not (p.new_repos or p.removed_repos or p.rescan)


def test_ignored_and_excluded_paths_dropped():
    p = plan(
        [(Change.modified, "app/skip.py"), (Change.modified, "secret/x.py")],
        ignored=("skip.py",),
    )
    assert not p


def test_new_repo_detected_by_dir_or_file_events():
    assert plan([(Change.added, "newrepo")]).new_repos == {"newrepo"}
    assert plan([(Change.added, "plain")]).new_repos == {"plain"}
    p = plan([(Change.added, "newrepo/a.py")])
    assert p.new_repos == {"newrepo"} and not p.reindex
    assert not plan([(Change.added, "file.txt")], dirs=("app",)).new_repos
    assert not plan([(Change.added, ".hidden")], dirs=("app", ".hidden")).new_repos
    assert not plan([(Change.added, ".hidden/a.py")], dirs=("app", ".hidden")).new_repos
    assert not plan([(Change.added, "secret")], dirs=("secret",)).new_repos


def test_removed_repo_is_reported_not_reindexed():
    p = plan(
        [
            (Change.deleted, "app"),
            (Change.deleted, "app/a.py"),
            (Change.deleted, "app/.gitignore"),
        ]
    )
    assert p.removed_repos == {"app"} and not p.reindex and not p.rescan


def test_gitignore_change_triggers_rescan_of_repo():
    p = plan([(Change.modified, "app/.gitignore"), (Change.modified, "app/a.py")])
    assert p.rescan == {"app"} and "app" not in p.reindex


def test_ignore_file_change_rescans_everything():
    assert plan([(Change.modified, ".coderagignore")]).rescan_all


def test_filter_drops_junk_early(cfg):
    from conftest import git_init, write

    repo = git_init(cfg.projects_root / "app")
    write(repo, "src/a.py")
    cfg.ignore_file.write_text("/hidden/\n")
    accept = make_filter(cfg, Ignorer(cfg))
    root = cfg.projects_root
    assert accept(Change.modified, str(root / "app/src/a.py"))
    assert not accept(Change.modified, str(root / "app/node_modules/x/y.js"))
    assert not accept(Change.modified, str(root / "app/.git/index"))
    assert not accept(Change.added, str(root / "app/.git"))
    assert not accept(Change.modified, str(root / ".hidden/a.py"))
    assert not accept(Change.modified, str(root / "hidden/a.py"))
    assert not accept(Change.modified, "/elsewhere/a.py")
    assert accept(Change.modified, str(cfg.ignore_file))


def _plan_at(root: Path, raw: str):
    return plan_events(
        [(Change.modified, raw)],
        root,
        {"app"},
        is_dir=lambda n: True,
        excluded=lambda n: False,
        ignored=lambda n, rel: False,
    )


def test_event_under_realpath_of_symlinked_root(tmp_path):
    real = tmp_path / "real"
    (real / "app").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real)
    p = _plan_at(link, str(real / "app" / "a.py"))
    assert p.reindex == {"app": {"a.py"}}


def test_case_changed_path_on_windows(monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr("os.path.normcase", str.lower)
    assert _plan_at(Path("/Proj"), "/proj/app/a.py").reindex == {"app": {"a.py"}}
    if os.name != "nt":  # WindowsPath compares case-insensitively on its own
        monkeypatch.setattr("sys.platform", "linux")
        assert not _plan_at(Path("/Proj"), "/proj/app/a.py")


def test_watcher_apply_prunes_removed_repo(cfg, embedder):
    from conftest import write

    gone = cfg.projects_root / "gone"
    gone.mkdir()
    write(gone, "a.py", "def f():\n    return 1\n")
    index_repo(cfg, gone, embed=False)

    still = cfg.projects_root / "still"
    still.mkdir()
    write(still, "a.py", "def g():\n    return 2\n")
    index_repo(cfg, still, embed=False)

    shutil.rmtree(gone)
    w = Watcher(cfg, embedder, threading.Event())
    w.repos = {"gone": gone, "still": still}
    w.pending = {"gone": 1, "still": 1}
    w.apply(Plan(removed_repos={"gone", "still"}))

    assert not index_path(cfg, gone).exists()
    assert index_path(cfg, still).exists()
    assert "gone" not in w.repos and "gone" not in w.pending


def test_watcher_catch_up_prunes_missing_under_root(cfg, embedder):
    from conftest import write

    gone = cfg.projects_root / "gone"
    gone.mkdir()
    write(gone, "a.py", "def f():\n    return 1\n")
    index_repo(cfg, gone, embed=False)
    shutil.rmtree(gone)

    excluded = cfg.projects_root / "secret"
    excluded.mkdir()
    write(excluded, "a.py", "def s():\n    return 2\n")
    index_repo(cfg, excluded, embed=False)
    cfg.ignore_file.write_text("/secret/\n")

    w = Watcher(cfg, embedder, threading.Event())
    w.pending["gone"] = 1
    w.retry.add("gone")
    w.catch_up()

    assert not index_path(cfg, gone).exists()
    assert "gone" not in w.pending and "gone" not in w.retry
    assert index_path(cfg, excluded).exists()
