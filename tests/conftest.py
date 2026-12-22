import json
import subprocess
from pathlib import Path

import httpx
import pytest

from coderag.config import Config, EmbedConfig
from coderag.embed import Embedder


def write(root: Path, rel: str, text: str | bytes = "x = 1\n") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        p.write_bytes(text)
    else:
        p.write_bytes(text.encode())
    return p


def git_init(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    return path


@pytest.fixture
def cfg(tmp_path) -> Config:
    root = tmp_path / "projects"
    root.mkdir()
    return Config(
        projects_root=root,
        data_dir=tmp_path / "data",
        ignore_file=root / ".coderagignore",
        embed=EmbedConfig(urls=["http://embed.test/v1"], batch_size=8, concurrency=1),
    )


class FakeServer:
    """Deterministic 4-d embeddings; `down` makes every request fail to connect."""

    def __init__(self) -> None:
        self.down = False
        self.texts = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down", request=request)
        inputs = json.loads(request.content)["input"]
        self.texts += len(inputs)
        data = [
            {"index": i, "embedding": [float(len(t)), float(sum(map(ord, t)) % 97), 1.0, 0.5]}
            for i, t in enumerate(inputs)
        ]
        return httpx.Response(200, json={"data": data})


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


@pytest.fixture
def embedder(cfg, server):
    with Embedder(cfg.embed, transport=httpx.MockTransport(server), sleep=lambda s: None) as e:
        yield e
