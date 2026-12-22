"""`coderag update`: self-update of a standalone install from the latest GitHub release."""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

import httpx

from coderag import paths, service
from coderag.service.systemd import SERVICES, refresh_units, restart_services  # noqa: F401
from coderag.version import __version__

REPO = "krakerz/CodeRAG"
RELEASES_URL = f"https://api.github.com/repos/{REPO}/releases?per_page=30"
MAX_ARCHIVE = 1 << 30
MAX_CHECKSUM = 4096
OLD_SUFFIX = ".old"
LEFTOVER_SUFFIX = ".coderag-old"  # Windows: a file set aside by swap_files


class UpdateError(Exception):
    pass


def default_install_root() -> Path:
    return paths.install_root()


_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


def parse_version(text: str) -> tuple[int, int, int, int]:
    """(major, minor, patch, is_final); a pre-release sorts below its final release."""
    m = _VERSION_RE.match(text.strip())
    if not m:
        raise UpdateError(f"unparsable version {text!r}")
    return int(m[1]), int(m[2]), int(m[3]), 0 if m[4] else 1


@dataclass(frozen=True, slots=True)
class Release:
    tag: str
    version: str
    key: tuple[int, int, int, int]
    assets: dict[str, str]  # asset name -> API download URL


def select_release(releases: list[dict]) -> Release | None:
    """The highest-versioned published release; drafts and pre-releases never count."""
    best: Release | None = None
    for r in releases:
        if r.get("draft") or r.get("prerelease"):
            continue
        tag = r.get("tag_name")
        if not isinstance(tag, str):
            continue
        try:
            key = parse_version(tag)
        except UpdateError:
            continue
        if best is None or key > best.key:
            assets = {
                a["name"]: a["url"] for a in r.get("assets", []) if "name" in a and "url" in a
            }
            best = Release(tag, tag.removeprefix("v"), key, assets)
    return best


def _gh_token() -> str | None:
    if not shutil.which("gh"):
        return None
    try:
        out = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (out.stdout.strip() or None) if out.returncode == 0 else None


def find_token(env: dict[str, str] | None = None) -> str | None:
    """GITHUB_TOKEN, then GH_TOKEN, then `gh auth token`."""
    env = os.environ if env is None else env
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        if env.get(name):
            return env[name]
    return _gh_token()


def _headers(token: str | None, accept: str) -> dict[str, str]:
    h = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(30.0, read=60.0), follow_redirects=True)


def _releases_url() -> str:
    return os.environ.get("CODERAG_UPDATE_URL") or RELEASES_URL


def fetch_latest(client: httpx.Client, token: str | None, url: str | None = None) -> Release | None:
    url = url or _releases_url()
    try:
        resp = client.get(url, headers=_headers(token, "application/vnd.github+json"))
    except httpx.HTTPError as e:
        raise UpdateError(f"release lookup failed: {e}") from e
    if resp.status_code in (401, 403, 404):
        hint = (
            "the repository is private: set GITHUB_TOKEN/GH_TOKEN or run `gh auth login`"
            if token is None
            else "the token can't read the repository's releases"
        )
        raise UpdateError(f"release lookup failed (HTTP {resp.status_code}): {hint}")
    if resp.status_code != 200:
        raise UpdateError(f"release lookup failed (HTTP {resp.status_code})")
    data = resp.json()
    if not isinstance(data, list):
        raise UpdateError("release lookup returned something other than a release list")
    return select_release(data)


def asset_names(
    version: str, machine: str | None = None, system: str | None = None
) -> tuple[str, str]:
    """(archive, checksum) names as make-tarball.sh writes them for this OS."""
    machine = machine or platform.machine()
    system = system or sys.platform
    if system == "win32":
        arch = "arm64" if machine.lower() in ("arm64", "aarch64") else "x86_64"
        archive = f"coderag-{version}-windows-{arch}.zip"
    elif system == "darwin":
        arch = "arm64" if machine in ("arm64", "aarch64") else machine
        archive = f"coderag-{version}-macos-{arch}.tar.gz"
    else:
        archive = f"coderag-{version}-linux-{machine}.tar.gz"
    return archive, archive + ".sha256"


@dataclass(frozen=True, slots=True)
class Install:
    kind: str  # archive | frozen-other | uv-tool | source
    root: Path | None = None


def detect_install(
    *,
    frozen: bool | None = None,
    executable: str | Path | None = None,
    prefix: str | Path | None = None,
    default_root: Path | None = None,
) -> Install:
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if frozen:
        root = Path(executable or sys.executable).resolve().parent
        wanted = (default_root or default_install_root()).resolve()
        return Install("archive" if root == wanted else "frozen-other", root)
    parts = Path(prefix or sys.prefix).parts
    if any(a == "uv" and b == "tools" for a, b in zip(parts, parts[1:], strict=False)):
        return Install("uv-tool")
    return Install("source")


def advice(install: Install, system: str | None = None) -> str:
    if install.kind == "uv-tool":
        return "installed with uv: run `uv tool upgrade coderag`"
    if install.kind == "frozen-other":
        win = (system or sys.platform) == "win32"
        return (
            f"this copy runs from {install.root}, not the {'install.ps1' if win else 'install.sh'}"
            f" location ({default_install_root()}): re-run"
            f" {'install.ps1' if win else 'install.sh'} from the release"
            f" {'zip' if win else 'tarball'}"
        )
    return "running from a source checkout: `git pull` and `uv sync` in it"


def parse_checksum(text: str, name: str) -> str:
    for line in text.splitlines():
        parts = line.split()
        if (
            parts
            and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0])
            and (len(parts) == 1 or parts[-1].lstrip("*") == name)
        ):
            return parts[0].lower()
    raise UpdateError(f"no SHA-256 for {name} in the checksum file")


def _check_url(url: str, api_root: str) -> None:
    if not url.startswith(api_root):
        raise UpdateError(f"refusing asset URL outside {api_root}")


def download(client: httpx.Client, url: str, dest: Path, token: str | None, cap: int) -> str:
    """Stream `url` to `dest`; returns the SHA-256 hex of what was written."""
    h = hashlib.sha256()
    size = 0
    try:
        with (
            client.stream("GET", url, headers=_headers(token, "application/octet-stream")) as resp,
            dest.open("wb") as f,
        ):
            if resp.status_code != 200:
                raise UpdateError(f"download failed (HTTP {resp.status_code})")
            for chunk in resp.iter_bytes(1 << 16):
                size += len(chunk)
                if size > cap:
                    raise UpdateError(f"download larger than {cap} bytes, aborting")
                h.update(chunk)
                f.write(chunk)
    except httpx.HTTPError as e:
        raise UpdateError(f"download failed: {e}") from e
    return h.hexdigest()


def find_onedir(extracted: Path, system: str | None = None) -> Path:
    """The `coderag/` onedir inside the extracted archive; symlinks never count."""
    exe = paths.exe_name("coderag", system or sys.platform)
    for top in sorted(extracted.iterdir()):
        onedir = top / "coderag"
        binary = onedir / exe
        if (
            top.is_dir()
            and not top.is_symlink()
            and onedir.is_dir()
            and not onedir.is_symlink()
            and binary.is_file()
            and not binary.is_symlink()
        ):
            return onedir
    raise UpdateError("the archive holds no coderag/ program directory")


def verify_binary(binary: Path, version: str) -> None:
    """Run the staged program once: a broken build must never replace a working install."""
    try:
        out = subprocess.run(
            [str(binary), "--version"], capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise UpdateError(f"the new build doesn't start: {e}") from e
    if out.returncode != 0 or version not in out.stdout:
        raise UpdateError(f"the new build failed its --version check: {out.stderr.strip()[:200]}")


def swap_install(new: Path, root: Path) -> Path | None:
    """Make `new` the install at `root`; returns the set-aside previous install, if any.

    Both renames stay on one filesystem; if the second fails the first is undone.
    """
    old = root.with_name(root.name + OLD_SUFFIX)
    if old.exists():
        shutil.rmtree(old)
    had_old = root.exists()
    if had_old:
        root.rename(old)
    try:
        new.rename(root)
    except OSError:
        if had_old:
            old.rename(root)
        raise
    return old if had_old else None


def _extract(archive: Path, dest: Path) -> None:
    """Unpack a .tar.gz or .zip; every member must stay inside `dest`."""
    try:
        if archive.name.endswith(".zip"):
            with zipfile.ZipFile(archive) as z:
                root = dest.resolve()
                for name in z.namelist():
                    if not (dest / name).resolve().is_relative_to(root):
                        raise UpdateError(f"unsafe path in archive: {name}")
                z.extractall(dest)
        else:
            with tarfile.open(archive) as tf:
                tf.extractall(dest, filter="data")
    except (tarfile.TarError, zipfile.BadZipFile, OSError) as e:
        raise UpdateError(f"couldn't unpack {archive.name}: {e}") from e


def _set_aside_name(path: Path) -> Path:
    """`<name>.coderag-old`, or `.coderag-old-<n>` when an older leftover is still locked."""
    cand = path.with_name(path.name + LEFTOVER_SUFFIX)
    n = 0
    while True:
        try:
            cand.unlink(missing_ok=True)
            return cand
        except OSError:
            n += 1
            cand = path.with_name(f"{path.name}{LEFTOVER_SUFFIX}-{n}")


def swap_files(new: Path, root: Path) -> None:
    """Windows: put the files of `new` into `root` one by one, all or nothing.

    A running exe or DLL can be renamed but its folder can't, so the directory-rename
    `swap_install` doesn't work there. Every existing file is set aside as
    `<name>.coderag-old`, then the new ones move in; any failure undoes the journal.
    """
    # journal entries, undone newest first: ("moved", original, set-aside) / ("placed", path)
    # / ("mkdir", dir)
    journal: list[tuple[str, Path, Path | None]] = []
    try:
        if root.exists():
            for f in sorted(p for p in root.rglob("*") if p.is_file()):
                if LEFTOVER_SUFFIX in f.name:
                    continue
                aside = _set_aside_name(f)
                os.replace(f, aside)
                journal.append(("moved", f, aside))
        for src in sorted(p for p in new.rglob("*") if p.is_file()):
            dest = root / src.relative_to(new)
            missing = [d for d in dest.parents if d.is_relative_to(root) and not d.exists()]
            missing.reverse()  # shallowest first, so the undo removes the deepest first
            dest.parent.mkdir(parents=True, exist_ok=True)
            journal.extend(("mkdir", d, None) for d in missing)
            os.replace(src, dest)
            journal.append(("placed", dest, None))
    except OSError as e:
        for kind, path, aside in reversed(journal):
            try:
                if kind == "moved" and aside is not None:
                    os.replace(aside, path)
                elif kind == "placed":
                    path.unlink(missing_ok=True)
                else:
                    path.rmdir()
            except OSError:
                pass  # best effort: the next run's cleanup_leftovers handles stragglers
        raise UpdateError(
            f"a file in {root} is in use: stop the services (`coderag service stop`) and close"
            f" MCP clients, then retry; nothing was changed ({e})"
        ) from e


def cleanup_leftovers(root: Path) -> None:
    """Delete files an earlier Windows swap set aside (they were locked then); never fails."""
    try:
        for f in root.rglob(f"*{LEFTOVER_SUFFIX}*"):
            try:
                if f.is_file():
                    f.unlink()
            except OSError:
                pass
    except OSError:
        pass


def apply_update(
    release: Release,
    root: Path,
    client: httpx.Client,
    token: str | None,
    *,
    machine: str | None = None,
    system: str | None = None,
) -> list[str]:
    """Download, verify and swap in `release` at `root`; returns the restarted units."""
    system = system or sys.platform
    tarball, checksum = asset_names(release.version, machine, system)
    missing = [n for n in (tarball, checksum) if n not in release.assets]
    if missing:
        raise UpdateError(f"release {release.tag} has no {', '.join(missing)}")
    api_root = _releases_url().split("/releases", 1)[0] + "/"
    for name in (tarball, checksum):
        _check_url(release.assets[name], api_root)

    root.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".coderag-update-", dir=root.parent))
    old: Path | None = None
    try:
        sum_file = staging / checksum
        download(client, release.assets[checksum], sum_file, token, MAX_CHECKSUM)
        expected = parse_checksum(sum_file.read_text(errors="replace"), tarball)
        archive = staging / tarball
        print(f"downloading {tarball}")
        actual = download(client, release.assets[tarball], archive, token, MAX_ARCHIVE)
        if actual != expected:
            raise UpdateError(f"checksum mismatch for {tarball}: nothing was changed")
        extracted = staging / "extracted"
        extracted.mkdir()
        _extract(archive, extracted)
        onedir = find_onedir(extracted, system)
        verify_binary(onedir / paths.exe_name("coderag", system), release.version)
        # Past this point only already-imported modules run: the old program directory is
        # renamed away, so a lazy import in this process would load files of the new build.
        if system == "win32":
            # a running service holds its exe open; stop them for the swap, start them after
            try:
                stopped = service.backend().stop_running()
            except service.ServiceError:
                stopped = []
            try:
                swap_files(onedir, root)
            finally:
                try:
                    if stopped:
                        service.backend().start(tuple(stopped))
                except service.ServiceError:
                    pass
            restarted = stopped
            cleanup_leftovers(root)
        else:
            try:
                old = swap_install(onedir, root)
            except OSError as e:
                raise UpdateError(f"couldn't replace {root} (rolled back): {e}") from e
            if system.startswith("linux"):
                refresh_units(onedir.parent / "contrib")
            try:
                restarted = service.backend().restart_running()
            except service.ServiceError:
                restarted = []
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    if old is not None:
        shutil.rmtree(old, ignore_errors=True)
    return restarted


def find_stale_mcp(root: Path, proc: Path = Path("/proc")) -> list[tuple[int, str]]:
    """Linux: running `coderag mcp` processes still on the replaced build, as (pid, parent name).

    Their exe points at the set-aside old dir, or at a deleted file under the install root.
    """
    old = root.with_name(root.name + OLD_SUFFIX)
    roots = {root, old, root.resolve(), old.resolve()}
    found: list[tuple[int, str]] = []
    try:
        entries = sorted((p for p in proc.iterdir() if p.name.isdigit()), key=lambda p: int(p.name))
    except OSError:
        return found
    for entry in entries:
        try:
            target = os.readlink(entry / "exe")
            args = (entry / "cmdline").read_bytes().split(b"\0")[1:]
            if b"mcp" not in args:
                continue
            deleted = target.endswith(" (deleted)")
            path = Path(target.removesuffix(" (deleted)"))
            in_old = any(path.is_relative_to(r) for r in (old, old.resolve()))
            if not (in_old or (deleted and any(path.is_relative_to(r) for r in roots))):
                continue
            found.append((int(entry.name), _parent_name(proc, entry)))
        except OSError:
            continue
    return found


def _parent_name(proc: Path, entry: Path) -> str:
    try:
        ppid = next(
            line.split()[1]
            for line in (entry / "status").read_text(errors="replace").splitlines()
            if line.startswith("PPid:")
        )
        return (proc / ppid / "comm").read_text(errors="replace").strip() or "?"
    except (OSError, StopIteration, IndexError):
        return "?"


def reconnect_notice(
    root: Path | None, system: str | None = None, proc: Path = Path("/proc")
) -> list[str]:
    """What to tell the user once the swap is done: running MCP servers hold the old build."""
    system = system or sys.platform
    lines = [
        "running MCP servers still use the old build: reconnect them"
        " (Claude Code: /mcp -> coderag -> reconnect, or restart the session)"
    ]
    stale = find_stale_mcp(root, proc) if system.startswith("linux") and root else []
    if stale:
        lines.append("  stale `coderag mcp` processes (not stopped):")
        lines += [f"    pid {pid} (started by {parent})" for pid, parent in stale]
    lines.append("a `coderag mcp --http` you started yourself needs a restart too")
    return lines


def _confirm(current: str, new: str) -> bool:
    if not sys.stdin.isatty():
        raise UpdateError("not a terminal: pass --yes to update without asking")
    return input(f"update {current} -> {new}? [y/N] ").strip().lower() in ("y", "yes")


def run(args: argparse.Namespace) -> int:
    try:
        return _run(args)
    except UpdateError as e:
        print(f"coderag update: {e}", file=sys.stderr)
        return 2


def _run(args: argparse.Namespace) -> int:
    current = parse_version(__version__)
    if sys.platform == "win32":
        cleanup_leftovers(default_install_root())
    token = find_token()
    with _client() as client:
        release = fetch_latest(client, token)
        if release is None:
            print(f"coderag {__version__}: no published release yet")
            return 0
        if release.key <= current:
            print(f"coderag {__version__} is up to date")
            return 0
        print(f"update available: {__version__} -> {release.version}")
        install = detect_install()
        if args.check:
            if install.kind != "archive":
                print(advice(install))
            return 1
        if install.kind != "archive" or install.root is None:
            print(advice(install))
            return 0
        if not args.yes and not _confirm(__version__, release.version):
            print("aborted")
            return 0
        restarted = apply_update(release, install.root, client, token)
    print(f"updated to {release.version}")
    for unit in restarted:
        print(f"restarted {unit}")
    for line in reconnect_notice(install.root):
        print(line)
    return 0


def add_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = subparsers.add_parser("update", help="update to the latest published release")
    p.add_argument(
        "--check",
        action="store_true",
        help="only look: exit 0 when up to date, 1 when an update is available, 2 on error",
    )
    p.add_argument("-y", "--yes", action="store_true", help="don't ask before updating")
    return p
