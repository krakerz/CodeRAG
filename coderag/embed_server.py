from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import httpx

from coderag import osutil
from coderag.config import Config, EmbedServerConfig
from coderag.llama_install import default_install_binary
from coderag.ports import ensure_port

LIB_PATTERNS = {"linux": ("libggml*.so", "libggml*.so.*"), "darwin": ("libggml*.dylib",)}


class EmbedServerError(RuntimeError):
    pass


def resolve_binary(binary: str) -> Path:
    """A bare name is looked up on PATH; anything with a separator or ~ is taken as a path."""
    if "/" in binary or os.sep in binary or binary.startswith("~"):
        path = Path(binary).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return path
    elif found := shutil.which(binary):
        return Path(found)
    elif (installed := default_install_binary()).is_file():
        return installed  # where `coderag llama-install` puts it by default
    raise EmbedServerError(
        f"llama-server not found ({binary!r}). Run `coderag llama-install` to get it, or set "
        "embed.server.binary in the config. Until then the fallback backends (LM Studio, "
        "Ollama) are used if they are running."
    )


def resolve_model(model_file: str, data_dir: Path) -> Path:
    if "/" in model_file or os.sep in model_file or model_file.startswith("~"):
        return Path(model_file).expanduser()
    return data_dir / "models" / model_file


def lib_env(
    binary: Path, base_env: Mapping[str, str], platform: str = sys.platform
) -> dict[str, str]:
    """Env additions so a self-built binary finds the libggml* that sit next to it."""
    if platform == "win32":
        return {}  # DLLs next to the exe load on their own
    var = "DYLD_LIBRARY_PATH" if platform == "darwin" else "LD_LIBRARY_PATH"
    patterns = LIB_PATTERNS["darwin" if platform == "darwin" else "linux"]
    here = binary.resolve().parent
    if not any(next(here.glob(p), None) for p in patterns):
        return {}
    old = base_env.get(var)
    return {var: f"{here}{os.pathsep}{old}" if old else str(here)}


def build_argv(binary: Path, model: Path, sv: EmbedServerConfig, port: int | str) -> list[str]:
    sleep = (
        ["--sleep-idle-seconds", str(sv.sleep_idle_seconds)] if sv.sleep_idle_seconds > 0 else []
    )
    return [
        str(binary),
        "-m", str(model),
        "--embedding",
        "--pooling", sv.pooling,
        "-ngl", str(sv.gpu_layers),
        "-b", str(sv.batch),
        "-ub", str(sv.batch),
        "--parallel", str(sv.parallel),
        "-c", str(sv.ctx_size),
        "--host", sv.host,
        "--port", str(port),
        *sleep,
        *sv.extra_args,
    ]  # fmt: skip


def download_model(url: str, dest: Path, client: httpx.Client | None = None) -> None:
    """Stream `url` to `<dest>.part`, then rename; nothing is left behind on failure."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    own = client is None
    client = client or httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30.0, read=60.0))
    try:
        with client.stream("GET", url) as r:
            r.raise_for_status()
            total = int(r.headers.get("content-length") or 0)
            done = 0
            with part.open("wb") as f:
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
                    done += len(chunk)
                    pct = f" ({done * 100 // total}%)" if total else ""
                    print(
                        f"\rdownloading {dest.name}: {done >> 20} MiB{pct}", end="", file=sys.stderr
                    )
        print(file=sys.stderr)
        part.replace(dest)
    except (httpx.HTTPError, OSError) as e:
        part.unlink(missing_ok=True)
        raise EmbedServerError(f"download of {url} failed: {e}") from e
    finally:
        if own:
            client.close()


def _auto_port(cfg: Config, model: Path) -> int:
    try:
        return ensure_port(cfg.data_dir, cfg.embed.server.host, model.name)
    except OSError as e:
        raise EmbedServerError(f"can't choose an embed server port: {e}") from e


def _run_child(argv: list[str], env: dict[str, str]) -> int:
    # Windows execvpe spawns a new process and exits: orphans the port, breaks the service.
    try:
        sys.stderr.fileno()
        stream = sys.stderr
    except (AttributeError, OSError, ValueError):
        stream = None
    flags = osutil.no_window_flags() if stream is None or not sys.stderr.isatty() else 0
    proc = subprocess.Popen(argv, env=env, stdout=stream, stderr=stream, creationflags=flags)
    osutil.kill_with_parent(proc)
    try:
        return proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        proc.wait(10)
        return 130


def run(cfg: Config, *, download_only: bool = False, print_cmd: bool = False) -> int:
    sv = cfg.embed.server
    try:
        binary = resolve_binary(sv.binary)
        model = resolve_model(sv.model_file, cfg.data_dir)
        env_add = lib_env(binary, os.environ)
        if print_cmd:
            # Printing must not choose a port: show the saved one, or say it's picked on start.
            shown = cfg.embed.server_port(cfg.data_dir)
            argv = build_argv(binary, model, sv, shown or "<chosen on start>")
            prefix = "".join(f"{k}={shlex.quote(v)} " for k, v in env_add.items())
            print(prefix + shlex.join(argv))
            return 0
        if not model.is_file():
            download_model(sv.model_url, model)
        if download_only:
            print(f"model ready: {model}", file=sys.stderr)
            return 0
        port = sv.port if isinstance(sv.port, int) else _auto_port(cfg, model)
        argv = build_argv(binary, model, sv, port)
        print(f"coderag: embed server on {sv.host}:{port}", file=sys.stderr)
    except EmbedServerError as e:
        print(f"coderag: {e}", file=sys.stderr)
        return 2
    if sys.platform == "win32":
        return _run_child(argv, {**os.environ, **env_add})
    os.execvpe(argv[0], argv, {**os.environ, **env_add})
    return 0  # unreachable: execvpe replaces the process
