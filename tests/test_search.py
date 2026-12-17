from __future__ import annotations

import dataclasses
import json
import shutil

import httpx
import pytest
from conftest import git_init, write

from coderag import search
from coderag.embed import Embedder, EmbedUnavailable
from coderag.indexer import index_repo
from coderag.search import (
    Searcher,
    SearchError,
    format_result,
    format_status,
    open_indexes,
)

AXES = ("alpha", "beta", "gamma")

CORE = '''\
def upsert_file(path):
    """store a file"""
    return path


class Store:
    def upsert_file(self, p):
        return upsert_file(p)
'''

NOTES = "# Notes\n\n" + "upsert_file upsert_file upsert_file upsert_file\n" * 6

MANY = "\n\n".join(f"def widget_{i}():\n    return 'widget {i} widget'\n" for i in range(6))

LONG = "def long_fn():\n" + "    a = 1\n" * 59 + "    needle_marker = 1\n" + "    a = 1\n" * 20

LIB = """\
def slugify(name):
    return name.lower()


class Embedder:
    pass
"""


class AxisServer:
    """Embeddings = occurrences of each axis word, so the nearest chunk is predictable."""

    def __init__(self) -> None:
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down", request=request)
        inputs = json.loads(request.content)["input"]
        data = [
            {"index": i, "embedding": [float(t.lower().count(w)) for w in AXES] + [0.1]}
            for i, t in enumerate(inputs)
        ]
        return httpx.Response(200, json={"data": data})


def make_embedder(cfg, server, model=None):
    ecfg = dataclasses.replace(cfg.embed, model=model) if model else cfg.embed
    return Embedder(ecfg, transport=httpx.MockTransport(server), sleep=lambda s: None)


def build(cfg, name, files, embedder=None):
    repo = git_init(cfg.projects_root / name)
    for rel, text in files.items():
        write(repo, rel, text)
    index_repo(cfg, repo, embed=embedder is not None, embedder=embedder)
    return repo


@pytest.fixture
def server():
    return AxisServer()


@pytest.fixture
def indexes(cfg, server):
    """AlphaApp and BetaLib embedded with the default model, Gamma with another model."""
    with make_embedder(cfg, server) as emb, make_embedder(cfg, server, "other-model") as other:
        build(
            cfg,
            "AlphaApp",
            {
                "core.py": CORE,
                "notes.md": NOTES,
                "many.py": MANY,
                "long.py": LONG,
                "sem/g.py": "def run():\n    return 'gamma'\n",
                "sem/h.py": "def go():\n    return 'handled handled handled handled'\n",
                "sem/a.py": "def one():\n    return 'alpha'\n",
            },
            emb,
        )
        build(cfg, "BetaLib", {"lib.py": LIB, "sem/b.py": "def two():\n    return 'beta'\n"}, emb)
        build(cfg, "GammaOther", {"x.py": "def gamma_thing():\n    return 'gamma'\n"}, other)
    return cfg


@pytest.fixture
def searcher(indexes, server):
    with make_embedder(indexes, server) as emb:
        yield Searcher(indexes, emb)


def paths(result):
    return [(h.repo, h.path) for h in result.hits]


def test_definition_ranks_above_bm25_hit_that_mentions_it_more(searcher):
    r = searcher.search_lexical("upsert_file")
    assert r.hits[0].source == "def"
    assert r.hits[0].path == "core.py"
    assert ("AlphaApp", "notes.md") in paths(r)
    sources = [h.source for h in r.hits]
    assert sources.index("bm25") > sources.index("def")
    assert all(s == "def" for s in sources[: sources.index("bm25")])


def test_qualified_name_matches_last_segment(searcher):
    r = searcher.search_lexical("Store.upsert_file")
    defs = [h for h in r.hits if h.source == "def"]
    assert defs and all(h.symbol == "upsert_file" for h in defs)
    assert not any(h.symbol == "Store" for h in defs)


def test_exact_definition_beats_case_insensitive(searcher):
    exact = searcher.find_definition("Embedder")
    assert exact.hits[0].symbol == "Embedder" and exact.hits[0].kind == "class"
    ci = searcher.find_definition("SLUGIFY")
    assert [h.symbol for h in ci.hits] == ["slugify"]


def test_find_definition_prefix_and_no_usages(searcher):
    r = searcher.find_definition("upsert")
    assert {h.symbol for h in r.hits} == {"upsert_file"}
    # `widget` is only used inside strings, never defined: prefix hits are the widget_N defs
    assert all(h.symbol.startswith("widget_") for h in searcher.find_definition("widget").hits)
    assert searcher.find_definition("needle_marker").hits == []


def test_ci_fallback_in_lexical(searcher):
    r = searcher.search_lexical("store")
    assert r.hits[0].source == "def" and r.hits[0].symbol == "Store"


def test_phrase_query(searcher):
    r = searcher.search_lexical('"store a file"')
    assert [h.path for h in r.hits] == ["core.py"]
    assert searcher.search_lexical('"file a store"').hits == []


@pytest.mark.parametrize(
    "q",
    ['"', '""', "*", "-", "AND", "OR", "NOT", "a:b", "(", ")", "foo AND", '"unbalanced',
     "NEAR(a b)", "'", "^x", "x*", '"" ""', "\\", "col:text", "{a b}", "a OR", "- -x"],
)  # fmt: skip
def test_fts_injection_strings_do_not_raise(searcher, q):
    searcher.search_lexical(q)
    searcher.search_hybrid(q)
    searcher.find_definition(q)


def test_and_falls_back_to_or(searcher):
    r = searcher.search_lexical("upsert nonexistentword")
    assert ("AlphaApp", "core.py") in paths(r)
    assert searcher.search_lexical("nonexistent1 nonexistent2").hits == []


def test_and_is_preferred_when_it_matches(searcher):
    r = searcher.search_lexical("store file")
    assert [h.path for h in r.hits if h.source == "bm25"][0] == "core.py"


def test_camel_case_split_is_last_resort(searcher):
    r = searcher.search_lexical("upsertFile")
    assert ("AlphaApp", "core.py") in paths(r)


def test_per_file_cap(searcher):
    r = searcher.search_lexical("widget", limit=20)
    per_file = [h.path for h in r.hits].count("many.py")
    assert 1 <= per_file <= search.MAX_PER_FILE
    assert len({(h.repo, h.path, h.start_line) for h in r.hits}) == len(r.hits)


def test_repo_filter_by_name_and_slug(searcher):
    for name in ("BetaLib", "betalib", "BETALIB"):
        r = searcher.search_lexical("slugify", repo=name)
        assert r.hits and {h.repo for h in r.hits} == {"BetaLib"}
    assert {h.repo for h in searcher.search_lexical("upsert_file").hits} == {"AlphaApp"}
    with pytest.raises(SearchError, match="no index for repo"):
        searcher.search_lexical("slugify", repo="nope")


def test_unreadable_index_is_skipped(indexes, caplog):
    (indexes.data_dir / "junk.sqlite").write_text("not a database")
    with open_indexes(indexes.data_dir) as ixs:
        assert sorted(ix.repo for ix in ixs) == ["AlphaApp", "BetaLib", "GammaOther"]
    assert "junk.sqlite" in caplog.text


def test_missing_data_dir_gives_a_note(cfg):
    r = Searcher(cfg).search_lexical("x")
    assert r.hits == [] and "no indexes" in r.note


def test_match_line_and_passage_trimming(searcher):
    r = searcher.search_lexical("needle_marker")
    (h,) = r.hits
    lines = h.passage.splitlines()
    assert len(lines) <= search.MAX_PASSAGE_LINES
    assert h.start_line <= h.match_line <= h.end_line
    assert "needle_marker" in lines[h.match_line - h.start_line]
    assert h.match_line == 61  # def line + 59 filler lines, then the marker
    assert h.end_line - h.start_line + 1 == len(lines)


def test_def_match_line_is_the_symbol_line(searcher):
    r = searcher.find_definition("Embedder", repo="BetaLib")
    (h,) = r.hits
    assert h.match_line == 5 and h.passage.splitlines()[h.match_line - h.start_line].startswith(
        "class Embedder"
    )


def test_definition_found_among_many_namesakes(cfg, server):
    files = {f"namesake_{i:03d}.py": f"def run():\n    return {i}\n" for i in range(300)}
    files["target.py"] = "def unique_target_symbol():\n    return 'target'\n"
    build(cfg, "ManyNamesakes", files)
    with Searcher(cfg) as s:
        r = s.find_definition("unique_target_symbol", repo="ManyNamesakes")
    assert [h.symbol for h in r.hits] == ["unique_target_symbol"]


def test_trim_centres_on_the_match():
    lines = [f"l{i}" for i in range(100)]
    shown, start = search._trim(lines, 10, 60)
    assert len(shown) == search.MAX_PASSAGE_LINES
    assert start == 40 and shown[20] == "l50"  # line 60 is index 50 of the chunk, mid-passage
    assert search._trim(lines, 1, 1)[1] == 1  # clamped at the top
    assert search._trim(lines, 1, 100)[1] == 61  # and at the bottom
    assert search._trim(lines[:5], 7, 8) == (lines[:5], 7)


def test_semantic_returns_nearest(searcher):
    r = searcher.search_semantic("gamma", repo="AlphaApp", limit=3)
    assert r.hits[0].path == "sem/g.py" and r.hits[0].source == "vec"
    assert r.hits[0].score >= r.hits[1].score


def test_semantic_merges_repos_and_skips_other_model(searcher):
    r = searcher.search_semantic("beta", limit=3)
    assert r.hits[0].path == "sem/b.py" and r.hits[0].repo == "BetaLib"
    assert "GammaOther" not in {h.repo for h in r.hits}
    assert "skipped 1 index" in r.note and "GammaOther" in r.note


def test_semantic_with_no_vectors(cfg, server):
    build(cfg, "Plain", {"a.py": "def f():\n    pass\n"})
    with make_embedder(cfg, server) as emb:
        r = Searcher(cfg, emb).search_semantic("anything")
    assert r.hits == [] and "no index has vectors" in r.note


def test_semantic_raises_when_embedder_is_down(searcher, server):
    server.down = True
    with pytest.raises(EmbedUnavailable):
        searcher.search_semantic("gamma")


def test_hybrid_rrf_prefers_chunks_in_both_lists(searcher):
    r = searcher.search_hybrid("where is gamma handled", repo="AlphaApp", limit=5)
    assert r.hits[0].path == "sem/g.py" and not r.degraded
    assert all(h.source == "hybrid" for h in r.hits)
    got = [h.path for h in r.hits]
    assert "sem/h.py" in got  # keyword-only hit still fused in
    scores = [h.score for h in r.hits]
    assert scores == sorted(scores, reverse=True)


def test_hybrid_def_bonus_for_identifier_in_question(searcher):
    r = searcher.search_hybrid("what does upsert_file do", repo="AlphaApp")
    assert r.hits[0].path == "core.py"
    assert any(h.symbol == "upsert_file" for h in r.hits)


def test_hybrid_degrades_without_embedder(searcher, server):
    server.down = True
    r = searcher.search_hybrid("where is gamma handled", repo="AlphaApp")
    assert r.degraded and "embedder unavailable" in r.note
    assert r.hits and all(h.source in ("bm25", "def") for h in r.hits)
    assert "degraded" in format_result(r, "hybrid").splitlines()[0]


def test_hybrid_keyword_only_for_index_without_vectors(cfg, server):
    build(cfg, "Plain", {"a.py": "def gamma_handler():\n    return 1\n"})
    with make_embedder(cfg, server) as emb:
        r = Searcher(cfg, emb).search_hybrid("gamma handler")
    assert [h.path for h in r.hits] == ["a.py"] and not r.degraded


def test_embedder_is_created_lazily_and_closed(cfg, monkeypatch):
    build(cfg, "Plain", {"a.py": "def gamma_handler():\n    return 1\n"})
    cfg.embed.urls = ["http://127.0.0.1:9/v1"]
    with Searcher(cfg) as s:
        assert s._embedder is None
        s.search_lexical("gamma_handler")
        assert s._embedder is None  # keyword modes never need it
        r = s.search_hybrid("gamma handler")
        assert r.degraded and s._embedder is not None
        emb = s._embedder
    assert s._embedder is None and emb._client.is_closed


def test_index_replaced_between_queries_is_seen(indexes, searcher):
    assert searcher.search_lexical("slugify").hits
    (indexes.data_dir / "betalib.sqlite").unlink()
    for suffix in ("-wal", "-shm"):
        (indexes.data_dir / f"betalib.sqlite{suffix}").unlink(missing_ok=True)
    assert searcher.search_lexical("slugify").hits == []


def test_status(searcher):
    s = searcher.status()
    by = {i.repo: i for i in s.indexes}
    assert set(by) == {"AlphaApp", "BetaLib", "GammaOther"}
    assert by["BetaLib"].files == 2 and by["BetaLib"].vectors == by["BetaLib"].chunks
    assert by["BetaLib"].pending == 0 and by["BetaLib"].dim == 4
    assert by["GammaOther"].model == "other-model"
    assert s.embed_servers and s.embed_servers[0][0] == "http://embed.test/v1"
    assert "BetaLib: files 2" in format_status(s)


def test_format_result_shape(searcher):
    text = format_result(searcher.find_definition("slugify"), "def")
    head, block = text.split("\n\n", 1)
    assert head == "1 hit (def)"
    first = block.splitlines()[0]
    assert first == "BetaLib/lib.py:1 [function slugify] (lines 1-6)"
    assert block.splitlines()[1] == "```python"
    assert block.endswith("```")
    assert format_result(search.SearchResult([])) == "0 hits"


def test_format_uses_longer_fence_for_backticks():
    h = search.Hit("r", "a.md", 1, 3, 1, "text", "", "```sh\nls\n```", 1.0, "bm25", "markdown")
    out = format_result(search.SearchResult([h]))
    assert "````markdown\n```sh" in out and out.endswith("````")


def test_search_does_not_touch_the_index_files(indexes, searcher):
    before = {p.name: p.stat().st_mtime_ns for p in indexes.data_dir.glob("*.sqlite")}
    searcher.search_lexical("slugify")
    searcher.search_hybrid("slugify please")
    after = {p.name: p.stat().st_mtime_ns for p in indexes.data_dir.glob("*.sqlite")}
    assert before == after
    shutil.rmtree(indexes.data_dir)  # open connections are closed per query: nothing to leak


def test_server_states_reports_auth_failure(monkeypatch, tmp_path):
    import httpx

    from coderag.config import Config
    from coderag.ports import write_port
    from coderag.search import server_states

    codes = iter([401, 200, 503])

    def fake_get(url, **kw):
        return httpx.Response(next(codes), request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    write_port(tmp_path, 23456)
    states = [s for _, s in server_states(Config(data_dir=tmp_path))]
    assert states[0].startswith("auth failed")
    assert states[1] == "up (active)"
    assert states[2] == "HTTP 503"


def test_test_path_helpers():
    for p in (
        "tests/test_auth.py",
        "src/foo/test/helper.py",
        "pkg/__tests__/Button.test.tsx",
        "spec/user_spec.rb",
        "src/auth_test.go",
        "Tests/FooTests.cs",
        "src/BarTest.kt",
        "src/BazTest.java",
        "fake_store.py",
        "conftest.py",
    ):
        assert search._is_test_path(p), p
    for p in ("src/auth.py", "src/testing_utils.py", "contest.py", "src/protest.rs"):
        assert not search._is_test_path(p), p

    assert search._query_wants_tests("how do pytest fixtures work")
    assert search._query_wants_tests("mock auth")
    assert not search._query_wants_tests("how does auth work")


def test_test_path_demotion_lexical_def_and_hybrid(cfg, server):
    with make_embedder(cfg, server) as emb:
        build(
            cfg,
            "Demo",
            {
                "tests/test_alpha.py": (
                    "def render_widget():\n    return 'alpha'\n"
                    "def test_only_helper():\n    return 'only_in_tests'\n"
                ),
                "src/z_widget.py": "def render_widget():\n    return 'alpha beta beta beta'\n",
            },
            emb,
        )
        s = Searcher(cfg, emb)
        # Definition + lexical: impl beats test for general query
        lex = s.search_lexical("render_widget")
        assert lex.hits[0].path == "src/z_widget.py"
        defn = s.find_definition("render_widget")
        assert defn.hits[0].path == "src/z_widget.py"

        # Hybrid: impl beats test even when test ranks #1 in both vecs and bm25
        hyb = s.search_hybrid("alpha")
        assert hyb.hits[0].path == "src/z_widget.py"

        # When query asks for tests, test file is NOT demoted
        hyb_test = s.search_hybrid("test alpha")
        assert hyb_test.hits[0].path == "tests/test_alpha.py"

        # Query that only matches test files still returns test files at #1
        only = s.search_lexical("only_in_tests")
        assert [h.path for h in only.hits] == ["tests/test_alpha.py"]


def test_changelog_demotion_in_hybrid(cfg, server):
    assert search._is_changelog_path("CHANGELOG.md")
    assert search._is_changelog_path("docs/History.md")
    assert not search._is_changelog_path("README.md")
    assert search._query_wants_changelog("show release notes for v2")
    assert search._query_wants_changelog("changelog alpha")
    assert not search._query_wants_changelog("how does alpha work")

    with make_embedder(cfg, server) as emb:
        build(
            cfg,
            "Demo",
            {
                "CHANGELOG.md": "# Changelog\n\n" + "alpha gamma alpha gamma\n" * 8,
                "src/engine.py": "def run():\n    return 'alpha gamma'\n",
            },
            emb,
        )
        s = Searcher(cfg, emb)
        hyb = s.search_hybrid("alpha gamma")
        assert hyb.hits[0].path == "src/engine.py"

        hyb_cl = s.search_hybrid("changelog alpha gamma")
        assert hyb_cl.hits[0].path == "CHANGELOG.md"


def test_qualified_symbol_filters_unrelated_bare_members(cfg):
    build(
        cfg,
        "RustApp",
        {
            "src/config.rs": "pub fn load() -> i32 {\n    1\n}\n",
            "src/tokens.rs": "pub fn load() -> i32 {\n    2\n}\n",
            "src/auth.rs": "pub fn set() -> i32 {\n    3\n}\n",
            "src/dnd.rs": "pub fn set() -> i32 {\n    4\n}\n",
        },
    )
    s = Searcher(cfg)
    r_tok = s.find_definition("tokens::load")
    assert [h.path for h in r_tok.hits] == ["src/tokens.rs"]
    r_lex = s.search_lexical("tokens::load")
    defs = [h for h in r_lex.hits if h.source == "def"]
    assert [h.path for h in defs] == ["src/tokens.rs"]

    r_dnd = s.find_definition("dnd::set")
    assert [h.path for h in r_dnd.hits] == ["src/dnd.rs"]

    # Prefix fallback with qualifier
    r_pref = s.find_definition("tokens::lo")
    assert [h.path for h in r_pref.hits] == ["src/tokens.rs"]


def test_primary_definition_kind_beats_impl_in_earlier_file(cfg):
    build(
        cfg,
        "ClientApp",
        {
            "src/emby/auth.rs": "impl EmbyClient {\n    fn auth(&self) {}\n}\n",
            "src/emby/browse.rs": "impl EmbyClient {\n    fn browse(&self) {}\n}\n",
            "src/emby/library.rs": "impl EmbyClient {\n    fn lib(&self) {}\n}\n",
            "src/emby/mod.rs": "pub struct EmbyClient {\n    pub url: String,\n}\n",
        },
    )
    s = Searcher(cfg)
    defn = s.find_definition("EmbyClient")
    assert defn.hits[0].path == "src/emby/mod.rs"
    assert defn.hits[0].kind == "struct"

    lex = s.search_lexical("EmbyClient")
    assert lex.hits[0].path == "src/emby/mod.rs"
    assert lex.hits[0].kind == "struct"


def test_large_class_definition_stitches_subsequent_chunks(cfg):
    # Generate a class large enough that chunker.py splits header + method chunks (>1500 chars)
    methods = "\n\n".join(
        f"    def method_{i}(self, x):\n"
        f'        """Method {i} does work on x with a long docstring padding."""\n'
        f"        val_{i} = x + {i} * 12345\n"
        f"        return val_{i}"
        for i in range(18)
    )
    src = f'class BigSearcher:\n    """Top-level searcher."""\n\n{methods}\n'
    build(cfg, "BigRepo", {"big.py": src})
    s = Searcher(cfg)
    r = s.find_definition("BigSearcher")
    (h,) = r.hits
    lines = h.passage.splitlines()
    assert len(lines) == search.MAX_PASSAGE_LINES
    assert h.start_line == 1
    assert h.end_line == search.MAX_PASSAGE_LINES
    assert "class BigSearcher:" in lines[0]
    assert "def method_0" in h.passage
    assert "def method_5" in h.passage
