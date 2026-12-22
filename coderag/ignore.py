"""Which files of a repo get indexed: root ignore file, .gitignore files, built-in junk."""

from __future__ import annotations

import fnmatch
import os
import stat
import subprocess
from collections.abc import Iterator
from pathlib import Path

from pathspec import GitIgnoreSpec

from coderag import osutil
from coderag.config import Config

JUNK_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "target",
        "build",
        "dist",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".gradle",
        ".dart_tool",
        ".next",
        ".cache",
    }
)
# Secrets and lock files (pure dependency metadata, expensive to embed, never searched for).
JUNK_FILE_GLOBS = (
    ".env*",
    "*.key",
    "*.pem",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    "*.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "go.sum",
)
SNIFF_BYTES = 8192


def looks_binary(data: bytes) -> bool:
    return b"\x00" in data[:SNIFF_BYTES]


def builtin_ignored(rel: str, is_dir: bool = False) -> bool:
    parts = rel.split("/")
    dirs = parts if is_dir else parts[:-1]
    if any(p in JUNK_DIRS for p in dirs):
        return True
    return not is_dir and any(fnmatch.fnmatchcase(parts[-1], g) for g in JUNK_FILE_GLOBS)


def is_git_repo(repo: Path) -> bool:
    return (repo / ".git").exists()


class Ignorer:
    """Ignore decisions for one config. Compiled specs are cached and re-read whenever the
    file's mtime changes, so a long-running watcher sees edited ignore files."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._specs: dict[Path, tuple[int, GitIgnoreSpec | None]] = {}

    def _spec(self, path: Path) -> GitIgnoreSpec | None:
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            self._specs.pop(path, None)
            return None
        cached = self._specs.get(path)
        if cached is not None and cached[0] == mtime:
            return cached[1]
        try:
            spec = GitIgnoreSpec.from_lines(
                path.read_text(encoding="utf-8", errors="replace").splitlines()
            )
        except OSError:
            spec = None
        self._specs[path] = (mtime, spec)
        return spec

    def root_ignored(self, rel_to_root: str, is_dir: bool = False) -> bool:
        spec = self._spec(self.cfg.ignore_file)
        if spec is None:
            return False
        return spec.match_file(rel_to_root + "/" if is_dir else rel_to_root)

    def repo_excluded(self, name: str) -> bool:
        return self.root_ignored(name, is_dir=True)

    def _gitignored(self, repo: Path, rel: str, is_dir: bool) -> bool:
        parts = rel.split("/")
        specs: list[tuple[int, GitIgnoreSpec]] = []
        if exclude := self._spec(repo / ".git" / "info" / "exclude"):
            specs.append((0, exclude))
        for depth in range(len(parts)):
            d = repo.joinpath(*parts[:depth])
            if spec := self._spec(d / ".gitignore"):
                specs.append((depth, spec))
        if not specs:
            return False
        # A directory that is excluded hides everything below it (no re-including children).
        for k in range(1, len(parts) + 1):
            as_dir = k < len(parts) or is_dir
            decision = None
            for depth, spec in specs:
                if depth >= k:
                    break
                target = "/".join(parts[depth:k]) + ("/" if as_dir else "")
                include = spec.check_file(target).include
                if include is not None:
                    decision = include
            if decision:
                return True
        return False

    def is_ignored(self, repo: Path, rel: str, is_dir: bool = False) -> bool:
        """Name-based rules only (no size/binary check): used by the watcher and the walk."""
        return (
            builtin_ignored(rel, is_dir)
            or self.root_ignored(f"{repo.name}/{rel}", is_dir)
            or self._gitignored(repo, rel, is_dir)
        )

    def candidate_files(self, repo: Path) -> list[str]:
        """Relative paths of the regular files to consider indexing, sorted."""
        found = _git_files(repo)
        if found is None:
            found = list(self._walk(repo))
        out = []
        for rel in found:
            if builtin_ignored(rel) or self.root_ignored(f"{repo.name}/{rel}"):
                continue
            try:
                if not stat.S_ISREG(os.lstat(repo / rel).st_mode):
                    continue
            except OSError:  # tracked but deleted from the work tree
                continue
            out.append(rel)
        return sorted(out)

    def _walk(self, repo: Path) -> Iterator[str]:
        stack = [""]
        while stack:
            rel_dir = stack.pop()
            try:
                entries = list(os.scandir(repo / rel_dir))
            except OSError:
                continue
            for e in entries:
                rel = f"{rel_dir}/{e.name}" if rel_dir else e.name
                if e.is_symlink():
                    continue
                if e.is_dir():
                    if not self.is_ignored(repo, rel, is_dir=True):
                        stack.append(rel)
                elif e.is_file() and not self.is_ignored(repo, rel):
                    yield rel


def _git_files(repo: Path) -> list[str] | None:
    """Tracked plus untracked-not-ignored files via git; None when `repo` isn't usable by git."""
    if not is_git_repo(repo):
        return None
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            capture_output=True,
            creationflags=osutil.no_window_flags(),
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    names = (os.fsdecode(n) for n in proc.stdout.split(b"\0") if n)
    # An untracked nested repo shows up as "dir/".
    return sorted({n for n in names if not n.endswith("/")})
