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
from dataclasses import dataclass
from pathlib import Path

import httpx

from coderag.version import __version__

REPO = "krakerz/CodeRAG"
RELEASES_URL = f"https://api.github.com/repos/{REPO}/releases?per_page=30"
SERVICES = ("coderag-embed.service", "coderag-watch.service")
MAX_ARCHIVE = 1 << 30
MAX_CHECKSUM = 4096
OLD_SUFFIX = ".old"


class UpdateError(Exception):
    pass


def default_install_root() -> Path:
    return Path("~/.local/opt/coderag").expanduser()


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


def asset_names(version: str, machine: str | None = None) -> tuple[str, str]:
    machine = machine or platform.machine()
    tarball = f"coderag-{version}-linux-{machine}.tar.gz"
    return tarball, tarball + ".sha256"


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


def advice(install: Install) -> str:
    if install.kind == "uv-tool":
        return "installed with uv: run `uv tool upgrade coderag`"
    if install.kind == "frozen-other":
        return (
            f"this copy runs from {install.root}, not the install.sh location"
            f" ({default_install_root()}): re-run install.sh from the release tarball"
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


def find_onedir(extracted: Path) -> Path:
    """The `coderag/` onedir inside the extracted tarball; symlinks never count."""
    for top in sorted(extracted.iterdir()):
        onedir = top / "coderag"
        binary = onedir / "coderag"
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


def unit_dir() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config").expanduser()
    return base / "systemd" / "user"


def refresh_units(contrib: Path, dest: Path | None = None) -> list[str]:
    """Copy shipped systemd user units from `contrib` into `dest`; returns copied unit names."""
    if not contrib.is_dir() or contrib.is_symlink():
        return []
    target = dest or unit_dir()
    copied: list[str] = []
    for unit in SERVICES:
        src = contrib / unit
        if not src.is_file() or src.is_symlink():
            continue
        try:
            target.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target / unit)
            copied.append(unit)
        except OSError as e:
            print(f"coderag update: couldn't refresh {unit}: {e}", file=sys.stderr)
    return copied


def systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", "--user", *args], capture_output=True, text=True, timeout=60, check=False
    )


def restart_services() -> list[str]:
    """Reload systemd user units and restart the ones that are running."""
    if not shutil.which("systemctl"):
        return []
    try:
        systemctl("daemon-reload")
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"coderag update: couldn't reload systemd units: {e}", file=sys.stderr)
    restarted = []
    for unit in SERVICES:
        try:
            if systemctl("is-active", "--quiet", unit).returncode != 0:
                continue
            if systemctl("restart", unit).returncode == 0:
                restarted.append(unit)
            else:
                print(f"coderag update: couldn't restart {unit}", file=sys.stderr)
        except (OSError, subprocess.TimeoutExpired) as e:
            print(f"coderag update: couldn't restart {unit}: {e}", file=sys.stderr)
    return restarted


def apply_update(
    release: Release,
    root: Path,
    client: httpx.Client,
    token: str | None,
    *,
    machine: str | None = None,
) -> list[str]:
    """Download, verify and swap in `release` at `root`; returns the restarted units."""
    tarball, checksum = asset_names(release.version, machine)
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
        try:
            with tarfile.open(archive) as tf:
                tf.extractall(extracted, filter="data")
        except (tarfile.TarError, OSError) as e:
            raise UpdateError(f"couldn't unpack {tarball}: {e}") from e
        onedir = find_onedir(extracted)
        verify_binary(onedir / "coderag", release.version)
        # Past this point only already-imported modules run: the old program directory is
        # renamed away, so a lazy import in this process would load files of the new build.
        try:
            old = swap_install(onedir, root)
        except OSError as e:
            raise UpdateError(f"couldn't replace {root} (rolled back): {e}") from e
        refresh_units(onedir.parent / "contrib")
        restarted = restart_services()
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    if old is not None:
        shutil.rmtree(old, ignore_errors=True)
    return restarted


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
