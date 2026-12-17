from __future__ import annotations

import hashlib
import logging
import math
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Literal

import httpx

from coderag.config import BackendConfig, EmbedConfig, backend_api_key

if TYPE_CHECKING:
    from pathlib import Path

    from coderag.store import Store

log = logging.getLogger(__name__)

Kind = Literal["document", "query"]

TRIES = 3
BACKOFF_S = (0.5, 1.0, 2.0)
COOLDOWN_S = 60.0
# llama-server answers 400/500 with "input is too large"; LM Studio truncates silently instead.
_TOO_LARGE_STATUS = {400, 413, 500}
_TOO_LARGE_MARKERS = ("too large", "exceed")
# Servers disagree on how they say "no such model": 404, or 400 with a message like these.
_MODEL_MISSING_MARKERS = ("not found", "not loaded", "does not exist", "no such", "unknown model")
PROBE_TEXT = "probe"
# Cosine floor for a fallback backend's probe vector vs the index's. Measured: the same nomic
# v1.5 as f16 (llama-server) vs LM Studio's ~84 MB quantisation gives 0.94-0.96, another model
# (v2-moe) about 0.0, so 0.85 separates them with room on both sides.
PROBE_MIN_COSINE = 0.85


class EmbedError(RuntimeError):
    pass


class EmbedUnavailable(EmbedError):
    """Every configured backend failed; the caller should queue the work and carry on."""


class _TooLarge(Exception):
    pass


class _Transient(Exception):
    pass


class _ModelMissing(_Transient):
    """The backend answers but doesn't serve the model: unavailable, and retrying won't help."""


def _is_too_large(resp: httpx.Response) -> bool:
    if resp.status_code not in _TOO_LARGE_STATUS:
        return False
    body = resp.text.lower()
    return any(m in body for m in _TOO_LARGE_MARKERS)


def _is_model_missing(resp: httpx.Response) -> bool:
    if resp.status_code == 404:
        return True
    return resp.status_code == 400 and any(m in resp.text.lower() for m in _MODEL_MISSING_MARKERS)


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b):
        return -1.0
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(x * x for x in b))
    if not na or not nb:
        return -1.0
    return sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)


def _label(b: BackendConfig) -> str:
    return b.url if b.name == b.url else f"{b.name} ({b.url})"


class Embedder:
    def __init__(
        self,
        cfg: EmbedConfig,
        *,
        data_dir: Path | None = None,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self._clock = clock
        self._sleep = sleep
        self._data_dir = data_dir
        self._backends: list[BackendConfig] = []
        self._headers: dict[str, dict[str, str]] = {}
        self._refresh_backends()
        self._client = httpx.Client(transport=transport, timeout=cfg.timeout_s)
        self._lock = threading.Lock()
        self._verify_lock = threading.Lock()
        self._active: str | None = None
        self._reference: list[float] | None = None
        self._verified: set[str] = set()
        self._refused: set[str] = set()
        self.probe_vector: list[float] | None = None
        self._down_until: dict[str, float] = {}
        self._warned: set[str] = set()
        self._dim: int | None = None

    def _refresh_backends(self) -> None:
        """(Re)read the backend list: an "auto" URL appears once `coderag embed-server` has
        chosen its port, and changes if it picks a new one."""
        backends = self.cfg.resolved_backends(self._data_dir)
        if backends == self._backends:
            return
        self._headers = {}
        for b in backends:
            key = backend_api_key(self.cfg, b)
            self._headers[b.name] = {"Authorization": f"Bearer {key}"} if key else {}
        self._backends = backends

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

    @property
    def active_backend(self) -> str | None:
        return self._active

    def probe(self) -> tuple[str, int]:
        """Embed one short text; returns (model, dimension) for fixing the index dimension.
        The vector is kept in `probe_vector` for the index to store as its reference."""
        (vec,) = self.embed([PROBE_TEXT], "query")
        self.probe_vector = vec
        return self.cfg.model, len(vec)

    def set_reference_probe(self, vec: list[float] | None) -> None:
        """The index's stored probe vector; fallbacks are checked against it on first use."""
        with self._verify_lock:
            self._reference = vec
            self._verified.clear()
            self._refused.clear()

    def _verify(self, b: BackendConfig) -> bool:
        """A fallback backend must reproduce the index's probe vector (cosine >= PROBE_MIN_COSINE)
        before its vectors are mixed in; otherwise it serves a different model and is refused."""
        if self._reference is None or b.name == self._backends[0].name:
            return True
        with self._verify_lock:
            if b.name in self._verified:
                return True
            if b.name in self._refused:
                return False
            ref = self._reference
            try:
                (vec,) = self._post_retrying(b, [self.prefixed(PROBE_TEXT, "query")])
                sim = _cosine(ref, vec)
            except EmbedError as e:
                sim = -1.0
                log.warning("embed backend %s refused: probe failed: %s", _label(b), e)
            if sim < PROBE_MIN_COSINE:
                self._refused.add(b.name)
                log.warning(
                    "embed backend %s refused for this index: probe vector differs from the "
                    "index's (cosine %.3f < %.2f); it is probably another model",
                    _label(b),
                    sim,
                    PROBE_MIN_COSINE,
                )
                return False
            self._verified.add(b.name)
            return True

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
        key = hashlib.sha256(text.encode()).hexdigest()
        if key not in self._warned:
            self._warned.add(key)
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

    def _backends_in_order(self) -> list[BackendConfig]:
        now = self._clock()
        with self._lock:
            self._refresh_backends()
            usable = [b for b in self._backends if b.name not in self._refused]
            ready = [b for b in usable if self._down_until.get(b.name, 0.0) <= now]
        # Everything cooling down: still try them all rather than fail without a request.
        return ready or usable

    def _mark_down(self, b: BackendConfig) -> None:
        with self._lock:
            self._down_until[b.name] = self._clock() + COOLDOWN_S

    def _note_active(self, b: BackendConfig) -> None:
        with self._lock:
            previous, self._active = self._active, b.name
        if previous == b.name:
            return
        if previous is None:
            log.info("embedding via %s", _label(b))
        else:
            log.warning("embed backend switched from %s to %s", previous, _label(b))

    def _post(self, batch: list[str]) -> list[list[float]]:
        errors: list[str] = []
        for b in self._backends_in_order():
            try:
                if not self._verify(b):
                    errors.append(f"{_label(b)}: refused (different model)")
                    continue
                vecs = self._post_retrying(b, batch)
            except _Transient as e:
                self._mark_down(b)
                errors.append(f"{_label(b)}: {e}")
                log.warning("embed backend %s failed: %s", _label(b), e)
                continue
            self._note_active(b)
            return vecs
        if not errors:
            raise EmbedUnavailable(
                "no embedding backend configured yet: run `coderag embed-server` first"
            )
        raise EmbedUnavailable("all embedding backends failed: " + "; ".join(errors))

    def _post_retrying(self, b: BackendConfig, batch: list[str]) -> list[list[float]]:
        for attempt in range(TRIES):
            try:
                return self._post_once(b, batch)
            except _ModelMissing:
                raise
            except _Transient as e:
                if attempt == TRIES - 1:
                    raise
                log.info("embed retry %d for %s: %s", attempt + 1, b.name, e)
                self._sleep(BACKOFF_S[attempt])
        raise AssertionError("unreachable")

    def _post_once(self, b: BackendConfig, batch: list[str]) -> list[list[float]]:
        endpoint = b.url.rstrip("/") + "/embeddings"
        try:
            resp = self._client.post(
                endpoint, json={"model": b.model, "input": batch}, headers=self._headers[b.name]
            )
        except (httpx.ConnectError, httpx.TimeoutException, httpx.RemoteProtocolError) as e:
            raise _Transient(type(e).__name__) from e
        if resp.status_code >= 400:
            if _is_too_large(resp):
                raise _TooLarge
            if _is_model_missing(resp):
                raise _ModelMissing(f"model {b.model!r} not available (HTTP {resp.status_code})")
            if resp.status_code >= 500 or resp.status_code == 429:
                raise _Transient(f"HTTP {resp.status_code}")
            raise EmbedError(f"{b.url}: HTTP {resp.status_code} (batch of {len(batch)})")
        return self._parse(b.url, batch, resp)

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
