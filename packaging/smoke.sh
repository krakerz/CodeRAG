#!/usr/bin/env bash
# Smoke test of a built coderag: help, status, index (keyword only), search, MCP over stdio.
# Runs offline in a throwaway HOME: a grammar download or any network use would fail it.
# Usage: packaging/smoke.sh [path/to/coderag]   (default: dist/coderag/coderag[.exe])
# Also runs under Git Bash on Windows (PYTHON="uv run python" if python3 isn't there).
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
default_bin="$here/../dist/coderag/coderag"
[ -f "$default_bin.exe" ] && default_bin="$default_bin.exe"
bin=$(realpath "${1:-$default_bin}")
[ -x "$bin" ] || { echo "smoke: $bin is not executable" >&2; exit 1; }

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/home" "$tmp/projects"
# Windows paths in the TOML below need drive-letter form; a no-op elsewhere.
p() { if command -v cygpath >/dev/null; then cygpath -m "$1"; else printf %s "$1"; fi; }
export HOME="$tmp/home"
# Windows ignores HOME
USERPROFILE=$(p "$tmp/home")
APPDATA="$USERPROFILE/AppData/Roaming"
LOCALAPPDATA="$USERPROFILE/AppData/Local"
CODERAG_CONFIG=$(p "$tmp/config.toml")
export USERPROFILE APPDATA LOCALAPPDATA CODERAG_CONFIG
unset TREE_SITTER_LANGUAGE_PACK_CACHE_DIR XDG_CACHE_HOME XDG_DATA_HOME
# Nothing may reach the network: every proxy points at a closed port.
export HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 ALL_PROXY=http://127.0.0.1:9
export http_proxy=$HTTP_PROXY https_proxy=$HTTPS_PROXY all_proxy=$ALL_PROXY
cat >"$tmp/config.toml" <<EOF
projects_root = "$(p "$tmp/projects")"
data_dir = "$(p "$tmp/data")"
ignore_file = "$(p "$tmp/projects")/.coderagignore"
EOF

step() { printf '== %s\n' "$*"; }
fail() { echo "smoke FAILED: $*" >&2; exit 1; }

repo="$tmp/projects/demo"
git init -q -b main "$repo"
cat >"$repo/app.py" <<'EOF'
def frobnicate_widget(x):
    return x + 1


class WidgetFactory:
    def build(self):
        return frobnicate_widget(1)
EOF
cat >"$repo/lib.rs" <<'EOF'
pub fn rusty_gadget() -> u32 {
    42
}
EOF
cat >"$repo/main.go" <<'EOF'
package main

func GoSprocket() int { return 7 }
EOF

step "--help"
out=$("$bin" --help)
grep -q "coderag" <<<"$out" || fail "--help"

step "--version"
out=$("$bin" --version)
grep -Eq '[0-9]+\.[0-9]+\.[0-9]+' <<<"$out" || fail "--version"

step "status (no indexes)"
out=$("$bin" status)
grep -q "no indexes" <<<"$out" || fail "status"

step "bundled grammars match their checksums (the pack deletes a lib that doesn't)"
set -- "$(dirname "$bin")"/_internal/tslp/tree-sitter-language-pack/*/libs
libdir=$1
[ -d "$libdir" ] || fail "no bundled grammar dir"
if command -v sha256sum >/dev/null; then sha() { sha256sum "$1" | cut -d' ' -f1; }; else sha() { shasum -a 256 "$1" | cut -d' ' -f1; }; fi
nlibs=0
for sum in "$libdir"/*.sha256; do
  lib=${sum%.sha256}
  [ -f "$lib" ] || fail "sidecar without lib: $sum"
  [ "$(sha "$lib")" = "$(tr -d '[:space:]' <"$sum")" ] || fail "checksum mismatch: $(basename "$lib")"
  nlibs=$((nlibs + 1))
done
[ "$nlibs" -ge 14 ] || fail "expected 14 bundled grammars, found $nlibs"
echo "$nlibs grammars verified"

step "index --no-embed"
out=$("$bin" index demo --no-embed 2>"$tmp/index.err") || { cat "$tmp/index.err" >&2; fail "index"; }
echo "$out"
grep -q "demo: 3 files" <<<"$out" || fail "index summary"

step "status (symbols come from tree-sitter, so a missing grammar shows here)"
out=$("$bin" status)
grep -q "demo" <<<"$out" || fail "status after index"
plain_out=$("$bin" status --plain)
grep -q "demo" <<<"$plain_out" || fail "status --plain after index"
syms=$(sed -n 's/.*symbols \([0-9]*\).*/\1/p' <<<"$plain_out" | head -1)
if [ "${syms:-0}" -lt 4 ]; then
  # A grammar that fails to load is logged as a warning by the index command: show why.
  echo "--- index stderr" >&2
  cat "$tmp/index.err" >&2
  internal="$(dirname "$bin")/_internal"
  echo "--- bundled grammars: $internal/tslp" >&2
  ls -lR "$internal/tslp" >&2 || true
  lib=$(find "$internal/tslp" -name 'libtree_sitter_python*' ! -name '*.sha256' | head -1)
  if [ -n "$lib" ] && command -v otool >/dev/null; then
    echo "--- otool -L / codesign: $lib" >&2
    otool -L "$lib" >&2 || true
    codesign -dvv "$lib" >&2 || true
    codesign --verify --verbose=4 "$lib" >&2 || true
  fi
  fail "expected >= 4 symbols, got '${syms:-}'"
fi

step "search"
out=$("$bin" search frobnicate_widget)
grep -q "app.py" <<<"$out" || fail "lexical search"
out=$("$bin" search rusty_gadget --mode def)
grep -q "lib.rs" <<<"$out" || fail "def search (rust)"
out=$("$bin" search GoSprocket --mode def)
grep -q "main.go" <<<"$out" || fail "def search (go)"

step "mcp-install (nothing is written)"
out=$("$bin" mcp-install --list)
grep -q "claude-code" <<<"$out" || fail "mcp-install --list"
out=$("$bin" mcp-install generic --print)
grep -q '"mcpServers"' <<<"$out" || fail "mcp-install generic --print"

step "mcp (stdio)"
read -ra py <<<"${PYTHON:-python3}"
"${py[@]}" "$here/smoke_mcp.py" "$bin" frobnicate_widget

step "no grammar was downloaded"
[ ! -e "$HOME/.cache/tree-sitter-language-pack" ] || fail "grammar cache was written under HOME"

echo "smoke OK"
