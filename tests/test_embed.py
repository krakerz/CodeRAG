import json
import os
import threading
import time

import httpx
import pytest

from coderag.config import BackendConfig, EmbedConfig
from coderag.embed import Embedder, EmbedError, EmbedUnavailable
from coderag.store import open_store

DIM = 4


def vec_for(text: str) -> list[float]:
    # Deterministic and text-dependent, so order mix-ups show.
    return [float(len(text)), float(sum(map(ord, text)) % 997), 1.0, 0.5]


class Server:
    """Records requests; `handler(request, inputs)` may return a Response to override."""

    def __init__(self, handler=None):
        self.requests: list[httpx.Request] = []
        self.inputs: list[list[str]] = []
        self.handler = handler
        self.lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        with self.lock:
            self.requests.append(request)
            self.inputs.append(body["input"])
        if self.handler and (resp := self.handler(request, body["input"])) is not None:
            return resp
        # Reverse the data order to prove the client sorts by index.
        data = [
            {"index": i, "embedding": vec_for(t), "object": "embedding"}
            for i, t in enumerate(body["input"])
        ]
        return httpx.Response(200, json={"data": data[::-1]})

    def hosts(self):
        return [r.url.host for r in self.requests]


def failing_first(n: int, status: int):
    """Handler failing the first `n` requests with `status`, then passing through."""
    count = []

    def handler(request, inputs):
        count.append(1)
        return httpx.Response(status) if len(count) <= n else None

    return handler


def make(server, **kw):
    cfg = EmbedConfig(**{"urls": ["http://a/v1"], **kw})
    return Embedder(cfg, transport=httpx.MockTransport(server), sleep=lambda s: None)


def test_order_preserved_across_batches_and_concurrency():
    texts = [f"text {i}" * (i % 5 + 1) for i in range(50)]

    def slow(request, inputs):
        time.sleep(0.02 if len(inputs[0]) % 2 else 0)

    srv = Server(slow)
    out = make(srv, batch_size=7, concurrency=4, document_prefix="").embed(texts)
    assert out == [vec_for(t) for t in texts]
    assert sorted(len(i) for i in srv.inputs) == sorted([7] * 7 + [1])
    assert str(srv.requests[0].url) == "http://a/v1/embeddings"
    assert json.loads(srv.requests[0].content)["model"] == EmbedConfig().model


def test_empty_input_makes_no_request():
    srv = Server()
    assert make(srv).embed([]) == []
    assert srv.requests == []


def test_prefix_per_kind():
    srv = Server()
    emb = make(srv, document_prefix="D:", query_prefix="Q:")
    assert emb.embed(["x"]) == [vec_for("D:x")]
    assert emb.embed(["x"], "query") == [vec_for("Q:x")]
    assert srv.inputs == [["D:x"], ["Q:x"]]


def test_cache_hits_skip_requests_and_misses_are_written(tmp_path):
    srv = Server()
    emb = make(srv, batch_size=2)
    with open_store("r", tmp_path) as st:
        first = emb.embed_with_cache(st, ["a", "b", "a"])
        assert len(srv.requests) == 1
        assert srv.inputs[0] == ["search_document: a", "search_document: b"]
        assert emb.embed_with_cache(st, ["a", "b", "a"]) == first
        assert len(srv.requests) == 1
        mixed = emb.embed_with_cache(st, ["b", "c"])
        assert mixed == [vec_for("search_document: b"), vec_for("search_document: c")]
        assert srv.inputs[-1] == ["search_document: c"]
        assert emb.embed_with_cache(st, []) == []


def test_cache_key_includes_prefix_and_model(tmp_path):
    srv = Server()
    with open_store("r", tmp_path) as st:
        make(srv).embed_with_cache(st, ["a"])
        make(srv).embed_with_cache(st, ["a"], "query")
        make(srv, model="other").embed_with_cache(st, ["a"])
        make(srv, document_prefix="").embed_with_cache(st, ["a"])
        assert len(srv.requests) == 4


def test_retry_then_success():
    srv = Server(failing_first(2, 503))
    sleeps = []
    emb = make(srv)
    emb._sleep = sleeps.append
    assert emb.embed(["x"]) == [vec_for("search_document: x")]
    assert len(srv.requests) == 3
    assert sleeps == [0.5, 1.0]


def test_429_is_retried():
    srv = Server(failing_first(1, 429))
    make(srv).embed(["x"])
    assert len(srv.requests) == 2


def test_client_error_is_not_retried():
    srv = Server(lambda r, i: httpx.Response(401, text="nope"))
    with pytest.raises(EmbedError, match="HTTP 401") as e:
        make(srv).embed(["x"])
    assert not isinstance(e.value, EmbedUnavailable)
    assert len(srv.requests) == 1


def test_connect_error_retried_then_unavailable():
    attempts = []

    def boom(request):
        attempts.append(1)
        raise httpx.ConnectError("refused")

    emb = Embedder(
        EmbedConfig(urls=["http://a/v1"]),
        transport=httpx.MockTransport(boom),
        sleep=lambda s: None,
    )
    with pytest.raises(EmbedUnavailable, match="http://a/v1"):
        emb.embed(["x"])
    assert len(attempts) == 3


def test_fallback_and_cooldown():
    now = [0.0]

    def handler(request, inputs):
        return httpx.Response(500, text="boom") if request.url.host == "dead" else None

    srv = Server(handler)
    cfg = EmbedConfig(urls=["http://dead/v1", "http://alive/v1"], batch_size=1, concurrency=1)
    emb = Embedder(
        cfg, transport=httpx.MockTransport(srv), clock=lambda: now[0], sleep=lambda s: None
    )
    emb.embed(["a"])
    assert srv.hosts() == ["dead"] * 3 + ["alive"]
    emb.embed(["b", "c"])  # primary is cooling down: not touched
    assert srv.hosts()[4:] == ["alive", "alive"]
    now[0] = 61.0
    emb.embed(["d"])
    assert srv.hosts()[6:] == ["dead"] * 3 + ["alive"]


def test_all_down_raises_unavailable():
    srv = Server(lambda r, i: httpx.Response(502))
    emb = make(srv, urls=["http://a/v1", "http://b/v1"])
    with pytest.raises(EmbedUnavailable):
        emb.embed(["x"])
    # Everything is cooling down, but a later call still tries rather than failing blind.
    n = len(srv.requests)
    with pytest.raises(EmbedUnavailable):
        emb.embed(["x"])
    assert len(srv.requests) > n


def test_too_large_splits_then_truncates():
    def handler(request, inputs):
        if any(len(t) > 30 for t in inputs):
            return httpx.Response(500, json={"error": {"message": "input is too large"}})

    srv = Server(handler)
    emb = make(srv, batch_size=4, document_prefix="", max_chars=20)
    out = emb.embed(["a", "b" * 100, "c", "d"])
    assert out == [vec_for("a"), vec_for("b" * 20), vec_for("c"), vec_for("d")]
    # Not retried blindly: the oversized text went out untruncated exactly once.
    assert sum(i == ["b" * 100] for i in srv.inputs) == 1


def test_too_large_halves_below_max_chars():
    def handler(request, inputs):
        if any(len(t) > 10 for t in inputs):
            return httpx.Response(400, text="Input is too large")

    out = make(Server(handler), document_prefix="", max_chars=50).embed(["z" * 200])
    assert out == [vec_for("z" * 6)]  # 50 -> 25 -> 12 -> 6


def test_too_large_warns_once_per_text(caplog):
    def handler(request, inputs):
        if any(len(t) > 5 for t in inputs):
            return httpx.Response(500, text="too large")

    emb = make(Server(handler), document_prefix="", max_chars=5)
    with caplog.at_level("WARNING", logger="coderag.embed"):
        emb.embed(["x" * 50])
        emb.embed(["y" * 50])
        emb.embed(["x" * 50])
    warns = [r for r in caplog.records if "too large" in r.message]
    assert len(warns) == 2  # each distinct text warns once; the repeated text adds nothing


def test_auth_header(monkeypatch):
    monkeypatch.setenv("K_ENV", "sekret")
    srv = Server()
    make(srv, api_key_env="K_ENV").embed(["x"])
    assert srv.requests[0].headers["authorization"] == "Bearer sekret"
    monkeypatch.delenv("K_ENV")
    srv2 = Server()
    make(srv2, api_key_env="K_ENV").embed(["x"])
    assert "authorization" not in srv2.requests[0].headers


def test_dimension_mismatch_in_batch():
    def handler(request, inputs):
        data = [{"index": i, "embedding": [1.0] * (2 + i)} for i in range(len(inputs))]
        return httpx.Response(200, json={"data": data})

    with pytest.raises(EmbedError, match=r"http://a/v1 .*batch of 2.*dimensions"):
        make(Server(handler)).embed(["a", "b"])


def test_dimension_mismatch_across_batches():
    n = []

    def handler(request, inputs):
        n.append(1)
        dim = 3 if len(n) == 1 else 5
        data = [{"index": i, "embedding": [1.0] * dim} for i in range(len(inputs))]
        return httpx.Response(200, json={"data": data})

    emb = make(Server(handler), batch_size=1, concurrency=1)
    with pytest.raises(EmbedError, match="expected 3"):
        emb.embed(["a", "b"])


def test_count_mismatch_and_malformed():
    srv = Server(lambda r, i: httpx.Response(200, json={"data": []}))
    with pytest.raises(EmbedError, match="0 vectors for 1 texts"):
        make(srv).embed(["a"])
    srv = Server(lambda r, i: httpx.Response(200, json={"nope": 1}))
    with pytest.raises(EmbedError, match="malformed"):
        make(srv).embed(["a"])


def test_probe():
    assert make(Server()).probe() == (EmbedConfig().model, DIM)


@pytest.mark.live
@pytest.mark.skipif(not os.environ.get("CODERAG_LIVE_EMBED_URL"), reason="CODERAG_LIVE_EMBED_URL")
def test_live_server():
    cfg = EmbedConfig(urls=[os.environ["CODERAG_LIVE_EMBED_URL"]])
    with Embedder(cfg) as emb:
        docs = emb.embed(["def add(a, b): return a + b", "The weather is sunny"])
        (q,) = emb.embed(["function that adds two numbers"], "query")
    assert len(docs[0]) == len(q) > 0

    def dot(a, b):
        return sum(x * y for x, y in zip(a, b, strict=True))

    assert dot(q, docs[0]) > dot(q, docs[1])


def backends_cfg(**kw):
    bs = [
        BackendConfig("llama", "http://llama/v1", "m-llama"),
        BackendConfig("lms", "http://lms/v1", "m-lms", "LMS_KEY"),
    ]
    return EmbedConfig(backends=bs, batch_size=1, concurrency=1, **kw)


def test_each_backend_gets_its_own_model_and_key(monkeypatch):
    monkeypatch.setenv("LMS_KEY", "k-lms")
    srv = Server(lambda r, i: httpx.Response(500, text="boom") if r.url.host == "llama" else None)
    emb = Embedder(backends_cfg(), transport=httpx.MockTransport(srv), sleep=lambda s: None)
    emb.embed(["a"])
    llama, lms = srv.requests[0], srv.requests[-1]
    assert json.loads(llama.content)["model"] == "m-llama"
    assert "authorization" not in llama.headers
    assert json.loads(lms.content)["model"] == "m-lms"
    assert lms.headers["authorization"] == "Bearer k-lms"
    assert emb.active_backend == "lms"


@pytest.mark.parametrize(
    "resp",
    [
        httpx.Response(404, json={"error": "nope"}),
        httpx.Response(400, json={"error": {"message": "Model 'm-llama' not found"}}),
    ],
)
def test_model_missing_means_unavailable_not_an_error(resp):
    srv = Server(lambda r, i: resp if r.url.host == "llama" else None)
    emb = Embedder(backends_cfg(), transport=httpx.MockTransport(srv), sleep=lambda s: None)
    assert emb.embed(["a"]) == [vec_for("search_document: a")]
    assert srv.hosts() == ["llama", "lms"]  # not retried
    emb.embed(["b"])
    assert srv.hosts()[2:] == ["lms"]  # cooling down


def test_switch_is_logged(caplog):
    caplog.set_level("INFO", logger="coderag.embed")
    now = [0.0]
    dead = [True]
    srv = Server(lambda r, i: httpx.Response(503) if dead[0] and r.url.host == "llama" else None)
    emb = Embedder(
        backends_cfg(),
        transport=httpx.MockTransport(srv),
        clock=lambda: now[0],
        sleep=lambda s: None,
    )
    emb.embed(["a"])
    emb.embed(["b"])
    now[0], dead[0] = 100.0, False
    emb.embed(["c"])
    msgs = [
        r.getMessage()
        for r in caplog.records
        if "embedding via" in r.getMessage() or "switched" in r.getMessage()
    ]
    assert len(msgs) == 2 and "lms" in msgs[0] and "from lms to llama" in msgs[1]


def _probe_server(lms_vec):
    def handler(request, inputs):
        if request.url.host == "llama":
            return httpx.Response(500, text="boom")
        if inputs == ["search_query: probe"]:
            return httpx.Response(
                200, json={"data": [{"index": 0, "embedding": lms_vec, "object": "embedding"}]}
            )

    return Server(handler)


def test_fallback_with_matching_probe_is_used():
    ref = vec_for("search_query: probe")
    srv = _probe_server([x * 1.001 for x in ref])
    emb = Embedder(backends_cfg(), transport=httpx.MockTransport(srv), sleep=lambda s: None)
    emb.set_reference_probe(ref)
    assert emb.embed(["a"]) == [vec_for("search_document: a")]
    assert ["search_query: probe"] in srv.inputs


def test_fallback_with_other_model_is_refused(caplog):
    ref = vec_for("search_query: probe")
    srv = _probe_server([-ref[3], ref[2], -ref[1], ref[0]])
    emb = Embedder(backends_cfg(), transport=httpx.MockTransport(srv), sleep=lambda s: None)
    emb.set_reference_probe(ref)
    with pytest.raises(EmbedUnavailable, match="refused"):
        emb.embed(["a"])
    assert "refused for this index" in caplog.text
    lms = [json.loads(r.content)["input"] for r in srv.requests if r.url.host == "lms"]
    assert lms == [["search_query: probe"]]  # no real text went to that backend
    n = len(srv.requests)
    with pytest.raises(EmbedUnavailable):
        emb.embed(["a"])
    assert all(r.url.host == "llama" for r in srv.requests[n:])


def test_primary_is_never_probe_checked():
    srv = Server()
    emb = Embedder(backends_cfg(), transport=httpx.MockTransport(srv), sleep=lambda s: None)
    emb.set_reference_probe([1.0, 0.0, 0.0, 0.0])
    emb.embed(["a"])
    assert srv.hosts() == ["llama"]


def test_probe_keeps_its_vector():
    emb = make(Server())
    emb.probe()
    assert emb.probe_vector == vec_for("search_query: probe")
