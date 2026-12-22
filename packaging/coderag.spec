# PyInstaller spec: onedir build of the `coderag` CLI (dist/coderag/coderag[.exe] + _internal/).
# Windows also gets a windowless coderag-svc.exe for the background services.
# Run through packaging/build.sh; needs the `build` dependency group.
import shutil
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
wanted = sorted({s.grammar for s in SPECS.values()})
pack.download(wanted)
pack_dir = Path(pack.cache_dir()).parent  # <cache>/tree-sitter-language-pack/v<ver>
dest = f"tslp/tree-sitter-language-pack/{pack_dir.name}"


def _lib_file(grammar):
    # grammar_id: github.com/org/tree-sitter-python-orchard@sha or .../tree-sitter-typescript/tsx@sha
    name = tslp.language_source(grammar).grammar_id.split("@")[0].rsplit("/", 1)[-1]
    if not name.startswith("tree-sitter-"):
        name = f"tree-sitter-{name}"
    ext = {"linux": ".so", "darwin": ".dylib", "win32": ".dll"}[sys.platform]
    return f"{'' if sys.platform == 'win32' else 'lib'}{name.replace('-', '_')}{ext}"


wanted_files = {g: pack_dir / "libs" / _lib_file(g) for g in wanted}
if not all(p.exists() for p in wanted_files.values()):
    # download() skips grammars the registry already claims (seen on macOS: go, python, rust);
    # download_all() checks the files on disk instead.
    pack.download_all()
missing = sorted(g for g, p in wanted_files.items() if not p.exists())
if missing:
    raise SystemExit(f"tree-sitter grammars missing from {pack_dir / 'libs'}: {missing}")

version_file = root / "build" / "VERSION"
version_file.parent.mkdir(exist_ok=True)
version_file.write_text(version + "\n")

# Grammar libraries go in as binaries, not datas: PyInstaller reclassifies Mach-O/ELF/PE datas
# anyway, but stating it makes macOS process (rewrite, ad-hoc sign) them deliberately and keeps
# the build log honest. Same destination dir, so the pack's cache layout is unchanged.
# Only the wanted libs: after a download_all() the cache holds the whole pack (~430 grammars).
grammar_libs = [(str(p), f"{dest}/libs") for p in wanted_files.values()]
grammar_sums = [
    (str(s), f"{dest}/libs")
    for p in wanted_files.values()
    if (s := p.with_name(p.name + ".sha256")).exists()
]

datas = [
    *grammar_sums,
    (str(pack_dir / "manifest.json"), dest),
    (str(version_file), "."),
]
datas += collect_data_files("certifi")
datas += copy_metadata("coderag")

a = Analysis(
    [str(root / "packaging" / "entry.py")],
    pathex=[str(root)],
    # sqlite_vec.load() dlopens vec0.so from the package directory; no hook collects it
    binaries=[(str(p), "sqlite_vec") for p in Path(sqlite_vec.__file__).parent.glob("vec0.*")]
    + grammar_libs,
    datas=datas,
    hiddenimports=collect_submodules("coderag")
    # mcp.cli needs typer, an optional extra the app doesn't use
    + collect_submodules("mcp", filter=lambda n: not n.startswith("mcp.cli")),
    runtime_hooks=[str(root / "packaging" / "rthook_tslp.py")],
    excludes=["tkinter", "pytest", "pip", "setuptools"],
)
pyz = PYZ(a.pure)
# Python's default Windows encoding is the ANSI code page; the CLI prints and reads UTF-8.
options = [("X utf8", None, "OPTION")] if sys.platform == "win32" else []
exes = [EXE(pyz, a.scripts, options, exclude_binaries=True, name="coderag", console=True)]
if sys.platform == "win32":
    # Same code, no console: Task Scheduler starts it without a window (logs go to files).
    exes.append(EXE(pyz, a.scripts, options, exclude_binaries=True, name="coderag-svc", console=False))
coll = COLLECT(*exes, a.binaries, a.datas, name="coderag")

# On macOS PyInstaller rewrites each dylib's install name and re-signs it, so its SHA-256 no longer
# matches the .sha256 sidecar; the pack then deletes the lib and tries to download it again.
# Put the untouched bytes back (they depend only on libSystem and carry upstream's signature).
# Unlink first: a fresh inode, not an in-place rewrite of a signed file macOS may have cached.
bundled_libs = Path(DISTPATH) / "coderag" / "_internal" / dest / "libs"
for src in wanted_files.values():
    (bundled_libs / src.name).unlink()
    shutil.copy2(src, bundled_libs / src.name)
