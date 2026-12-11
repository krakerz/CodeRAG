from __future__ import annotations

import json
import logging
import os
import random
import socket
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

PORT_FILE = "embed-server.port"
PORT_RANGE = (20000, 60999)


def port_file(data_dir: Path) -> Path:
    return data_dir / PORT_FILE


def read_port(data_dir: Path) -> int | None:
    """The persisted port, or None when absent or not a valid port. Never creates anything."""
    try:
        port = int(port_file(data_dir).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def write_port(data_dir: Path, port: int) -> None:
    path = port_file(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(f"{port}\n", encoding="utf-8")
    tmp.replace(path)


def is_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def pick_port(host: str, rng: random.Random | None = None) -> int:
    rng = rng or random.Random()
    for _ in range(200):
        port = rng.randint(*PORT_RANGE)
        if is_free(host, port):
            return port
    raise OSError(f"no free port found in {PORT_RANGE[0]}-{PORT_RANGE[1]} on {host}")


def serves_model(host: str, port: int, model_name: str) -> bool:
    """True when something on host:port answers /v1/models and mentions `model_name`
    (llama-server reports the model file it was started with)."""
    try:
        r = httpx.get(f"http://{host}:{port}/v1/models", timeout=2.0)
        r.raise_for_status()
        return model_name in json.dumps(r.json())
    except (httpx.HTTPError, ValueError):
        return False


def ensure_port(data_dir: Path, host: str, model_name: str) -> int:
    """The auto port for embed-server: reuse the persisted one unless something else holds
    it, otherwise pick, persist and log a new one."""
    port = read_port(data_dir)
    if port is not None:
        if is_free(host, port) or serves_model(host, port, model_name):
            return port
        log.info("persisted embed server port %d is taken by something else", port)
    new = pick_port(host)
    write_port(data_dir, new)
    log.info("embed server port: %d (saved in %s)", new, port_file(data_dir))
    return new
