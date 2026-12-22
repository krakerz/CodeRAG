# PyInstaller spec: onedir build of the `coderag` CLI (dist/coderag/coderag[.exe] + _internal/).
# Windows also gets a windowless coderag-svc.exe for the background services.
# Run through packaging/build.sh; needs the `build` dependency group.
import sys
import tomllib
from pathlib import Path

import sqlite_vec
import tree_sitter_language_pack as tslp
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

root = Path(SPECPATH).parent
version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]

# Bundle the tree-sitter grammars: the pack downloads them lazily, the app must not.
sys.path.insert(0, str(root))
from coderag.langs import SPECS  # noqa: E402

cache_root = root / "build" / "tslp-cache"
pack = tslp.pack_with_config(tslp.PackConfig(cache_dir=str(cache_root)))
pack.download(sorted({s.grammar for s in SPECS.values()}))
pack_dir = Path(pack.cache_dir()).parent  # <cache>/tree-sitter-language-pack/v<ver>
dest = f"tslp/tree-sitter-language-pack/{pack_dir.name}"

version_file = root / "build" / "VERSION"
version_file.parent.mkdir(exist_ok=True)
version_file.write_text(version + "\n")

datas = [
    (str(pack_dir / "libs"), f"{dest}/libs"),
    (str(pack_dir / "manifest.json"), dest),
    (str(version_file), "."),
]
datas += collect_data_files("certifi")
datas += copy_metadata("coderag")

a = Analysis(
    [str(root / "packaging" / "entry.py")],
    pathex=[str(root)],
    # sqlite_vec.load() dlopens vec0.so from the package directory; no hook collects it
    binaries=[(str(p), "sqlite_vec") for p in Path(sqlite_vec.__file__).parent.glob("vec0.*")],
    datas=datas,
    hiddenimports=collect_submodules("coderag")
    # mcp.cli needs typer, an optional extra the app doesn't use
    + collect_submodules("mcp", filter=lambda n: not n.startswith("mcp.cli")),
    runtime_hooks=[str(root / "packaging" / "rthook_tslp.py")],
    excludes=["tkinter", "pytest", "pip", "setuptools"],
)
pyz = PYZ(a.pure)
# Python's default Windows encoding is the ANSI code page; the CLI prints and reads UTF-8.
options = [("X utf8_mode=1", None, "OPTION")] if sys.platform == "win32" else []
exes = [EXE(pyz, a.scripts, options, exclude_binaries=True, name="coderag", console=True)]
if sys.platform == "win32":
    # Same code, no console: Task Scheduler starts it without a window (logs go to files).
    exes.append(EXE(pyz, a.scripts, options, exclude_binaries=True, name="coderag-svc", console=False))
coll = COLLECT(*exes, a.binaries, a.datas, name="coderag")
