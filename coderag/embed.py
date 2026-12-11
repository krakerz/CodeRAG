from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Literal

import httpx

from coderag.config import EmbedConfig, embed_api_key

if TYPE_CHECKING:
    from coderag.store import Store

log = logging.getLogger(__name__)

Kind = Literal["document", "query"]

TRIES = 3
BACKOFF_S = (0.5, 1.0, 2.0)
COOLDOWN_S = 60.0
# llama-server answers 400/500 with "input is too large"; LM Studio truncates silently instead.
_TOO_LARGE_STATUS = {400, 413, 500}
_TOO_LARGE_MARKERS = ("too large", "exceed")


class EmbedError(RuntimeError):
    pass


class EmbedUnavailable(EmbedError):
    """Every configured URL failed; the caller should queue the work and carry on."""


class _TooLarge(Exception):
    pass


class _Transient(Exception):
    pass


def _is_too_large(resp: httpx.Response) -> bool:
    if resp.status_code not in _TOO_LARGE_STATUS:
        return False
    body = resp.text.lower()
    return any(m in body for m in _TOO_LARGE_MARKERS)


class Embedder:
    def __init__(
        self,
        cfg: EmbedConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self._clock = clock
        self._sleep = sleep
        key = embed_api_key(cfg)
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        self._client = httpx.Client(transport=transport, timeout=cfg.timeout_s, headers=headers)
        self._lock = threading.Lock()
        self._down_until: dict[str, float] = {}
        self._warned: set[str] = set()
        self._dim: int | None = None

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Embedder:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def prefixed(self, text: str, kind: Kind) -> str:
        return (self.cfg.query_prefix if kind == "query" else self.cfg.document_prefix) + text

    def embed(self, texts: Sequence[str], kind: Kind = "document") -> list[list[float]]:
        """One vector per text, in input order. Prefixes are added here."""
        return self._embed_prefixed([self.prefixed(t, kind) for t in texts])

    def embed_with_cache(
        self, store: Store, texts: Sequence[str], kind: Kind = "document"
    ) -> list[list[float]]:
        """Like `embed`, but only texts missing from the store's cache hit the server.

        The cache key covers model id and prefixed text, so a changed prefix or model
        never reuses old vectors.
        """
        prefixed = [self.prefixed(t, kind) for t in texts]
        cached = store.get_cached_vectors(self.cfg.model, prefixed)
        misses = [t for t in dict.fromkeys(prefixed) if t not in cached]
        if misses:
            fresh = dict(zip(misses, self._embed_prefixed(misses), strict=True))
            store.put_cached_vectors(self.cfg.model, fresh)
            cached.update(fresh)
        return [cached[t] for t in prefixed]

    def probe(self) -> tuple[str, int]:
        """Embed one short text; returns (model, dimension) for fixing the index dimension."""
        (vec,) = self.embed(["probe"], "query")
        return self.cfg.model, len(vec)

    def _embed_prefixed(self, texts: Sequence[str]) -> list[list[float]]:
        size = self.cfg.batch_size
        batches = [list(texts[i : i + size]) for i in range(0, len(texts), size)]
        if len(batches) <= 1 or self.cfg.concurrency <= 1:
            results = [self._embed_batch(b) for b in batches]
        else:
            with ThreadPoolExecutor(max_workers=self.cfg.concurrency) as pool:
                results = list(pool.map(self._embed_batch, batches))
        return [v for r in results for v in r]

    def _embed_batch(self, batch: list[str]) -> list[list[float]]:
        try:
            return self._post(batch)
        except _TooLarge:
            pass
        if len(batch) > 1:
            mid = len(batch) // 2
            return self._embed_batch(batch[:mid]) + self._embed_batch(batch[mid:])
        return [self._embed_shrinking(batch[0])]

    def _embed_shrinking(self, text: str) -> list[float]:
        """A single text the server rejects: truncate (halving past max_chars) until it fits."""
        limit = min(len(text), self.cfg.max_chars)
        if text not in self._warned:
            self._warned.add(text)
            log.warning("embed input too large (%d chars); truncating to %d", len(text), limit)
        while True:
            if len(text) > limit:
                text = text[:limit]
            try:
                return self._post([text])[0]
            except _TooLarge:
                if limit <= 1:
                    raise EmbedError("server rejects even a 1-character input") from None
                limit = min(limit, len(text)) // 2

    def _urls_in_order(self) -> list[str]:
        now = self._clock()
        with self._lock:
            ready = [u for u in self.cfg.urls if self._down_until.get(u, 0.0) <= now]
        # Everything cooling down: still try them all rather than fail without a request.
        return ready or list(self.cfg.urls)

    def _mark_down(self, url: str) -> None:
        with self._lock:
            self._down_until[url] = self._clock() + COOLDOWN_S

    def _post(self, batch: list[str]) -> list[list[float]]:
        errors: list[str] = []
        for url in self._urls_in_order():
            try:
                return self._post_retrying(url, batch)
            except _Transient as e:
                self._mark_down(url)
                errors.append(f"{url}: {e}")
                log.warning("embed URL %s failed: %s", url, e)
        raise EmbedUnavailable("all embedding URLs failed: " + "; ".join(errors))

    def _post_retrying(self, url: str, batch: list[str]) -> list[list[float]]:
        for attempt in range(TRIES):
            try:
                return self._post_once(url, batch)
            except _Transient as e:
                if attempt == TRIES - 1:
                    raise
                log.info("embed retry %d for %s: %s", attempt + 1, url, e)
                self._sleep(BACKOFF_S[attempt])
        raise AssertionError("unreachable")

    def _post_once(self, url: str, batch: list[str]) -> list[list[float]]:
        endpoint = url.rstrip("/") + "/embeddings"
        try:
            resp = self._client.post(endpoint, json={"model": self.cfg.model, "input": batch})
        except (httpx.ConnectError, httpx.TimeoutException, httpx.RemoteProtocolError) as e:
            raise _Transient(type(e).__name__) from e
        if resp.status_code >= 400:
            if _is_too_large(resp):
                raise _TooLarge
            if resp.status_code >= 500 or resp.status_code == 429:
                raise _Transient(f"HTTP {resp.status_code}")
            raise EmbedError(f"{url}: HTTP {resp.status_code} (batch of {len(batch)})")
        return self._parse(url, batch, resp)

    def _parse(self, url: str, batch: list[str], resp: httpx.Response) -> list[list[float]]:
        where = f"{url} (batch of {len(batch)})"
        try:
            data = sorted(resp.json()["data"], key=lambda d: d["index"])
            vecs = [[float(x) for x in d["embedding"]] for d in data]
        except (ValueError, KeyError, TypeError) as e:
            raise EmbedError(f"{where}: malformed embeddings response: {e}") from e
        if len(vecs) != len(batch):
            raise EmbedError(f"{where}: got {len(vecs)} vectors for {len(batch)} texts")
        dims = {len(v) for v in vecs}
        if len(dims) > 1 or 0 in dims:
            raise EmbedError(f"{where}: inconsistent vector dimensions {sorted(dims)}")
        (dim,) = dims
        with self._lock:
            if self._dim is None:
                self._dim = dim
            elif self._dim != dim:
                raise EmbedError(f"{where}: dimension {dim}, expected {self._dim}")
        return vecs
