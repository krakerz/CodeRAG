from __future__ import annotations

from pathlib import Path

import pytest

from coderag import chunker
from coderag.chunker import MAX_CHARS, chunk_file
from coderag.langs import detect_language

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).parent.parent


def run(name: str, **kw):
    path = FIXTURES / name
    return chunk_file(str(path), path.read_text(), **kw)


def covered(result) -> set[int]:
    lines: set[int] = set()
    for c in result.chunks:
        lines.update(range(c.start_line, c.end_line + 1))
    return lines


@pytest.mark.parametrize(
    ("name", "lang"),
    [
        ("sample.py", "python"),
        ("sample.rs", "rust"),
        ("sample.ts", "typescript"),
        ("sample.tsx", "tsx"),
        ("sample.cs", "csharp"),
        ("sample.qml", "qmljs"),
        ("a.mjs", "javascript"),
        ("a.zsh", "bash"),
        ("a.txt", "text"),
        ("CMakeLists.txt", "cmake"),
        ("a.unknownext", None),
    ],
)
def test_detect_language(name, lang):
    assert detect_language(name) == lang


def test_detect_language_shebang():
    assert detect_language("script", "#!/usr/bin/env bash\nls\n") == "bash"
    assert detect_language("script", "plain\n") is None


@pytest.mark.parametrize(
    "name",
    [
        "sample.py", "sample.rs", "sample.ts", "sample.tsx", "sample.js", "sample.cs",
        "sample.dart", "sample.kt", "sample.go", "sample.sh", "sample.lua", "sample.qml",
        "sample.c", "sample.cpp", "sample.md", "sample.toml", "sample.yaml", "sample.json",
    ],
)  # fmt: skip
def test_every_fixture_is_covered_within_limits(name):
    text = (FIXTURES / name).read_text()
    result = run(name)
    assert result.chunks
    for c in result.chunks:
        assert c.text.strip()
        assert len(c.text) <= MAX_CHARS
        assert 1 <= c.start_line <= c.end_line
    # every non-blank line is inside some chunk (nothing silently dropped except bare braces)
    lines = text.split("\n")
    got = covered(result)
    for no, line in enumerate(lines, 1):
        if any(ch.isalnum() for ch in line):
            assert no in got, f"{name}:{no} {line!r} not in any chunk"


def test_python_chunks_follow_definitions():
    result = run("sample.py", min_chars=0)
    by_symbol = {c.symbol.split()[0]: c for c in result.chunks if c.symbol}
    assert by_symbol["Item"].kind == "class"
    assert by_symbol["Inventory"].kind == "class"
    assert by_symbol["helper"].kind == "function"
    assert result.chunks[0].kind == "module"  # imports and constants
    assert "import os" in result.chunks[0].text
    # the decorator travels with its function
    assert "@staticmethod" in by_symbol["decorated"].text


def test_python_oversized_function_splits_with_overlap():
    result = run("sample.py", min_chars=0)
    big = [c for c in result.chunks if "big_report" in c.symbol.split()]
    assert len(big) >= 3
    assert {c.kind for c in big} == {"function"}
    for prev, cur in zip(big, big[1:], strict=False):
        assert cur.start_line <= prev.end_line  # overlap
        assert prev.end_line - cur.start_line + 1 <= 3
        assert cur.start_line > prev.start_line


def test_rust_chunks_and_oversized_function():
    result = run("sample.rs", min_chars=0)
    kinds = {c.symbol.split()[0]: c.kind for c in result.chunks if c.symbol}
    assert kinds["Describe"] == "trait"
    assert kinds["Counter"] in ("struct", "impl")
    assert kinds["free_function"] == "function"
    assert sum("big_function" in c.symbol.split() for c in result.chunks) >= 3
    impls = [c for c in result.chunks if c.kind == "impl"]
    assert len(impls) == 2
    assert all("new" in c.symbol or "describe" in c.symbol for c in impls)


def test_large_class_is_split_into_methods():
    body = "\n".join(
        f"    def method_{i}(self):\n        return {'x' * 60!r} + str({i})\n" for i in range(12)
    )
    text = f"class Big:\n    attr = 1\n\n{body}"
    result = chunk_file("big.py", text, max_chars=500, min_chars=0)
    kinds = [c.kind for c in result.chunks]
    assert kinds[0] == "class"  # header + fields only
    assert "def method_0" not in result.chunks[0].text
    assert kinds.count("method") >= 6
    assert all(len(c.text) <= 500 for c in result.chunks)
    methods = {s.name for s, _ in result.symbols if s.kind == "method"}
    assert methods == {f"method_{i}" for i in range(12)}


def test_tiny_chunks_merge_within_parent():
    text = "\n".join(f"def f{i}():\n    return {i}\n" for i in range(10))
    merged = chunk_file("m.py", text)
    split = chunk_file("m.py", text, min_chars=0)
    assert len(split.chunks) == 10
    assert len(merged.chunks) < 3
    assert set(merged.chunks[0].symbol.split()) >= {"f0", "f1"}


def test_markdown_headings_and_fences():
    result = run("sample.md", min_chars=0)
    assert [c.symbol for c in result.chunks] == ["", "Title", "Install", "Usage"]
    assert all(c.kind == "text" for c in result.chunks)
    install = result.chunks[2]
    assert "# not a heading" in install.text  # inside a fence


def test_config_files_split_by_blocks():
    toml = run("sample.toml", min_chars=0)
    assert [c.symbol for c in toml.chunks] == ["", "package", "dependencies"]
    yaml = run("sample.yaml", min_chars=0)
    assert [c.symbol for c in yaml.chunks] == ["name", "on", "jobs"]
    js = run("sample.json", min_chars=0)
    assert [c.symbol for c in js.chunks] == ["name", "scripts", "version"]
    assert js.chunks[0].start_line == 1


def test_window_fallback_for_unknown_language():
    text = "\n".join(f"line {i} " + "w" * 40 for i in range(200))
    result = chunk_file("notes.unknownext", text)
    assert result.lang is None
    assert len(result.chunks) > 3
    assert {c.kind for c in result.chunks} == {"window"}
    assert all(len(c.text) <= MAX_CHARS for c in result.chunks)
    for prev, cur in zip(result.chunks, result.chunks[1:], strict=False):
        assert prev.end_line - cur.start_line + 1 == 3  # fixed three-line overlap
    assert result.symbols == []


def test_code_without_definitions_that_is_large_falls_back_to_windows():
    text = "\n".join(f"x{i} = {i}" for i in range(400))
    result = chunk_file("consts.py", text)
    assert {c.kind for c in result.chunks} == {"window"}
    assert len(result.chunks) > 1


def test_small_code_without_definitions_is_one_module_chunk():
    result = chunk_file("c.py", "import os\nX = 1\n")
    assert [c.kind for c in result.chunks] == ["module"]


def test_single_huge_line_is_cut():
    text = "short\n" + "a" * 4000 + "\n" + "end\n" * 60
    result = chunk_file("blob.txt", text, max_chars=1000)
    assert result.chunks
    assert all(len(c.text) <= 1000 for c in result.chunks)
    assert "".join(c.text for c in result.chunks if "a" in c.text).count("a") >= 4000


def test_minified_file_is_skipped():
    text = "var a=1;" * 500 + "\n"
    assert chunk_file("app.min.js", text).chunks == []
    assert chunk_file("bundle.js", ("x" * 300 + "\n") * 5).chunks == []


@pytest.mark.parametrize("text", ["", "\n\n  \n", "\t"])
def test_empty_file(text):
    result = chunk_file("a.py", text)
    assert result.chunks == [] and result.symbols == []


def test_binary_looking_text_is_skipped():
    assert chunk_file("a.py", "def f():\x00\n    pass\n").chunks == []


def test_syntax_errors_still_yield_chunks():
    text = "def ok():\n    return 1\n\ndef broken(:\n    pass\n\nclass K:\n    def m(self): pass\n"
    result = chunk_file("e.py", text)
    assert result.chunks
    assert "ok" in {s.name for s, _ in result.symbols}


def test_crlf_line_endings():
    text = "def a():\r\n    return 1\r\n\r\ndef b():\r\n    return 2\r\n"
    result = chunk_file("w.py", text, min_chars=0)
    assert [c.symbol for c in result.chunks] == ["a", "b"]
    assert [(c.start_line, c.end_line) for c in result.chunks] == [(1, 2), (4, 5)]


def test_unicode_text_uses_char_lengths():
    text = "def f():\n    return '" + "é" * 100 + "'\n"
    result = chunk_file("u.py", text)
    assert result.chunks[0].text == text.rstrip("\n")


def test_comment_attaches_to_following_definition():
    text = "import os\n\n# explains f\n# more\ndef f():\n    return 1\n"
    result = chunk_file("c.py", text, min_chars=0)
    f = next(c for c in result.chunks if "f" in c.symbol.split())
    assert f.text.startswith("# explains f")
    assert f.start_line == 3


def test_rust_attribute_and_doc_comment_travel_with_item():
    text = "use a::b;\n\n/// Does it.\n#[inline]\npub fn go() {}\n"
    result = chunk_file("x.rs", text, min_chars=0)
    f = next(c for c in result.chunks if c.symbol == "go")
    assert f.text.startswith("/// Does it.")


@pytest.mark.skipif(not (ROOT / "coderag").is_dir(), reason="repo layout")
def test_repo_files_do_not_crash():
    seen = 0
    for pattern in ("*.py", "*.rs"):
        for path in list(ROOT.rglob(pattern)):
            if any(part in {".venv", "node_modules", "target", ".git"} for part in path.parts):
                continue
            result = chunk_file(str(path), path.read_text(errors="replace"))
            seen += 1
            for c in result.chunks:
                assert c.text.strip() and len(c.text) <= MAX_CHARS
            for _sym, idx in result.symbols:
                assert 0 <= idx < len(result.chunks)
    assert seen > 5


def test_unloadable_grammar_is_logged_once(monkeypatch, caplog):
    def boom(name):
        raise RuntimeError("no such grammar")

    monkeypatch.setattr(chunker.tslp, "get_language", boom)
    monkeypatch.setattr(chunker, "_warned", set())
    monkeypatch.setattr(chunker._local, "parsers", {}, raising=False)
    with caplog.at_level("WARNING", logger="coderag.chunker"):
        assert chunker._parser("nogram") is None
        chunker._local.parsers.clear()  # a second thread's cache: still one warning
        assert chunker._parser("nogram") is None
    msgs = [r.getMessage() for r in caplog.records if "nogram" in r.getMessage()]
    assert len(msgs) == 1 and "no such grammar" in msgs[0]
