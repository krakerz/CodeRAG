"""Search over the per-repo indexes: definitions, BM25, vectors and their RRF fusion.

Every query opens the index files read-only and closes them again: a `--fresh` rebuild
replaces the files, so no connection is kept across queries.
"""

from __future__ import annotations

import dataclasses
import fnmatch
import json
import logging
import re
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import sqlite_vec

from coderag._sqlite import sqlite3
from coderag.config import Config, backend_api_key
from coderag.embed import Embedder, EmbedError
from coderag.store import StoreError, list_index_files, read_index_meta, slugify

log = logging.getLogger(__name__)

MAX_PER_FILE = 3
MAX_PASSAGE_LINES = 40
RRF_K = 60
DEF_BONUS = 0.5  # share of a rank-1 RRF contribution given to a definition named in the question
TEST_PATH_FACTOR = 0.65
CHANGELOG_FACTOR = 0.55
SECONDARY_KIND_FACTOR = 0.85
# FTS5 bm25() column weights, in the order of chunks_fts(text, path, symbols).
BM25_WEIGHTS = (1.0, 3.0, 10.0)
LEXICAL_OVER_FETCH = 5  # candidates per repo per hit wanted: the per-file cap discards some
EMBED_QUERY_TIMEOUT_S = 15.0

_TEST_DIRS = frozenset(("test", "tests", "__tests__", "spec", "specs"))
_TEST_FILE_PATTERNS = (
    "test_*.py",
    "*_test.*",
    "*.test.*",
    "*.spec.*",
    "*tests.cs",
    "*test.cs",
    "*test.kt",
    "*test.java",
    "fake*.py",
    "conftest.py",
)
_TEST_QUERY_WORDS = frozenset(
    {
        "test",
        "tests",
        "testing",
        "spec",
        "specs",
        "mock",
        "mocks",
        "fixture",
        "fixtures",
        "pytest",
        "unittest",
        "conftest",
    }
)
_CHANGELOG_NAMES = frozenset(("changelog.md", "changelog", "history.md", "news.md", "changes.md"))
_CHANGELOG_QUERY_WORDS = frozenset(("changelog", "history", "changes"))
_SECONDARY_KINDS = frozenset(("impl", "extension", "field", "property"))

STOPWORDS = frozenset(
    (  # noqa: SIM905 - a word list reads better as one string
        "a an and are as at be been being but by can could did do does for from had has have how"
        " i if in into is it its me my not of on or our should so than that the their then there"
        " these they this those to was we were what when where which who why will with without"
        " would you your code file files function functions class classes method methods"
    ).split()
)

_IDENT_RE = re.compile(r"^[\w.:$]*\w[\w.:$]*$")
_TERM_RE = re.compile(r'"([^"]*)"|(\S+)')
_WORD_RE = re.compile(r"[^\W_]+")
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


class SearchError(RuntimeError):
    pass


@dataclass(slots=True)
class Hit:
    repo: str
    path: str  # repo-relative
    start_line: int  # of the returned passage
    end_line: int
    match_line: int  # absolute line of the best query match inside the passage
    kind: str
    symbol: str
    passage: str
    score: float  # higher is better; comparable only within one result list
    source: str  # "def" | "bm25" | "vec" | "hybrid"
    lang: str = ""


@dataclass(slots=True)
class SearchResult:
    hits: list[Hit]
    note: str = ""  # degraded fallback or skipped indexes, shown to the user
    degraded: bool = False


@dataclass(slots=True)
class IndexStatus:
    repo: str
    slug: str
    files: int
    chunks: int
    symbols: int
    vectors: int
    pending: int
    model: str
    dim: int
    last_indexed: str


@dataclass(slots=True)
class Status:
    data_dir: Path
    indexes: list[IndexStatus]
    embed_servers: list[tuple[str, str]]  # (backend label, state)


@dataclass(slots=True)
class _Index:
    slug: str
    repo: str
    db: sqlite3.Connection
    meta: dict[str, str]
    has_vec: bool
    vec_loaded: bool = False


@dataclass(slots=True)
class _Cand:
    ix: _Index
    chunk_id: int
    path: str
    score: float  # higher is better
    source: str
    raw: float = 0.0  # tie-break within equal scores (|bm25|)
    sym: tuple[str, str, int, int] | None = None  # (name, kind, start_line, end_line) of a def hit


@dataclass(slots=True)
class _Query:
    raw: str
    terms: list[str]  # quoted phrases and whitespace-separated terms, each with a word char
    ident: str | None  # the whole query when it is a single identifier-like token
    parts: list[str] = field(default_factory=list)  # camel/snake parts of the terms


def _int(value: str | None) -> int:
    try:
        return int(value or 0)
    except ValueError:
        return 0


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def _split_parts(term: str) -> list[str]:
    return [p.lower() for w in _WORD_RE.findall(term) for p in _CAMEL_RE.split(w) if p]


def _parse_query(raw: str) -> _Query:
    terms = []
    for m in _TERM_RE.finditer(raw):
        t = m.group(1) if m.group(1) is not None else m.group(2)
        if re.search(r"\w", t):
            terms.append(t)
    stripped = raw.strip()
    ident = stripped if _IDENT_RE.match(stripped) else None
    plain = {w for t in terms for w in _words(t)}
    parts = list(dict.fromkeys(p for t in terms for p in _split_parts(t)))
    if set(parts) == plain:
        parts = []
    return _Query(raw, terms, ident, parts)


def _quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _fts_match(terms: Sequence[str], op: str) -> str:
    """User text only ever reaches FTS5 inside double quotes (phrase syntax, no operators)."""
    return f" {op} ".join(_quote(t) for t in terms)


def _question_terms(question: str) -> list[str]:
    words = list(dict.fromkeys(_words(question)))
    kept = [w for w in words if w not in STOPWORDS and len(w) > 1]
    return (kept or words)[:16]


def _question_idents(question: str) -> list[str]:
    """Tokens that look like code names (snake_case, camelCase, qualified, or a capitalised
    word after the first); these are looked up in the symbol table."""
    out = []
    for i, tok in enumerate(re.findall(r"[\w.:$]+", question)):
        tok = tok.strip(".:")
        if len(tok) < 3 or not re.search(r"[^\W\d]", tok):
            continue
        looks_like_code = (
            "_" in tok
            or "." in tok
            or ":" in tok
            or re.search(r"[a-z0-9][A-Z]", tok)
            or (i > 0 and tok[0].isupper())
        )
        if looks_like_code and tok.lower() not in STOPWORDS:
            out.append(tok)
    return list(dict.fromkeys(out))


def _clamp(limit: int) -> int:
    return max(1, min(int(limit), 100))


def _pack(vec: Sequence[float]) -> bytes:
    return sqlite_vec.serialize_float32(list(vec))


def _open_index(path: Path) -> _Index:
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        meta = {r[0]: r[1] for r in db.execute("SELECT key, value FROM meta")}
        if "schema_version" not in meta:
            raise sqlite3.DatabaseError("not a CodeRAG index")
        has_vec = (
            db.execute("SELECT 1 FROM sqlite_master WHERE name = 'chunk_vec'").fetchone()
            is not None
        )
    except BaseException:
        db.close()
        raise
    repo = Path(meta["repo_path"]).name if meta.get("repo_path") else path.stem
    return _Index(slug=path.stem, repo=repo, db=db, meta=meta, has_vec=has_vec)


def _load_vec(ix: _Index) -> None:
    if ix.vec_loaded:
        return
    ix.db.enable_load_extension(True)
    sqlite_vec.load(ix.db)
    ix.db.enable_load_extension(False)
    ix.vec_loaded = True


@contextmanager
def open_indexes(data_dir: Path, repo: str | None = None) -> Iterator[list[_Index]]:
    """The readable indexes in `data_dir`, or just `repo`'s (a name or slug, any case)."""
    paths = sorted(data_dir.glob("*.sqlite")) if data_dir.is_dir() else []
    if repo is not None:
        try:
            want = slugify(repo)
        except StoreError as e:
            raise SearchError(str(e)) from e
        paths = [p for p in paths if p.stem == want]
        if not paths:
            raise SearchError(f"no index for repo {repo!r} in {data_dir}")
    with ExitStack() as stack:
        out = []
        for p in paths:
            try:
                ix = _open_index(p)
            except (sqlite3.Error, OSError, KeyError) as e:
                log.warning("skipping unreadable index %s: %s", p.name, e)
                continue
            stack.callback(ix.db.close)
            out.append(ix)
        yield out


def _select(cands: Sequence[_Cand], limit: int) -> list[_Cand]:
    """First `limit` candidates in order: no repeated chunk, at most MAX_PER_FILE per file."""
    seen: set[tuple[str, int]] = set()
    per_file: Counter[tuple[str, str]] = Counter()
    out = []
    for c in cands:
        ck, fk = (c.ix.slug, c.chunk_id), (c.ix.slug, c.path)
        if ck in seen or per_file[fk] >= MAX_PER_FILE:
            continue
        seen.add(ck)
        per_file[fk] += 1
        out.append(c)
        if len(out) == limit:
            break
    return out


def _merge_bm25(per_repo: Sequence[list[_Cand]]) -> list[_Cand]:
    """BM25 scores depend on each repo's own term statistics, so raw scores don't compare across
    repos. Each repo's scores are divided by its best one (top hit of every repo = 1.0) and ties
    go to the larger raw score: every repo's best hit surfaces before any repo's second."""
    for cands in per_repo:
        if not cands:
            continue
        best = max(c.raw for c in cands) or 1.0
        for c in cands:
            c.score = c.raw / best
    merged = [c for cands in per_repo for c in cands]
    merged.sort(key=lambda c: (-c.score, -c.raw, c.ix.repo, c.path, c.chunk_id))
    return merged


def _bm25(ix: _Index, match: str, n: int, source: str = "bm25") -> list[_Cand]:
    sql = (
        "SELECT c.id, f.path, bm25(chunks_fts, ?, ?, ?) AS s FROM chunks_fts"
        " JOIN chunks c ON c.id = chunks_fts.rowid JOIN files f ON f.id = c.file_id"
        " WHERE chunks_fts MATCH ? ORDER BY s LIMIT ?"
    )
    try:
        rows = ix.db.execute(sql, (*BM25_WEIGHTS, match, n)).fetchall()
    except sqlite3.OperationalError as e:
        log.warning("%s: FTS query failed: %s", ix.repo, e)
        return []
    return [_Cand(ix, r["id"], r["path"], 0.0, source, raw=abs(r["s"])) for r in rows]


def _is_test_path(path: str) -> bool:
    parts = path.replace("\\", "/").lower().split("/")
    if any(seg in _TEST_DIRS for seg in parts[:-1]):
        return True
    name = parts[-1]
    return any(fnmatch.fnmatchcase(name, pat) for pat in _TEST_FILE_PATTERNS)


def _query_wants_tests(query: str) -> bool:
    return bool(_TEST_QUERY_WORDS.intersection(_words(query)))


def _is_changelog_path(path: str) -> bool:
    name = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name in _CHANGELOG_NAMES


def _query_wants_changelog(query: str) -> bool:
    if "release notes" in query.lower():
        return True
    return bool(_CHANGELOG_QUERY_WORDS.intersection(_words(query)))


def _demote_test_cands(cands: list[_Cand]) -> list[_Cand]:
    for c in cands:
        if _is_test_path(c.path):
            c.score *= TEST_PATH_FACTOR
            c.raw *= TEST_PATH_FACTOR
    cands.sort(key=lambda c: (-c.score, -c.raw, c.ix.repo, c.path, c.chunk_id))
    return cands


def _bm25_all(ixs: Sequence[_Index], match: str, n: int) -> list[_Cand]:
    return _merge_bm25([_bm25(ix, match, n) for ix in ixs])


def _chunk_for(ix: _Index, file_id: int, line: int) -> int | None:
    row = ix.db.execute(
        "SELECT id FROM chunks WHERE file_id = ? AND start_line <= ? AND end_line >= ?"
        " ORDER BY end_line - start_line LIMIT 1",
        (file_id, line, line),
    ).fetchone()
    return row[0] if row else None


def _sym_cands(
    ix: _Index,
    where: str,
    arg: str,
    n: int,
    score: float,
    *,
    qualifier: str | None = None,
    demote_tests: bool = False,
) -> list[_Cand]:
    if qualifier is None and score <= 1.0:
        limit_sql = " LIMIT ?"
        params = (arg, max(n * 4, 100))
    else:
        # Qualified and exact-match tiers (score > 1.0) used to fetch every matching row:
        # cap them too, keeping the already-ordered-most-relevant-first rows.
        limit_sql = " LIMIT ?"
        params = (arg, max(n * 8, 200))
    rows = ix.db.execute(
        "SELECT s.name, s.kind, s.start_line, s.end_line, s.chunk_id, s.file_id,"
        " f.path, c.symbol, c.text FROM symbols s"
        " JOIN files f ON f.id = s.file_id"
        " LEFT JOIN chunks c ON c.id = s.chunk_id"
        f" WHERE {where}"
        " ORDER BY CASE WHEN lower(s.kind) IN ('impl', 'extension', 'field', 'property')"
        " THEN 1 ELSE 0 END, f.path, s.start_line" + limit_sql,
        params,
    ).fetchall()
    out = []
    for r in rows:
        chunk_id = r["chunk_id"] or _chunk_for(ix, r["file_id"], r["start_line"])
        if chunk_id is None:
            continue
        path = r["path"]
        if qualifier is not None:
            sym_text = r["symbol"] or ""
            body_text = r["text"] or ""
            if r["chunk_id"] is None:
                crow = ix.db.execute(
                    "SELECT symbol, text FROM chunks WHERE id = ?", (chunk_id,)
                ).fetchone()
                if crow is not None:
                    sym_text = crow["symbol"] or ""
                    body_text = crow["text"] or ""
            if (
                qualifier not in path.lower()
                and qualifier not in sym_text.lower()
                and qualifier not in body_text.lower()
            ):
                continue
        cand_score = score
        if r["kind"].lower() in _SECONDARY_KINDS:
            cand_score *= SECONDARY_KIND_FACTOR
        if demote_tests and _is_test_path(path):
            cand_score *= TEST_PATH_FACTOR
        sym = (r["name"], r["kind"], r["start_line"], r["end_line"])
        out.append(_Cand(ix, chunk_id, path, cand_score, "def", sym=sym))
    return out


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _def_tiers(name: str, *, prefix: bool) -> list[tuple[float, str, str, str | None]]:
    """(score, SQL condition, argument, qualifier) from most to least exact reading of `name`."""
    segments = [s for s in re.split(r"[.:]+", name) if s]
    last = segments[-1:]
    qual = segments[-2].lower() if len(segments) >= 2 else None
    tiers: list[tuple[float, str, str, str | None]] = [
        (4.0, "s.name = ?", name, None),
        (3.0, "lower(s.name) = lower(?)", name, None),
    ]
    if last and last[0] != name:
        tiers += [
            (2.0, "s.name = ?", last[0], qual),
            (1.5, "lower(s.name) = lower(?)", last[0], qual),
        ]
    if prefix and last:
        tiers.append(
            (1.0, "lower(s.name) LIKE lower(?) ESCAPE '\\'", _escape_like(last[0]) + "%", qual)
        )
    return tiers


def _definitions(
    ixs: Sequence[_Index],
    name: str,
    n: int,
    *,
    prefix: bool = False,
    demote_tests: bool = False,
) -> list[_Cand]:
    """Symbol-table hits, best reading first. Later tiers only run while fewer than `n` found."""
    found: list[_Cand] = []
    seen: set[tuple[str, int]] = set()
    for score, where, arg, qual in _def_tiers(name, prefix=prefix):
        for ix in ixs:
            for c in _sym_cands(
                ix, where, arg, n, score, qualifier=qual, demote_tests=demote_tests
            ):
                if (ix.slug, c.chunk_id) not in seen:
                    seen.add((ix.slug, c.chunk_id))
                    found.append(c)
        if len(found) >= n:
            break
    found.sort(key=lambda c: (-c.score, c.ix.repo, c.path, c.chunk_id))
    return found


def _find_line(lines: Sequence[str], tiers: Sequence[Sequence[str]]) -> int | None:
    """Index of the first line holding any term of the first tier that matches at all."""
    lowered = [ln.lower() for ln in lines]
    for terms in tiers:
        terms = [t for t in terms if t]
        for i, ln in enumerate(lowered):
            if any(t in ln for t in terms):
                return i
    return None


def _trim(lines: list[str], start: int, centre: int) -> tuple[list[str], int]:
    """At most MAX_PASSAGE_LINES lines of a chunk starting at line `start`, centred on `centre`."""
    if len(lines) <= MAX_PASSAGE_LINES:
        return lines, start
    lo = min(max(centre - start - MAX_PASSAGE_LINES // 2, 0), len(lines) - MAX_PASSAGE_LINES)
    return lines[lo : lo + MAX_PASSAGE_LINES], start + lo


def _materialize(c: _Cand, tiers: Sequence[Sequence[str]]) -> Hit | None:
    row = c.ix.db.execute(
        "SELECT c.file_id, c.start_line, c.end_line, c.kind, c.symbol, c.text, f.lang"
        " FROM chunks c JOIN files f ON f.id = c.file_id WHERE c.id = ?",
        (c.chunk_id,),
    ).fetchone()
    if row is None:
        return None
    lines = row["text"].split("\n")
    start = row["start_line"]
    if c.sym:
        name, kind, line, sym_end = c.sym
        if sym_end > row["end_line"] and len(lines) < MAX_PASSAGE_LINES:
            prev_end = row["end_line"]
            extra = c.ix.db.execute(
                "SELECT start_line, end_line, text FROM chunks"
                " WHERE file_id = ? AND start_line > ? AND start_line <= ?"
                " ORDER BY start_line",
                (row["file_id"], prev_end, sym_end),
            ).fetchall()
            for nxt in extra:
                if len(lines) >= MAX_PASSAGE_LINES:
                    break
                gap = nxt["start_line"] - prev_end - 1
                if gap > 0:
                    lines.extend([""] * gap)
                nxt_lines = nxt["text"].split("\n")
                if gap < 0:
                    nxt_lines = nxt_lines[-gap:]
                lines.extend(nxt_lines)
                prev_end = max(prev_end, nxt["end_line"])
            if len(lines) > MAX_PASSAGE_LINES:
                lines = lines[:MAX_PASSAGE_LINES]
        match_line = min(max(line, start), start + len(lines) - 1)
        symbol = name
    else:
        kind = row["kind"]
        symbol = " ".join(row["symbol"].split()[:3])
        idx = _find_line(lines, tiers)
        match_line = start + (idx or 0)
    shown, shown_start = _trim(lines, start, match_line)
    return Hit(
        repo=c.ix.repo,
        path=c.path,
        start_line=shown_start,
        end_line=shown_start + len(shown) - 1,
        match_line=match_line,
        kind=kind,
        symbol=symbol,
        passage="\n".join(shown),
        score=c.score,
        source=c.source,
        lang=row["lang"] or "",
    )


def _materialize_all(cands: Sequence[_Cand], tiers: Sequence[Sequence[str]]) -> list[Hit]:
    hits = (_materialize(c, tiers) for c in cands)
    return [h for h in hits if h is not None]


def _query_tiers(q: _Query) -> list[list[str]]:
    return [[t.lower() for t in q.terms], [w for t in q.terms for w in _words(t)], q.parts]


def _rrf(
    ranked: Sequence[Sequence[_Cand]],
    definitions: Sequence[_Cand] = (),
    *,
    demote_tests: bool = False,
    demote_changelog: bool = False,
) -> list[_Cand]:
    """Reciprocal rank fusion over rank lists. A chunk defining a symbol named in the question
    (`definitions`) gets a small fixed bonus, and joins the candidates if no list had it."""
    scores: dict[tuple[str, int], float] = {}
    keep: dict[tuple[str, int], _Cand] = {}
    for cands in ranked:
        for rank, c in enumerate(cands, start=1):
            key = (c.ix.slug, c.chunk_id)
            scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank)
            keep.setdefault(key, c)
    for c in definitions:
        key = (c.ix.slug, c.chunk_id)
        scores[key] = scores.get(key, 0.0) + DEF_BONUS / (RRF_K + 1)
        if key not in keep or not keep[key].sym:
            keep[key] = c
    out = []
    for key, c in keep.items():
        score = scores[key]
        if demote_tests and _is_test_path(c.path):
            score *= TEST_PATH_FACTOR
        if demote_changelog and _is_changelog_path(c.path):
            score *= CHANGELOG_FACTOR
        c.score, c.source = score, "hybrid"
        out.append(c)
    out.sort(key=lambda c: (-c.score, c.ix.repo, c.path, c.chunk_id))
    return out


def server_states(cfg: Config) -> list[tuple[str, str]]:
    """(label, state) per embed backend; the first one that is up is marked active."""
    out = []
    active_seen = False
    e = cfg.embed
    configured = e.resolved_backends(None) if e.urls else e.backends
    for raw in configured:
        b = e.resolve(raw, cfg.data_dir)
        if b is None:
            out.append((raw.name, "not started yet: run `coderag embed-server`"))
            continue
        key = backend_api_key(e, b)
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        try:
            r = httpx.get(b.url.rstrip("/") + "/models", headers=headers, timeout=3.0)
            if r.status_code in (401, 403):
                state = "auth failed (set the backend's api_key_env / env_file)"
            else:
                state = "up" if r.status_code < 400 else f"HTTP {r.status_code}"
        except httpx.HTTPError as err:
            state = f"unreachable ({type(err).__name__})"
        if state == "up" and not active_seen:
            state, active_seen = "up (active)", True
        out.append((b.url if b.name == b.url else f"{b.name} {b.url}", state))
    return out


class Searcher:
    """Queries over every index in `cfg.data_dir`. The embedder is only needed for the
    semantic and hybrid modes: pass one, or one is created on first use and closed by `close`."""

    def __init__(self, cfg: Config, embedder: Embedder | None = None) -> None:
        self.cfg = cfg
        self._embedder = embedder
        self._owned = False
        self._probe_set = False

    def close(self) -> None:
        if self._owned and self._embedder is not None:
            self._embedder.close()
        self._embedder, self._owned, self._probe_set = None, False, False

    def __enter__(self) -> Searcher:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _get_embedder(self) -> Embedder:
        if self._embedder is None:
            # Interactive path: a short timeout and no backoff sleeps, so a dead server fails fast.
            e = self.cfg.embed
            cfg = dataclasses.replace(e, timeout_s=min(e.timeout_s, EMBED_QUERY_TIMEOUT_S))
            self._embedder = Embedder(cfg, data_dir=self.cfg.data_dir, sleep=lambda _s: None)
            self._owned = True
        return self._embedder

    def _no_index_note(self, ixs: Sequence[_Index]) -> str:
        return "" if ixs else f"no indexes in {self.cfg.data_dir}"

    def search_lexical(self, query: str, repo: str | None = None, limit: int = 10) -> SearchResult:
        """Definition-first keyword search: symbol hits, then BM25."""
        limit = _clamp(limit)
        q = _parse_query(query)
        if not q.terms:
            return SearchResult([], "the query has no searchable terms")
        with open_indexes(self.cfg.data_dir, repo) as ixs:
            n = limit * LEXICAL_OVER_FETCH
            demote_tests = not _query_wants_tests(query)
            cands = _definitions(ixs, q.ident, n, demote_tests=demote_tests) if q.ident else []
            for op, terms in self._ladder(q):
                found = _bm25_all(ixs, _fts_match(terms, op), n)
                if found:
                    if demote_tests:
                        _demote_test_cands(found)
                    cands += found
                    break
            hits = _materialize_all(_select(cands, limit), _query_tiers(q))
            return SearchResult(hits, self._no_index_note(ixs))

    @staticmethod
    def _ladder(q: _Query) -> Iterator[tuple[str, list[str]]]:
        """AND of the terms, then OR, then OR of the camel/snake parts: each only when the
        previous one found nothing."""
        yield "AND", q.terms
        if len(q.terms) > 1:
            yield "OR", q.terms
        if q.parts:
            yield "OR", q.parts

    def find_definition(
        self, symbol: str, repo: str | None = None, limit: int = 10
    ) -> SearchResult:
        limit = _clamp(limit)
        symbol = symbol.strip()
        if not symbol or not re.search(r"\w", symbol):
            return SearchResult([], "the symbol has no searchable characters")
        with open_indexes(self.cfg.data_dir, repo) as ixs:
            cands = _definitions(
                ixs,
                symbol,
                limit * LEXICAL_OVER_FETCH,
                prefix=True,
                demote_tests=not _query_wants_tests(symbol),
            )
            hits = _materialize_all(_select(cands, limit), [])
            return SearchResult(hits, self._no_index_note(ixs))

    def _vec_cands(
        self, ixs: Sequence[_Index], vec: Sequence[float], model: str, k: int
    ) -> tuple[list[_Cand], list[str]]:
        """KNN candidates over every index built with this model, nearest first, plus the
        repos skipped because of a different model or dimension."""
        out: list[_Cand] = []
        skipped = []
        blob = _pack(vec)
        for ix in ixs:
            if not ix.has_vec:
                continue
            if ix.meta.get("embed_model") != model or _int(ix.meta.get("embed_dim")) != len(vec):
                skipped.append(ix.repo)
                log.warning(
                    "%s: vectors are %s/%s, query is %s/%d; skipped",
                    ix.repo,
                    ix.meta.get("embed_model"),
                    ix.meta.get("embed_dim"),
                    model,
                    len(vec),
                )
                continue
            try:
                _load_vec(ix)
                rows = ix.db.execute(
                    "SELECT v.rowid, v.distance, f.path FROM chunk_vec v"
                    " JOIN chunks c ON c.id = v.rowid JOIN files f ON f.id = c.file_id"
                    " WHERE v.embedding MATCH ? AND k = ? ORDER BY v.distance",
                    (blob, k),
                ).fetchall()
            except (sqlite3.Error, AttributeError) as e:
                log.warning("%s: vector search failed: %s", ix.repo, e)
                continue
            out += [_Cand(ix, r[0], r[2], 1.0 / (1.0 + r[1]), "vec", raw=r[1]) for r in rows]
        out.sort(key=lambda c: (c.raw, c.ix.repo, c.path, c.chunk_id))  # same model: comparable
        return out, skipped

    @staticmethod
    def _skipped_note(skipped: Sequence[str]) -> str:
        if not skipped:
            return ""
        return f"skipped {len(skipped)} index(es) built with another embedding model: " + ", ".join(
            skipped[:5]
        )

    def _reference_probe(self, model: str) -> list[float] | None:
        """The probe vector stored by the first index built with `model`, if any."""
        for info in list_index_files(self.cfg.data_dir):
            meta = read_index_meta(info.path)
            if meta.get("embed_model") == model and meta.get("probe_vector"):
                try:
                    return [float(x) for x in json.loads(meta["probe_vector"])]
                except (ValueError, TypeError):
                    continue
        return None

    def _embed_query(self, text: str) -> tuple[str, list[float]]:
        embedder = self._get_embedder()
        if not self._probe_set:
            embedder.set_reference_probe(self._reference_probe(embedder.cfg.model))
            self._probe_set = True
        (vec,) = embedder.embed([text], "query")
        return embedder.cfg.model, vec

    def search_semantic(
        self, question: str, repo: str | None = None, limit: int = 10
    ) -> SearchResult:
        limit = _clamp(limit)
        if not question.strip():
            return SearchResult([], "the question is empty")
        model, vec = self._embed_query(question)
        with open_indexes(self.cfg.data_dir, repo) as ixs:
            cands, skipped = self._vec_cands(ixs, vec, model, limit * LEXICAL_OVER_FETCH)
            tiers = [_question_terms(question)]
            hits = _materialize_all(_select(cands, limit), tiers)
            note = self._skipped_note(skipped)
            if ixs and not any(ix.has_vec for ix in ixs):
                note = "no index has vectors yet; run `coderag index` with the embed server up"
            return SearchResult(hits, note or self._no_index_note(ixs))

    def search_hybrid(
        self, question: str, repo: str | None = None, limit: int = 10
    ) -> SearchResult:
        """RRF of BM25 and vector ranks, plus a bonus for definitions named in the question.
        Without a reachable embedder it degrades to the keyword part and says so."""
        limit = _clamp(limit)
        terms = _question_terms(question)
        if not terms:
            return SearchResult([], "the question has no searchable terms")
        n = limit * LEXICAL_OVER_FETCH
        demote_tests = not _query_wants_tests(question)
        demote_changelog = not _query_wants_changelog(question)
        with open_indexes(self.cfg.data_dir, repo) as ixs:
            bm25 = _bm25_all(ixs, _fts_match(terms, "OR"), n)
            if demote_tests:
                _demote_test_cands(bm25)
            defs: list[_Cand] = []
            for ident in _question_idents(question):
                defs += _definitions(ixs, ident, 5, prefix=False, demote_tests=demote_tests)[:5]
            tiers = [terms]
            try:
                model, vec = self._embed_query(question)
            except (EmbedError, httpx.HTTPError, OSError) as e:
                log.warning("hybrid search without vectors: %s", e)
                cands = defs + bm25
                hits = _materialize_all(_select(cands, limit), tiers)
                note = f"embedder unavailable ({e}); keyword results only"
                return SearchResult(hits, note, degraded=True)
            vecs, skipped = self._vec_cands(ixs, vec, model, n)
            fused = _rrf(
                [bm25, vecs],
                defs,
                demote_tests=demote_tests,
                demote_changelog=demote_changelog,
            )
            hits = _materialize_all(_select(fused, limit), tiers)
            return SearchResult(hits, self._skipped_note(skipped) or self._no_index_note(ixs))

    def status(self) -> Status:
        out = []
        with open_indexes(self.cfg.data_dir) as ixs:
            for ix in ixs:
                m = ix.meta
                out.append(
                    IndexStatus(
                        repo=ix.repo,
                        slug=ix.slug,
                        files=_int(m.get("files")),
                        chunks=_int(m.get("chunks")),
                        symbols=_int(m.get("symbols")),
                        vectors=_int(m.get("vectors")),
                        pending=_int(m.get("pending")),
                        model=m.get("embed_model", ""),
                        dim=_int(m.get("embed_dim")),
                        last_indexed=m.get("last_indexed_at", ""),
                    )
                )
        return Status(self.cfg.data_dir, out, server_states(self.cfg))


def _fence(text: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def format_result(result: SearchResult, mode: str = "") -> str:
    """Compact text for agents and the terminal: one block per hit, a header line first."""
    n = len(result.hits)
    header = f"{n} hit{'s' if n != 1 else ''}"
    if mode:
        header += f" ({mode})"
    if result.note:
        header += f" [{'degraded: ' if result.degraded else ''}{result.note}]"
    blocks = [header]
    for h in result.hits:
        label = f"{h.kind} {h.symbol}".strip()
        loc = f"{h.repo}/{h.path}:{h.match_line}"
        if label:
            loc += f" [{label}]"
        loc += f" (lines {h.start_line}-{h.end_line})"
        fence = _fence(h.passage)
        blocks.append(f"{loc}\n{fence}{h.lang}\n{h.passage}\n{fence}")
    return "\n\n".join(blocks)


def format_status(status: Status) -> str:
    lines = [f"{len(status.indexes)} indexes in {status.data_dir}"]
    for s in status.indexes:
        model = f"{s.model}/{s.dim}" if s.dim else "no vectors"
        lines.append(
            f"{s.repo}: files {s.files}, chunks {s.chunks}, symbols {s.symbols},"
            f" vectors {s.vectors}, pending {s.pending}, {model}, indexed {s.last_indexed or '-'}"
        )
    lines += [f"embed server {url}: {state}" for url, state in status.embed_servers]
    return "\n".join(lines)
