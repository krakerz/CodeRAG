from pathlib import Path

from watchfiles import Change

from coderag.ignore import Ignorer
from coderag.watch import make_filter, plan_events

ROOT = Path("/p")


def plan(changes, known=("app",), git=("app", "newrepo"), excluded=("secret",), ignored=()):
    return plan_events(
        [(c, str(ROOT / p)) for c, p in changes],
        ROOT,
        set(known),
        has_git=lambda n: n in git,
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
    assert plan([(Change.added, "newrepo/.git")]).new_repos == {"newrepo"}
    p = plan([(Change.added, "newrepo/a.py")])
    assert p.new_repos == {"newrepo"} and not p.reindex
    assert not plan([(Change.added, "plain")]).new_repos  # no .git
    assert not plan([(Change.added, "secret")], git=("secret",)).new_repos


def test_removed_repo_is_reported_not_reindexed():
    p = plan([(Change.deleted, "app")])
    assert p.removed_repos == {"app"} and not p.reindex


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
    assert accept(Change.added, str(root / "app/.git"))
    assert not accept(Change.modified, str(root / "hidden/a.py"))
    assert not accept(Change.modified, "/elsewhere/a.py")
    assert accept(Change.modified, str(cfg.ignore_file))
