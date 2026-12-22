#!/usr/bin/env bash
# Packs dist/coderag/ (from packaging/build.sh) into dist/coderag-<version>-<os>-<arch>.tar.gz
# (.zip on Windows) with the installer, the example config and the docs, plus a .sha256 file.
# Linux also gets the units. Run it under Git Bash on Windows.
set -euo pipefail
cd "$(dirname "$0")/.."
root=$(pwd)

version=$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml | head -1)
case "$(uname -s)" in
    Linux) os=linux arch=$(uname -m) ;;
    Darwin) os=macos arch=$(uname -m) ;;
    MINGW* | MSYS* | CYGWIN*)
        os=windows
        case "${PROCESSOR_ARCHITECTURE:-AMD64}" in ARM64) arch=arm64 ;; *) arch=x86_64 ;; esac
        ;;
    *) echo "make-tarball: unsupported OS $(uname -s)" >&2; exit 1 ;;
esac
name="coderag-$version-$os-$arch"
if [ -x dist/coderag/coderag ] || [ -f dist/coderag/coderag.exe ]; then :; else
    echo "make-tarball: run packaging/build.sh first" >&2
    exit 1
fi

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
top="$stage/$name"
mkdir -p "$top/contrib"
cp -a dist/coderag "$top/coderag"
cp contrib/config.example.toml "$top/contrib/"
if [ "$os" = windows ]; then
    cp packaging/install.ps1 "$top/install.ps1"
else
    cp packaging/install.sh "$top/install.sh"
    if [ "$os" = linux ]; then cp contrib/*.service "$top/contrib/"; fi
fi
cp LICENSE README.md CHANGELOG.md "$top/"

if [ "$os" = windows ]; then
    archive="$name.zip"
    (cd "$stage" && uv run --project "$root" python -m zipfile -c "$root/dist/$archive" "$name")
else
    archive="$name.tar.gz"
    # bsdtar (macOS default) spells the owner flags differently from GNU tar; ask tar, not the OS
    case "$(tar --version 2>/dev/null)" in
        *bsdtar*) owner=(--uid 0 --gid 0 --numeric-owner) ;;
        *) owner=(--owner=0 --group=0 --numeric-owner) ;;
    esac
    tar -C "$stage" "${owner[@]}" -czf "dist/$archive" "$name"
fi
if command -v sha256sum >/dev/null; then
    (cd dist && sha256sum "$archive" >"$archive.sha256")
else
    (cd dist && shasum -a 256 "$archive" >"$archive.sha256")
fi
echo "dist/$archive ($(du -h "dist/$archive" | cut -f1))"
