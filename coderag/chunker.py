"""Split one file into chunks (and symbols) with a single tree-sitter parse. Pure: no I/O."""

from __future__ import annotations

import logging
import re
import threading
from bisect import bisect_right
from dataclasses import dataclass, field

import tree_sitter_language_pack as tslp
from tree_sitter import Parser

from coderag.langs import TEXT_LANGS, LangSpec, detect_language, spec_for
from coderag.store import ChunkIn, SymbolIn
from coderag.symbols import Item, extract_symbols, members, scan

MAX_CHARS = 1500
MIN_CHARS = 200  # tiny neighbours below this are merged
OVERLAP_LINES = 3
# Step 0 benchmark: minified bundles average thousands of chars per line and wreck embedding.
MAX_AVG_LINE = 200

_local = threading.local()
log = logging.getLogger(__name__)
_warned: set[str] = set()  # grammars already reported, across threads


@dataclass(slots=True)
class ChunkResult:
    lang: str | None = None
    chunks: list[ChunkIn] = field(default_factory=list)
    # (symbol, index into chunks of the chunk holding its first line)
    symbols: list[tuple[SymbolIn, int]] = field(default_factory=list)


@dataclass(slots=True)
class _Piece:
    start: int
    end: int
    kind: str
    parent: int
    owners: tuple[str, ...] = ()  # names defined by the (possibly split) definition
    symbol: str | None = None  # explicit symbol text for non-code pieces


def _parser(grammar: str) -> Parser | None:
    cache: dict[str, Parser | None] = _local.__dict__.setdefault("parsers", {})
    if grammar not in cache:
        try:
            cache[grammar] = Parser(tslp.get_language(grammar))
        except Exception as e:  # grammar missing and not downloadable: caller falls back to windows
            # Silent fallback hid a frozen-app grammar that never loaded; say so once per grammar.
            if grammar not in _warned:
                _warned.add(grammar)
                log.warning("grammar %r not loaded (%s: %s)", grammar, type(e).__name__, e)
            cache[grammar] = None
    return cache[grammar]


class _Lines:
    """The file's lines with prefix sums, so range lengths are O(1)."""

    def __init__(self, text: str) -> None:
        self.lines = text.split("\n")
        self.prefix = [0]
        for line in self.lines:
            self.prefix.append(self.prefix[-1] + len(line) + 1)

    def __len__(self) -> int:
        return len(self.lines)

    def size(self, start: int, end: int) -> int:
        return self.prefix[end] - self.prefix[start - 1] - 1

    def text(self, start: int, end: int) -> str:
        return "\n".join(self.lines[start - 1 : end])

    def trim(self, start: int, end: int) -> tuple[int, int] | None:
        while start <= end and not self.lines[start - 1].strip():
            start += 1
        while end >= start and not self.lines[end - 1].strip():
            end -= 1
        return (start, end) if start <= end else None


def _windows(lines: _Lines, start: int, end: int, max_chars: int) -> list[tuple[int, int, str]]:
    """Greedy line windows with OVERLAP_LINES overlap; long lines are cut into segments."""
    items: list[tuple[int, str]] = []
    for no in range(start, end + 1):
        line = lines.lines[no - 1]
        if len(line) <= max_chars:
            items.append((no, line))
        else:
            items.extend((no, line[i : i + max_chars]) for i in range(0, len(line), max_chars))
    out: list[tuple[int, int, str]] = []
    i = 0
    while i < len(items):
        size, j = 0, i
        while j < len(items):
            add = len(items[j][1]) + (1 if j > i else 0)
            if size + add > max_chars and j > i:
                break
            size += add
            j += 1
        parts: list[str] = []
        for k in range(i, j):
            if k > i:
                parts.append("" if items[k][0] == items[k - 1][0] else "\n")
            parts.append(items[k][1])
        text = "".join(parts)
        if text.strip():
            out.append((items[i][0], items[j - 1][0], text))
        if j >= len(items):
            break
        k = OVERLAP_LINES
        while k > 0 and (
            j - k <= i
            or sum(len(s) + 1 for _, s in items[j - k : j]) > max_chars // 3
            or sum(len(s) + 1 for _, s in items[j - k : j]) + len(items[j][1]) > max_chars
        ):
            k -= 1
        i = j - k
    return out


def _has_word(text: str) -> bool:
    return any(c.isalnum() for c in text)


class _Builder:
    def __init__(self, lines: _Lines, max_chars: int, min_chars: int) -> None:
        self.lines = lines
        self.max_chars = max_chars
        self.min_chars = min_chars
        self.pieces: list[_Piece] = []
        self._parents = 0

    def new_parent(self) -> int:
        self._parents += 1
        return self._parents

    def add(
        self,
        start: int,
        end: int,
        kind: str,
        parent: int,
        owners: tuple[str, ...] = (),
        symbol: str | None = None,
        require_word: bool = False,
    ) -> None:
        span = self.lines.trim(start, end)
        if span is None:
            return
        if require_word and not _has_word(self.lines.text(*span)):
            return
        self.pieces.append(_Piece(span[0], span[1], kind, parent, owners, symbol))

    def scope(
        self, spec: LangSpec, items: list[Item], lo: int, hi: int, gap_kind: str, parent: int
    ) -> None:
        cursor = lo
        for item in items:
            if not item.chunkable:
                continue  # consts, imports...: they stay in the surrounding run
            start = max(item.chunk_start, cursor)
            end = max(item.end_line, start)
            self.add(cursor, start - 1, gap_kind, parent, require_word=True)
            inner = members(spec, item)
            if inner and (
                item.node.type in spec.transparent or self.lines.size(start, end) > self.max_chars
            ):
                kind = "module" if item.node.type in spec.transparent else item.kind
                self.scope(spec, inner, start, end, kind, self.new_parent())
            else:
                owners = tuple(n for n, _, _ in item.names if n)
                self.add(start, end, item.kind, parent, owners)
            cursor = max(cursor, end + 1)
        self.add(cursor, hi, gap_kind, parent, require_word=True)

    def finish(self) -> list[_Piece]:
        merged: list[_Piece] = []
        for piece in self.pieces:
            prev = merged[-1] if merged else None
            if (
                prev is not None
                and prev.parent == piece.parent
                and self.lines.size(prev.start, prev.end) < self.min_chars
                and self.lines.size(piece.start, piece.end) < self.min_chars
                and self.lines.size(prev.start, piece.end) <= self.max_chars
            ):
                prev.kind = _merged_kind(prev, piece, self.lines)
                prev.owners += piece.owners
                prev.symbol = _join_symbols(prev.symbol, piece.symbol)
                prev.end = piece.end
            else:
                merged.append(piece)
        return merged


def _merged_kind(a: _Piece, b: _Piece, lines: _Lines) -> str:
    if a.kind == b.kind or b.kind == "module":
        return a.kind
    if a.kind == "module":
        return b.kind
    return a.kind if lines.size(a.start, a.end) >= lines.size(b.start, b.end) else b.kind


def _join_symbols(a: str | None, b: str | None) -> str | None:
    if a is None and b is None:
        return None
    return " ".join(dict.fromkeys(f"{a or ''} {b or ''}".split()))


_MD_HEADING = re.compile(r"^ {0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_TOML_TABLE = re.compile(r"^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(#.*)?$")
_YAML_KEY = re.compile(r"""^([^\s#:\-'"][^:]*|"[^"]*"|'[^']*'):(\s|$)""")
_JSON_KEY = re.compile(r'^([ \t]+)"((?:[^"\\]|\\.)*)"\s*:')


def _section_starts(lang: str, lines: list[str]) -> list[tuple[int, str]]:
    """(1-based line, symbol) where each top-level block starts."""
    starts: list[tuple[int, str]] = []
    if lang == "markdown":
        fence = ""
        for no, line in enumerate(lines, 1):
            marker = line.lstrip()[:3]
            if marker in ("```", "~~~"):
                fence = "" if fence == marker else (fence or marker)
            elif not fence and (m := _MD_HEADING.match(line)):
                starts.append((no, m.group(1)))
    elif lang == "toml":
        starts = [
            (no, m.group(1)) for no, ln in enumerate(lines, 1) if (m := _TOML_TABLE.match(ln))
        ]
    elif lang == "yaml":
        for no, line in enumerate(lines, 1):
            if line.startswith("---"):
                starts.append((no, ""))
            elif m := _YAML_KEY.match(line):
                starts.append((no, m.group(1).strip("\"'")))
    elif lang == "json":
        indent = None
        for no, line in enumerate(lines, 1):
            m = _JSON_KEY.match(line)
            if m and indent in (None, m.group(1)):
                indent = m.group(1)
                starts.append((no, m.group(2)))
    return starts


def _text_pieces(lang: str, b: _Builder) -> None:
    lines = b.lines
    starts = _section_starts(lang, lines.lines)
    n = len(lines)
    if not starts:
        b.add(1, n, "text" if lang == "markdown" else "window", 0)
        return
    if lang == "json" or starts[0][0] == 1:
        starts[0] = (1, starts[0][1])  # the opening brace belongs to the first key
    else:
        starts.insert(0, (1, ""))
    for idx, (start, symbol) in enumerate(starts):
        end = starts[idx + 1][0] - 1 if idx + 1 < len(starts) else n
        b.add(start, end, "text", 0, symbol=symbol, require_word=True)


def _code_pieces(spec: LangSpec, text: str, b: _Builder) -> list[SymbolIn] | None:
    parser = _parser(spec.grammar)
    if parser is None:
        return None
    tree = parser.parse(text.encode())
    items = scan(spec, tree.root_node.named_children, None)
    b.scope(spec, items, 1, len(b.lines), "module", 0)
    symbols = extract_symbols("", tree, spec.grammar)
    has_def = any(p.kind != "module" for p in b.pieces)
    if not has_def and len(text) > b.max_chars:
        b.pieces.clear()
        b.add(1, len(b.lines), "window", 0)
    return symbols


def _attribute(
    chunks: list[ChunkIn], owners: list[tuple[str, ...]], symbols: list[SymbolIn]
) -> list[tuple[SymbolIn, int]]:
    starts = [c.start_line for c in chunks]
    names: list[list[str]] = [list(o) for o in owners]
    out: list[tuple[SymbolIn, int]] = []
    for sym in symbols:
        hi = bisect_right(starts, sym.start_line)
        # windows overlap by a few lines, so look back past the nearest chunk
        hits = [i for i in range(max(hi - 8, 0), hi) if chunks[i].end_line >= sym.start_line]
        for i in hits:
            names[i].append(sym.name)
        out.append((sym, hits[0] if hits else max(hi - 1, 0)))
    for chunk, ns in zip(chunks, names, strict=True):
        if chunk.symbol == "":
            chunk.symbol = " ".join(dict.fromkeys(ns))
    return out


def chunk_file(
    path: str, text: str, max_chars: int = MAX_CHARS, min_chars: int = MIN_CHARS
) -> ChunkResult:
    """Chunks and symbols for one file; empty for blank, binary-looking or minified text."""
    lang = detect_language(path, text)
    result = ChunkResult(lang=lang)
    if not text.strip() or "\x00" in text:
        return result
    lines = _Lines(text)
    if len(text) / len(lines) > MAX_AVG_LINE:
        return result
    builder = _Builder(lines, max_chars, min_chars)
    symbols: list[SymbolIn] = []
    spec = spec_for(lang)
    if lang in TEXT_LANGS:
        _text_pieces(lang, builder)
    elif spec is not None and (found := _code_pieces(spec, text, builder)) is not None:
        symbols = found
    else:
        builder.add(1, len(lines), "window", 0)
    chunks: list[ChunkIn] = []
    owners: list[tuple[str, ...]] = []
    for piece in builder.finish():
        if lines.size(piece.start, piece.end) <= max_chars:
            parts = [(piece.start, piece.end, lines.text(piece.start, piece.end))]
        else:
            parts = _windows(lines, piece.start, piece.end, max_chars)
        for start, end, body in parts:
            chunks.append(ChunkIn(start, end, piece.kind, body, piece.symbol or ""))
            owners.append(piece.owners)
    # explicit symbols (non-code) are already set; code chunks get theirs by containment
    result.chunks = chunks
    result.symbols = _attribute(chunks, owners, symbols) if chunks else []
    return result
