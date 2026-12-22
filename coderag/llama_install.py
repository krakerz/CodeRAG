from __future__ import annotations

import argparse
import ctypes.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx

from coderag import paths
from coderag.config import config_path

DEFAULT_PREFIX = "~/.local/opt/llama.cpp"
SOURCE_DIR = "~/.local/src/llama.cpp"
SPIRV_SRC = "~/.local/src/SPIRV-Headers"
SPIRV_PREFIX = "~/.local/opt/spirv-headers"
LLAMA_REPO = "ggml-org/llama.cpp"
LLAMA_GIT = f"https://github.com/{LLAMA_REPO}"
SPIRV_GIT = "https://github.com/KhronosGroup/SPIRV-Headers"
# `releases/latest` points at a tag with no binaries; the builds are the bNNNN releases.
RELEASES_URL = f"https://api.github.com/repos/{LLAMA_REPO}/releases?per_page=10"
BACKENDS = ("vulkan", "rocm", "cuda", "cpu")
CMAKE_FLAGS = {"vulkan": "-DGGML_VULKAN=ON", "rocm": "-DGGML_HIP=ON", "cuda": "-DGGML_CUDA=ON"}
LIB_GLOBS = ("*.so", "*.so.*", "*.dylib")
_ASSET_RE = re.compile(r"^llama-[^-]+-bin-(?P<rest>.+?)\.(?:tar\.gz|zip)$")

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class InstallError(RuntimeError):
    pass


def default_prefix() -> Path:
    return paths.llama_prefix()


def _shown_prefix() -> str:
    return str(default_prefix()) if sys.platform == "win32" else DEFAULT_PREFIX


def default_install_binary() -> Path:
    return default_prefix() / paths.exe_name("llama-server")


def detect_backend(system: str | None = None) -> str:
    """vulkan when a Vulkan loader/tool is present, else cpu; macOS always uses the Metal build."""
    system = system or sys.platform
    if system == "darwin":
        return "cpu"
    if system == "win32":
        return "vulkan" if ctypes.util.find_library("vulkan-1") else "cpu"
    if shutil.which("vulkaninfo") or ctypes.util.find_library("vulkan"):
        return "vulkan"
    return "cpu"


def _arch(machine: str) -> str:
    m = machine.lower()
    if m in ("x86_64", "amd64"):
        return "x64"
    if m in ("aarch64", "arm64"):
        return "arm64"
    raise InstallError(f"no prebuilt llama.cpp for CPU architecture {machine!r}; use --from-source")


def _version_key(rest: str) -> tuple[int, ...]:
    m = re.search(r"-(\d+(?:\.\d+)*)-", rest)
    return tuple(int(p) for p in m.group(1).split(".")) if m else ()


def select_asset(
    assets: Sequence[dict[str, Any]], backend: str, system: str, machine: str
) -> dict[str, Any]:
    """The release asset for this OS/arch/backend, matched by pattern since names carry a tag
    and (for rocm/cuda) a toolkit version; the newest toolkit version wins."""
    arch = _arch(machine)
    if system == "darwin":
        want = re.compile(rf"^macos-{arch}$")
    elif system.startswith("linux"):
        want = (
            re.compile(rf"^ubuntu-{arch}$")
            if backend == "cpu"
            else re.compile(rf"^ubuntu-{backend}(?:-[\d.]+)?-{arch}$")
        )
    elif system == "win32":
        want = (
            re.compile(rf"^win-cpu-{arch}$")
            if backend == "cpu"
            else re.compile(rf"^win-{backend}(?:-[\d.]+)?-{arch}$")
        )
    else:
        raise InstallError(
            f"no prebuilt download for {system}; use --from-source or get llama.cpp yourself"
        )
    matches = []
    for a in assets:
        m = _ASSET_RE.match(a.get("name", ""))
        if m and want.match(m["rest"]):
            matches.append((_version_key(m["rest"]), a))
    if not matches:
        raise InstallError(f"this release has no {backend} build for {system}/{arch}")
    return max(matches, key=lambda t: t[0])[1]


def select_cudart(assets: Sequence[dict[str, Any]], chosen_name: str) -> dict[str, Any] | None:
    """The CUDA runtime DLL bundle matching the toolkit version of the chosen win-cuda build."""
    m = re.search(r"-bin-win-cuda-([\d.]+)-(\w+)\.zip$", chosen_name)
    if not m:
        return None
    want = f"cudart-llama-bin-win-cuda-{m[1]}-{m[2]}.zip"
    return next((a for a in assets if a.get("name") == want), None)


def _find(
    client: httpx.Client, backend: str, system: str, machine: str
) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    try:
        r = client.get(RELEASES_URL, headers={"Accept": "application/vnd.github+json"})
        r.raise_for_status()
        releases = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise InstallError(f"could not list llama.cpp releases: {e}") from e
    last: InstallError | None = None
    for rel in releases:
        if rel.get("draft"):
            continue
        try:
            assets = rel.get("assets", [])
            return rel["tag_name"], select_asset(assets, backend, system, machine), assets
        except InstallError as e:
            last = e
    raise last or InstallError("no llama.cpp releases found")


def find_release(
    client: httpx.Client, backend: str, system: str, machine: str
) -> tuple[str, dict[str, Any]]:
    """(tag, asset) of the newest non-draft release that has a matching build."""
    tag, asset, _ = _find(client, backend, system, machine)
    return tag, asset


def download(client: httpx.Client, url: str, dest: Path) -> None:
    try:
        with client.stream("GET", url) as r, dest.open("wb") as f:
            r.raise_for_status()
            total = int(r.headers.get("content-length") or 0)
            done = 0
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
                done += len(chunk)
                pct = f" ({done * 100 // total}%)" if total else ""
                print(f"\rdownloading {dest.name}: {done >> 20} MiB{pct}", end="", file=sys.stderr)
        print(file=sys.stderr)
    except (httpx.HTTPError, OSError) as e:
        raise InstallError(f"download of {url} failed: {e}") from e


def extract(archive: Path, dest: Path) -> None:
    """Unpack a .tar.gz or .zip, refusing members that would land outside `dest`."""
    try:
        if archive.name.endswith(".zip"):
            with zipfile.ZipFile(archive) as z:
                root = dest.resolve()
                for name in z.namelist():
                    if not (dest / name).resolve().is_relative_to(root):
                        raise InstallError(f"unsafe path in archive: {name}")
                z.extractall(dest)
        else:
            with tarfile.open(archive) as t:
                t.extractall(dest, filter="data")
    except (tarfile.TarError, zipfile.BadZipFile, OSError) as e:
        raise InstallError(f"could not unpack {archive.name}: {e}") from e


def _find_server_dir(root: Path, system: str) -> Path:
    for p in sorted(root.rglob(paths.exe_name("llama-server", system))):
        if p.is_file():
            return p.parent
    raise InstallError("llama-server is not in the downloaded archive")


def _place(src_dir: Path, prefix: Path) -> None:
    """Move the files of `src_dir` into `prefix` (replacing same-named ones, symlinks kept)."""
    prefix.mkdir(parents=True, exist_ok=True)
    for item in src_dir.iterdir():
        target = prefix / item.name
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok=True)
        os.replace(item, target)


def verify(binary: Path, run: Runner = subprocess.run) -> str:
    """`llama-server --version` must succeed; returns its first output line."""
    env = {**os.environ}
    if sys.platform != "win32":  # Windows loads DLLs from the exe's folder
        var = "DYLD_LIBRARY_PATH" if sys.platform == "darwin" else "LD_LIBRARY_PATH"
        env[var] = str(binary.parent) + (os.pathsep + env[var] if env.get(var) else "")
    try:
        r = run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise InstallError(f"{binary} does not run: {e}") from e
    out = (r.stdout + r.stderr).strip()
    if r.returncode != 0:
        raise InstallError(f"{binary} --version failed ({r.returncode}): {out[-300:]}")
    return next((ln for ln in out.splitlines() if "version" in ln.lower()), out.splitlines()[0])


def install_prebuilt(
    prefix: Path,
    backend: str,
    *,
    client: httpx.Client | None = None,
    system: str | None = None,
    machine: str | None = None,
) -> Path:
    system = system or sys.platform
    machine = machine or platform.machine()
    own = client is None
    client = client or httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30.0, read=120.0))
    try:
        tag, asset, assets = _find(client, backend, system, machine)
        print(f"llama.cpp {tag}: {asset['name']}", file=sys.stderr)
        prefix.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=prefix.parent, prefix=".llama-install-") as tmp:
            archive = Path(tmp) / asset["name"]
            download(client, asset["browser_download_url"], archive)
            out = Path(tmp) / "x"
            out.mkdir()
            extract(archive, out)
            _place(_find_server_dir(out, system), prefix)
            if system == "win32" and backend == "cuda":
                if rt := select_cudart(assets, asset["name"]):
                    rt_zip = Path(tmp) / rt["name"]
                    download(client, rt["browser_download_url"], rt_zip)
                    rt_out = Path(tmp) / "rt"
                    rt_out.mkdir()
                    extract(rt_zip, rt_out)
                    _place(rt_out, prefix)
                else:
                    print("no matching CUDA runtime bundle in this release", file=sys.stderr)
    finally:
        if own:
            client.close()
    return prefix / paths.exe_name("llama-server", system)


def missing_build_tools(
    backend: str, which: Callable[[str], str | None] = shutil.which
) -> list[str]:
    need: list[tuple[str, tuple[str, ...]]] = [
        ("git", ("git",)),
        ("cmake", ("cmake",)),
        ("a C++ compiler (g++ or clang++)", ("c++", "g++", "clang++")),
    ]
    if backend == "vulkan":
        need.append(("glslc (the Vulkan shader compiler, package shaderc)", ("glslc",)))
    elif backend == "rocm":
        need.append(("hipcc (ROCm HIP toolchain)", ("hipcc",)))
    elif backend == "cuda":
        need.append(("nvcc (CUDA toolkit)", ("nvcc",)))
    return [label for label, names in need if not any(which(n) for n in names)]


def _sh(run: Runner, argv: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    print("+ " + " ".join(argv), file=sys.stderr)
    return run(argv, cwd=cwd, capture_output=True, text=True, check=False)


def _must(r: subprocess.CompletedProcess[str], what: str) -> None:
    if r.returncode != 0:
        tail = "\n".join((r.stdout + r.stderr).strip().splitlines()[-15:])
        raise InstallError(f"{what} failed ({r.returncode}):\n{tail}")


def _sync_repo(run: Runner, url: str, dest: Path) -> None:
    if (dest / ".git").is_dir():
        _must(_sh(run, ["git", "-C", str(dest), "pull", "--ff-only"]), "git pull")
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        _must(_sh(run, ["git", "clone", "--depth", "1", url, str(dest)]), "git clone")


def _user_spirv_headers(run: Runner) -> Path:
    """Distros without a spirv-headers package: install Khronos' headers under the user's home."""
    src, prefix = Path(SPIRV_SRC).expanduser(), Path(SPIRV_PREFIX).expanduser()
    _sync_repo(run, SPIRV_GIT, src)
    _must(
        _sh(
            run,
            ["cmake", "-S", str(src), "-B", str(src / "build"), f"-DCMAKE_INSTALL_PREFIX={prefix}"],
        ),
        "SPIRV-Headers configure",
    )
    _must(_sh(run, ["cmake", "--install", str(src / "build")]), "SPIRV-Headers install")
    return prefix


def build_from_source(
    prefix: Path,
    backend: str,
    *,
    run: Runner = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
    system: str | None = None,
) -> Path:
    system = system or sys.platform
    if system == "win32":
        raise InstallError(
            "building llama.cpp from source isn't supported on Windows; use the prebuilt "
            "download (the default), or LM Studio / Ollama as the embedder"
        )
    if backend not in CMAKE_FLAGS and backend != "cpu":
        raise InstallError(f"unknown backend {backend!r}")
    if system == "darwin" and backend != "cpu":
        print("Metal is built in on macOS; building the default (cpu) variant", file=sys.stderr)
        backend = "cpu"
    if missing := missing_build_tools(backend, which):
        raise InstallError(
            "cannot build llama.cpp, missing: "
            + ", ".join(missing)
            + ". Install them with your package manager (nothing is installed for you)."
        )
    src = Path(SOURCE_DIR).expanduser()
    _sync_repo(run, LLAMA_GIT, src)
    build = src / "build"
    gen = ["-G", "Ninja"] if which("ninja") else []
    flags = [CMAKE_FLAGS[backend]] if backend in CMAKE_FLAGS else []
    configure = [
        "cmake", "-S", str(src), "-B", str(build), *gen,
        "-DCMAKE_BUILD_TYPE=Release", "-DLLAMA_CURL=OFF", *flags,
    ]  # fmt: skip
    r = _sh(run, configure)
    if r.returncode != 0 and backend == "vulkan" and "spirv" in (r.stdout + r.stderr).lower():
        print("SPIRV-Headers missing: installing them under ~/.local/opt", file=sys.stderr)
        spirv = _user_spirv_headers(run)
        r = _sh(run, [*configure, f"-DCMAKE_PREFIX_PATH={spirv}"])
    _must(r, "cmake configure")
    _must(_sh(run, ["cmake", "--build", str(build), "--target", "llama-server", "-j"]), "build")
    bin_dir = build / "bin"
    if not (bin_dir / "llama-server").is_file():
        raise InstallError(f"build finished but {bin_dir / 'llama-server'} is missing")
    prefix.mkdir(parents=True, exist_ok=True)
    for pattern in ("llama-server", *LIB_GLOBS):
        for f in bin_dir.glob(pattern):
            target = prefix / f.name
            target.unlink(missing_ok=True)
            if f.is_symlink():
                target.symlink_to(os.readlink(f))
            else:
                shutil.copy2(f, target)
    return prefix / paths.exe_name("llama-server", system)


def set_server_binary(text: str, binary: str) -> str:
    """`text` (a TOML config) with `[embed.server] binary` set; other content is untouched."""
    line = f"binary = {json.dumps(str(binary))}"
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.strip() == "[embed.server]"), None)
    if start is None:
        sep = "\n" if text and not text.endswith("\n") else ""
        return text + sep + ("\n" if text else "") + f"[embed.server]\n{line}\n"
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines)
    )
    for i in range(start + 1, end):
        if re.match(r"\s*binary\s*=", lines[i]):
            lines[i] = line
            break
    else:
        lines.insert(start + 1, line)
    return "\n".join(lines) + "\n"


def report_binary(binary: Path, *, write_config: bool, cfg_path: Path) -> None:
    print(binary)
    on_path = shutil.which("llama-server")
    if on_path and Path(on_path).resolve() == binary.resolve():
        return
    if on_path is None and binary.resolve() == default_install_binary().resolve():
        print("coderag embed-server finds it there; no config change needed.")
        return
    line = f"binary = {json.dumps(str(binary))}"
    if not write_config:
        print(f"Add this to {cfg_path} under [embed.server] (or rerun with --write-config):")
        print(f"  {line}")
        return
    old = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(set_server_binary(old, str(binary)), encoding="utf-8")
    print(f"wrote {line} to {cfg_path}")


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "llama-install", help="get llama-server (prebuilt download, or build from source)"
    )
    p.add_argument("--from-source", action="store_true", help="build instead of downloading")
    p.add_argument("--backend", choices=BACKENDS, help="default: vulkan if available, else cpu")
    p.add_argument(
        "--prefix",
        type=Path,
        help=f"install directory (default {_shown_prefix()})",
    )
    p.add_argument(
        "--write-config",
        action="store_true",
        help="set [embed.server] binary in the config when the binary isn't on PATH",
    )
    p.set_defaults(handler=run)
    return p


def run(args: argparse.Namespace) -> int:
    prefix = (args.prefix or default_prefix()).expanduser().resolve()
    backend = args.backend or detect_backend()
    try:
        if args.from_source:
            binary = build_from_source(prefix, backend)
        else:
            binary = install_prebuilt(prefix, backend)
        print(f"installed: {verify(binary)}", file=sys.stderr)
    except InstallError as e:
        print(f"coderag: {e}", file=sys.stderr)
        return 1
    report_binary(binary, write_config=args.write_config, cfg_path=config_path())
    return 0
