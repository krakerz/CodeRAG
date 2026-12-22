from __future__ import annotations

import dataclasses
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from coderag import paths
from coderag.ports import read_port

AUTO = "auto"
DEFAULT_CONFIG_PATH = "~/.config/coderag/config.toml"


class ConfigError(ValueError):
    pass


MODEL_URL = (
    "https://huggingface.co/nomic-ai/nomic-embed-text-v1.5-GGUF/resolve/main/"
    "nomic-embed-text-v1.5.f16.gguf"
)


@dataclass(slots=True)
class EmbedServerConfig:
    binary: str = "llama-server"
    model_file: str = "nomic-embed-text-v1.5.f16.gguf"
    model_url: str = MODEL_URL
    host: str = "127.0.0.1"
    # "auto": a random free port, chosen by `coderag embed-server` and kept in <data_dir>.
    port: int | str = AUTO
    pooling: str = "mean"
    gpu_layers: int = 99
    ctx_size: int = 8192
    batch: int = 2048
    parallel: int = 4
    # Unload the model after N idle seconds (0 disables sleeping).
    sleep_idle_seconds: int = 300
    extra_args: list[str] = field(default_factory=list)


@dataclass(slots=True)
class BackendConfig:
    name: str
    url: str
    # The server-side model id; embed.model stays the canonical id for cache keys and index meta.
    model: str
    api_key_env: str = ""
    env_file: Path | None = None


def default_backends() -> list[BackendConfig]:
    return [
        BackendConfig("llama-server", AUTO, "nomic-embed-text-v1.5"),
        BackendConfig(
            "lmstudio",
            "http://127.0.0.1:1234/v1",
            "text-embedding-nomic-embed-text-v1.5",
            "CODERAG_LMSTUDIO_API_KEY",
        ),
        BackendConfig("ollama", "http://127.0.0.1:11434/v1", "nomic-embed-text"),
    ]


@dataclass(slots=True)
class EmbedConfig:
    # Tried in order. A url of "auto" is the embed-server's own address (server.host/port).
    backends: list[BackendConfig] = field(default_factory=default_backends)
    # Legacy: plain URLs that all use `model`; takes the place of `backends` when set.
    urls: list[str] = field(default_factory=list)
    model: str = "nomic-embed-text-v1.5"
    batch_size: int = 16
    concurrency: int = 4
    timeout_s: float = 60.0
    # Task prefixes nomic-embed-text needs; "" for models without them.
    document_prefix: str = "search_document: "
    query_prefix: str = "search_query: "
    # Longest text sent after the server rejected it as too large.
    max_chars: int = 6000
    api_key_env: str = "CODERAG_EMBED_API_KEY"
    env_file: Path | None = None
    server: EmbedServerConfig = field(default_factory=EmbedServerConfig)

    def server_port(self, data_dir: Path | None) -> int | None:
        """The pinned port, or the saved auto one; None until `coderag embed-server` has chosen.
        Only reads the port file: clients never pick a port themselves."""
        if isinstance(self.server.port, int):
            return self.server.port
        return read_port(data_dir) if data_dir else None

    def server_url(self, data_dir: Path | None) -> str | None:
        port = self.server_port(data_dir)
        return f"http://{self.server.host}:{port}/v1" if port else None

    def resolve(self, b: BackendConfig, data_dir: Path | None) -> BackendConfig | None:
        """`b` with url "auto" replaced by the embed-server URL (None: not started yet)."""
        if b.url != AUTO:
            return b
        url = self.server_url(data_dir)
        return dataclasses.replace(b, url=url) if url else None

    def resolved_backends(self, data_dir: Path | None) -> list[BackendConfig]:
        """The usable backends in order; "auto" ones without a port yet are left out."""
        if self.urls:
            return [
                BackendConfig(u, u, self.model, self.api_key_env, self.env_file) for u in self.urls
            ]
        return [r for b in self.backends if (r := self.resolve(b, data_dir))]


CHECK_MODES = ("daily", "weekly", "off")
NOTIFY_MODES = ("cli", "desktop", "off")


@dataclass(slots=True)
class UpdateConfig:
    check: str = "daily"
    notify: str = "cli"


@dataclass(slots=True)
class Config:
    projects_root: Path = field(default_factory=lambda: Path("~/Projects").expanduser())
    data_dir: Path = field(default_factory=paths.data_dir)
    ignore_file: Path = field(
        default_factory=lambda: Path("~/Projects/.coderagignore").expanduser()
    )
    max_file_bytes: int = 1024 * 1024
    # Log every search to <data_dir>/query-log.jsonl for `coderag gain`.
    query_log: bool = True
    embed: EmbedConfig = field(default_factory=EmbedConfig)
    update: UpdateConfig = field(default_factory=UpdateConfig)


def config_path() -> Path:
    if os.environ.get("CODERAG_CONFIG"):
        return Path(os.environ["CODERAG_CONFIG"]).expanduser()
    return paths.config_file()


def load_config(path: Path | None = None) -> Config:
    path = path or config_path()
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Config()
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: invalid TOML: {e}") from e
    return parse_config(raw)


def parse_config(raw: dict[str, Any]) -> Config:
    cfg = Config()
    raw = dict(raw)
    embed_raw = raw.pop("embed", {})
    if not isinstance(embed_raw, dict):
        raise ConfigError("config key 'embed' must be a table")
    embed_raw = dict(embed_raw)
    server_raw = embed_raw.pop("server", {})
    if not isinstance(server_raw, dict):
        raise ConfigError("config key 'embed.server' must be a table")
    server_raw = dict(server_raw)
    update_raw = raw.pop("update", {})
    if not isinstance(update_raw, dict):
        raise ConfigError("config key 'update' must be a table")
    update_raw = dict(update_raw)

    cfg.projects_root = _path(raw, "projects_root", cfg.projects_root)
    cfg.data_dir = _path(raw, "data_dir", cfg.data_dir)
    # Unset: the ignore file lives in the projects root, so `coderag init` only has to set one key.
    cfg.ignore_file = _path(raw, "ignore_file", cfg.projects_root / ".coderagignore")
    cfg.max_file_bytes = _int(raw, "max_file_bytes", cfg.max_file_bytes)
    if "query_log" in raw:
        v = raw.pop("query_log")
        if not isinstance(v, bool):
            raise ConfigError("config key 'query_log' must be true or false")
        cfg.query_log = v
    _no_unknown(raw, "")

    e = cfg.embed
    if "urls" in embed_raw:
        urls = embed_raw.pop("urls")
        if (
            not isinstance(urls, list)
            or not urls
            or not all(isinstance(u, str) and u for u in urls)
        ):
            raise ConfigError("config key 'embed.urls' must be a non-empty list of strings")
        if "backends" in embed_raw:
            raise ConfigError(
                "config keys 'embed.urls' and 'embed.backends' are mutually exclusive"
            )
        e.urls = urls
    if "backends" in embed_raw:
        e.backends = _backends(embed_raw.pop("backends"))
    e.model = _str(embed_raw, "model", e.model, "embed.")
    e.batch_size = _int(embed_raw, "batch_size", e.batch_size, "embed.")
    e.concurrency = _int(embed_raw, "concurrency", e.concurrency, "embed.")
    e.timeout_s = _float(embed_raw, "timeout_s", e.timeout_s, "embed.")
    e.document_prefix = _str(embed_raw, "document_prefix", e.document_prefix, "embed.", empty=True)
    e.query_prefix = _str(embed_raw, "query_prefix", e.query_prefix, "embed.", empty=True)
    e.max_chars = _int(embed_raw, "max_chars", e.max_chars, "embed.")
    e.api_key_env = _str(embed_raw, "api_key_env", e.api_key_env, "embed.")
    if "env_file" in embed_raw:
        e.env_file = _path(embed_raw, "env_file", Path())
    _no_unknown(embed_raw, "embed.")

    sv, p = e.server, "embed.server."
    sv.binary = _str(server_raw, "binary", sv.binary, p)
    sv.model_file = _str(server_raw, "model_file", sv.model_file, p)
    sv.model_url = _str(server_raw, "model_url", sv.model_url, p)
    sv.host = _str(server_raw, "host", sv.host, p)
    sv.port = _port(server_raw, sv.port, p)
    sv.pooling = _str(server_raw, "pooling", sv.pooling, p)
    sv.gpu_layers = _int(server_raw, "gpu_layers", sv.gpu_layers, p)
    sv.ctx_size = _int(server_raw, "ctx_size", sv.ctx_size, p)
    sv.batch = _int(server_raw, "batch", sv.batch, p)
    sv.parallel = _int(server_raw, "parallel", sv.parallel, p)
    sv.sleep_idle_seconds = _int(
        server_raw, "sleep_idle_seconds", sv.sleep_idle_seconds, p, min_val=0
    )
    extra = server_raw.pop("extra_args", sv.extra_args)
    if not isinstance(extra, list) or not all(isinstance(a, str) for a in extra):
        raise ConfigError("config key 'embed.server.extra_args' must be a list of strings")
    sv.extra_args = extra
    _no_unknown(server_raw, p)

    u = cfg.update
    u.check = _choice(update_raw, "check", u.check, CHECK_MODES, "update.")
    u.notify = _choice(update_raw, "notify", u.notify, NOTIFY_MODES, "update.")
    _no_unknown(update_raw, "update.")
    return cfg


def _backends(raw: Any) -> list[BackendConfig]:
    if not isinstance(raw, list) or not raw or not all(isinstance(b, dict) for b in raw):
        raise ConfigError("config key 'embed.backends' must be a non-empty array of tables")
    out = []
    for i, item in enumerate(raw):
        t, p = dict(item), f"embed.backends[{i}]."
        b = BackendConfig(
            name=_str(t, "name", "", p),
            url=_str(t, "url", "", p),
            model=_str(t, "model", "", p),
            api_key_env=_str(t, "api_key_env", "", p, empty=True),
        )
        if "env_file" in t:
            b.env_file = _path(t, "env_file", Path(), p)
        _no_unknown(t, p)
        out.append(b)
    names = [b.name for b in out]
    if len(set(names)) != len(names):
        raise ConfigError("config key 'embed.backends': names must be unique")
    return out


def _no_unknown(table: dict[str, Any], prefix: str) -> None:
    if table:
        names = ", ".join(f"'{prefix}{k}'" for k in sorted(table))
        raise ConfigError(f"unknown config key(s): {names}")


def _str(
    t: dict[str, Any], key: str, default: str, prefix: str = "", *, empty: bool = False
) -> str:
    v = t.pop(key, default)
    if not isinstance(v, str) or not (v or empty):
        raise ConfigError(f"config key '{prefix}{key}' must be a non-empty string")
    return v


def _choice(
    t: dict[str, Any], key: str, default: str, choices: tuple[str, ...], prefix: str = ""
) -> str:
    v = t.pop(key, default)
    if v not in choices:
        opts = ", ".join(f'"{c}"' for c in choices)
        raise ConfigError(f"config key '{prefix}{key}' must be one of {opts}")
    return v


def _int(t: dict[str, Any], key: str, default: int, prefix: str = "", *, min_val: int = 1) -> int:
    v = t.pop(key, default)
    if isinstance(v, bool) or not isinstance(v, int) or v < min_val:
        kind = "non-negative" if min_val == 0 else "positive"
        raise ConfigError(f"config key '{prefix}{key}' must be a {kind} integer")
    return v


def _port(t: dict[str, Any], default: int | str, prefix: str) -> int | str:
    if t.get("port", default) == AUTO:
        t.pop("port", None)
        return AUTO
    try:
        return _int(t, "port", 0, prefix)
    except ConfigError:
        msg = f"config key '{prefix}port' must be \"auto\" or a positive integer"
        raise ConfigError(msg) from None


def _float(t: dict[str, Any], key: str, default: float, prefix: str = "") -> float:
    v = t.pop(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
        raise ConfigError(f"config key '{prefix}{key}' must be a positive number")
    return float(v)


def _path(t: dict[str, Any], key: str, default: Path, prefix: str = "") -> Path:
    v = t.pop(key, None)
    if v is None:
        return default
    if not isinstance(v, str) or not v:
        raise ConfigError(f"config key '{prefix}{key}' must be a non-empty path string")
    return Path(v).expanduser()


def read_env_file(path: Path, var: str) -> str | None:
    """Value of `var` in a dotenv file (KEY=value, optional `export`, optional quotes)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removeprefix("export ").lstrip()
        key, sep, value = line.partition("=")
        if sep and key.strip() == var:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            return value
    return None


def backend_api_key(cfg: EmbedConfig, backend: BackendConfig) -> str | None:
    """API key from the environment first, then from the env file (the backend's, else
    `embed.env_file`); never logged. No `api_key_env` means no key."""
    var = backend.api_key_env
    if not var:
        return None
    env_file = backend.env_file or cfg.env_file
    return os.environ.get(var) or (read_env_file(env_file, var) if env_file else None)


def embed_api_key(cfg: EmbedConfig) -> str | None:
    """The key named by `embed.api_key_env` (what `embed.urls` entries use)."""
    return backend_api_key(cfg, BackendConfig("", "", "", cfg.api_key_env, cfg.env_file))


def embed_server_url(cfg: Config) -> str | None:
    """The embed-server's /v1 URL, or None while its auto port hasn't been chosen yet."""
    return cfg.embed.server_url(cfg.data_dir)
