import os

from conftest import git_init, write

from coderag.ignore import Ignorer, builtin_ignored, looks_binary


def test_builtin_junk_and_secrets():
    for rel in (
        "node_modules/a/b.js",
        "src/target/x.rs",
        ".git/config",
        ".env",
        ".env.local",
        "keys/server.key",
        "a/cert.pem",
        "id_rsa",
        "id_ed25519.pub",
        "x.p12",
        "Cargo.lock",
        "package-lock.json",
    ):
        assert builtin_ignored(rel), rel
    assert not builtin_ignored("src/main.rs")
    assert not builtin_ignored("docs/targets.md")
    assert builtin_ignored("a/node_modules", is_dir=True)


def test_binary_sniff():
    assert looks_binary(b"abc\x00def")
    assert not looks_binary(b"plain text")


def test_git_repo_gitignore_nested_and_untracked(cfg):
    repo = git_init(cfg.projects_root / "app")
    write(repo, ".gitignore", "*.log\n/secret_dir/\n")
    write(repo, "main.py")
    write(repo, "debug.log")
    write(repo, "secret_dir/a.py")
    write(repo, "sub/.gitignore", "gen/\n!keep.log\n")
    write(repo, "sub/gen/out.py")
    write(repo, "sub/ok.py")
    write(repo, "sub/keep.log")
    write(repo, ".env", "TOKEN=1")
    files = Ignorer(cfg).candidate_files(repo)
    assert files == [".gitignore", "main.py", "sub/.gitignore", "sub/keep.log", "sub/ok.py"]


def test_non_git_dir_walk_uses_nested_gitignore(cfg):
    d = cfg.projects_root / "plain"
    write(d, ".gitignore", "*.tmpx\nbuilt/\n")
    write(d, "a.py")
    write(d, "a.tmpx")
    write(d, "built/b.py")
    write(d, "node_modules/c.js")
    write(d, "deep/.gitignore", "!a.tmpx\n")
    write(d, "deep/a.tmpx")
    write(d, "deep/x.py")
    files = Ignorer(cfg).candidate_files(d)
    assert files == [".gitignore", "a.py", "deep/.gitignore", "deep/a.tmpx", "deep/x.py"]


def test_git_info_exclude(cfg):
    repo = git_init(cfg.projects_root / "app")
    write(repo, ".git/info/exclude", "local_only.py\n")
    write(repo, "local_only.py")
    write(repo, "a.py")
    ig = Ignorer(cfg)
    assert ig.candidate_files(repo) == ["a.py"]
    assert ig.is_ignored(repo, "local_only.py")


def test_root_ignore_excludes_whole_repo_and_patterns(cfg):
    cfg.ignore_file.write_text("/hiiboss-selly/\n*.generated.py\n")
    secret = git_init(cfg.projects_root / "hiiboss-selly")
    write(secret, "a.py")
    other = git_init(cfg.projects_root / "hiiboss-selly-tools")
    write(other, "a.py")
    write(other, "b.generated.py")
    ig = Ignorer(cfg)
    assert ig.repo_excluded("hiiboss-selly")
    assert not ig.repo_excluded("hiiboss-selly-tools")
    assert ig.is_ignored(secret, "a.py")
    assert ig.candidate_files(secret) == []
    assert ig.candidate_files(other) == ["a.py"]


def test_ignore_files_are_reread_when_changed(cfg):
    repo = git_init(cfg.projects_root / "app")
    write(repo, "a.py")
    ig = Ignorer(cfg)
    assert not ig.is_ignored(repo, "a.py")
    gi = write(repo, ".gitignore", "a.py\n")
    assert ig.is_ignored(repo, "a.py")
    gi.write_text("")
    os.utime(gi, ns=(1, gi.stat().st_mtime_ns + 5_000_000))
    assert not ig.is_ignored(repo, "a.py")
    cfg.ignore_file.write_text("a.py\n")
    assert ig.is_ignored(repo, "a.py")


def test_excluded_directory_hides_children(cfg):
    repo = git_init(cfg.projects_root / "app")
    write(repo, ".gitignore", "vendor_x/\n")
    ig = Ignorer(cfg)
    assert ig.is_ignored(repo, "vendor_x/deep/file.py")
    assert ig.is_ignored(repo, "vendor_x", is_dir=True)
