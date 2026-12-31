from __future__ import annotations

from pathlib import Path

import pytest

from coderag.chunker import chunk_file

FIXTURES = Path(__file__).parent / "fixtures"


def symbols(name: str) -> dict[str, tuple[str, int, int]]:
    path = FIXTURES / name
    result = chunk_file(str(path), path.read_text())
    out: dict[str, tuple[str, int, int]] = {}
    for sym, idx in result.symbols:
        assert 0 <= idx < len(result.chunks)
        chunk = result.chunks[idx]
        assert chunk.start_line <= sym.start_line <= chunk.end_line
        assert sym.name in chunk.symbol.split()
        out.setdefault(sym.name, (sym.kind, sym.start_line, sym.end_line))
    return out


def test_python():
    s = symbols("sample.py")
    assert s["LIMIT"] == ("const", 7, 7)
    assert s["Item"] == ("class", 11, 20)  # decorator line included
    assert s["total"][0] == "method"
    assert s["Inventory"][0] == "class"
    assert s["helper"] == ("function", 36, 37)
    assert s["decorated"][0] == "function"
    assert s["big_report"][0] == "function" and s["big_report"][2] == 108
    assert "DEFAULT_NAME" in s


def test_rust():
    s = symbols("sample.rs")
    assert s["MAX_ITEMS"] == ("const", 3, 3)
    assert s["GREETING"][0] == "const"
    assert s["Table"][0] == "type"
    assert s["Counter"][0] in ("struct", "impl")
    assert s["Mode"][0] == "enum"
    assert s["Describe"][0] == "trait"
    assert s["bump"][0] == "method"
    assert s["free_function"] == ("function", 37, 39)
    assert s["inner"][0] == "module"
    assert s["nested"][0] == "function"


def test_rust_impl_symbols():
    path = FIXTURES / "sample.rs"
    result = chunk_file(str(path), path.read_text())
    impls = [(s.name, s.start_line, s.end_line) for s, _ in result.symbols if s.kind == "impl"]
    assert impls == [("Counter", 21, 29), ("Counter", 31, 35)]


def test_typescript_and_tsx():
    s = symbols("sample.ts")
    assert s["VERSION"][0] == "const"
    assert s["Shape"][0] == "interface"
    assert s["Id"][0] == "type"
    assert s["Color"][0] == "enum"
    assert s["Circle"][0] == "class"
    assert s["area"][0] == "method"
    assert s["load"][0] == "function"
    assert s["double"][0] == "function"  # arrow function bound to a const
    assert s["local"][0] == "function"
    t = symbols("sample.tsx")
    assert t["Header"][0] == "function" and t["App"][0] == "class" and t["render"][0] == "method"


def test_javascript():
    s = symbols("sample.js")
    assert s["readAll"][0] == "function"
    assert s["Reader"][0] == "class"
    assert s["run"][0] == "method"


def test_csharp():
    s = symbols("sample.cs")
    assert s["Demo"][0] == "module"
    assert s["IGreeter"][0] == "interface"
    assert s["Level"][0] == "enum"
    assert s["Point"][0] == "struct"
    assert s["Greeter"][0] in ("class", "method")
    assert s["Greet"][0] == "method"
    assert s["Count"][0] == "property"


def test_csharp_file_scoped_namespace():
    s = symbols("file_scoped.cs")
    assert s["Sprocket"] == ("class", 6, 11)
    assert s["Teeth"] == ("property", 8, 8)
    assert s["Turn"] == ("method", 10, 10)
    assert s["Gear"] == ("class", 13, 13)


def test_dart():
    s = symbols("sample.dart")
    assert s["Animal"][0] == "class"
    assert s["speak"] == ("method", 10, 12)
    assert s["Kind"][0] == "enum"
    assert s["Swimmer"][0] == "trait"
    assert s["swim"] == ("method", 18, 18)
    assert s["topLevel"] == ("function", 21, 23)  # signature plus its body
    assert s["add"] == ("function", 25, 25)
    assert s["limit"][0] == "const"


def test_kotlin():
    s = symbols("sample.kt")
    assert s["LIMIT"][0] == "const"
    assert s["Shape"][0] == "interface"
    assert s["Point"][0] == "class"
    assert s["Square"][0] == "class"
    assert s["scale"][0] == "method"
    assert s["Registry"][0] == "class"
    assert s["topLevel"][0] == "function"


def test_go():
    s = symbols("sample.go")
    assert s["Limit"][0] == "const"
    assert s["Point"][0] == "struct"
    assert s["Namer"][0] == "interface"
    assert s["ID"][0] == "type"
    assert s["Sum"][0] == "method"
    assert s["NewPoint"][0] == "function"
    assert s["main"][0] == "function"


def test_shell_and_lua():
    s = symbols("sample.sh")
    assert s["greet"][0] == "function" and s["cleanup"][0] == "function"
    assert s["NAME"][0] == "variable"
    lua = symbols("sample.lua")
    assert lua["helper"][0] == "function"
    assert lua["run"][0] == "function"
    assert lua["method"][0] == "method"
    assert lua["global_fn"][0] == "function"


def test_qml():
    s = symbols("sample.qml")
    assert s["Rectangle"][0] == "component"
    assert s["root"][0] == "id" and s["label"][0] == "id"
    assert s["area"][0] == "method"
    assert s["Text"][0] == "component"


def test_c_and_cpp():
    c = symbols("sample.c")
    assert c["MAX"][0] == "macro"
    assert c["point"][0] == "struct"
    assert c["color"][0] == "enum"
    assert c["myint"][0] == "type"
    assert c["add"][0] == "function" and c["main"][0] == "function"
    cpp = symbols("sample.cpp")
    assert cpp["demo"][0] == "module"
    assert cpp["Widget"][0] in ("class", "method")
    assert cpp["size"][0] == "method"
    assert cpp["Pair"][0] == "struct"
    assert cpp["helper"][0] == "function"
    assert cpp["Widget_free"][0] == "function"


@pytest.mark.parametrize("name", ["sample.md", "sample.toml", "sample.yaml", "sample.json"])
def test_text_files_have_no_symbols(name):
    path = FIXTURES / name
    assert chunk_file(str(path), path.read_text()).symbols == []


def test_symbol_chunk_index_picks_first_overlapping_window():
    path = FIXTURES / "sample.py"
    result = chunk_file(str(path), path.read_text(), min_chars=0)
    sym, idx = next((s, i) for s, i in result.symbols if s.name == "big_report")
    assert result.chunks[idx].start_line == sym.start_line
    # every window of the oversized function carries its name for FTS
    assert sum("big_report" in c.symbol.split() for c in result.chunks) >= 3
