"""`coderag init`: choose the projects root that `index --all` and `watch` use."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from coderag.config import Config, ConfigError, config_path, load_config
from coderag.ignore import is_git_repo

KEY = "projects_root"


def _shown(path: Path) -> str:
    """`path` the way it is stored and printed: `~/...` under the home directory, else posix."""
    try:
        rel = path.relative_to(Path.home())
    except ValueError:
        return path.as_posix()
    return "~" if not rel.parts else "~/" + rel.as_posix()


def _toml_str(value: str) -> str:
    # JSON strings are valid TOML basic strings; forward slashes keep Windows paths readable.
    return json.dumps(value)


def set_projects_root(text: str, root: Path) -> str:
    """`text` (a TOML config) with the top-level `projects_root` set; other content is untouched."""
    line = f"{KEY} = {_toml_str(_shown(root))}"
    lines = text.splitlines(keepends=True)
    # Top-level keys end at the first table header.
    end = next((i for i, ln in enumerate(lines) if ln.lstrip().startswith("[")), len(lines))
    for i in range(end):
        if re.match(rf"\s*{KEY}\s*=", lines[i]):
            eol = lines[i][len(lines[i].rstrip("\r\n")) :] or "\n"
            lines[i] = line + eol
            return "".join(lines)
    if end == len(lines):
        sep = "" if not text or text.endswith("\n") else "\n"
        return text + sep + line + "\n"
    return "".join(lines[:end]) + line + "\n\n" + "".join(lines[end:])


def _default_root() -> Path:
    try:
        return load_config().projects_root
    except ConfigError:
        return Config().projects_root


def _choose(args: argparse.Namespace) -> Path:
    if args.projects_root:
        return Path(args.projects_root).expanduser()
    default = _default_root()
    if sys.stdin.isatty():
        answer = input(f"Projects root [{_shown(default)}]: ").strip()
        return Path(answer).expanduser() if answer else default
    return default


def run(args: argparse.Namespace) -> int:
    root = _choose(args).absolute()
    if not root.is_dir():
        if args.force and not root.exists():
            root.mkdir(parents=True)
        else:
            print(
                f"coderag init: {root} is not an existing directory (--force creates it)",
                file=sys.stderr,
            )
            return 2
    try:
        has_repo = any(is_git_repo(p) for p in root.iterdir() if p.is_dir())
    except OSError as e:
        print(f"coderag init: cannot read {root}: {e}", file=sys.stderr)
        return 2
    if not has_repo:
        print(f"warning: no git repos found directly under {root}", file=sys.stderr)
    path = config_path()
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(set_projects_root(old, root), encoding="utf-8")
    print(f"projects root: {_shown(root)} (written to {path})")
    print("Next steps:")
    print("  coderag index --all          # build the indexes")
    print("  coderag service restart      # if the services are installed, so the watcher moves")
    return 0


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "init", help="choose the projects root to index and watch (default ~/Projects)"
    )
    p.add_argument("--projects-root", metavar="DIR", help="skip the prompt and use this folder")
    p.add_argument("--force", action="store_true", help="create the folder if it doesn't exist")
    p.set_defaults(handler=run)
    return p
