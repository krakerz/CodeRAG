#!/usr/bin/env bash
# Packs dist/coderag/ (from packaging/build.sh) into dist/coderag-<version>-linux-<arch>.tar.gz
# with install.sh, the units, the example config and the docs, plus a .sha256 file.
set -euo pipefail
cd "$(dirname "$0")/.."

version=$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml | head -1)
arch=$(uname -m)
name="coderag-$version-linux-$arch"
[ -x dist/coderag/coderag ] || { echo "make-tarball: run packaging/build.sh first" >&2; exit 1; }

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
top="$stage/$name"
mkdir -p "$top/contrib"
cp -a dist/coderag "$top/coderag"
cp packaging/install.sh "$top/install.sh"
cp contrib/*.service contrib/config.example.toml "$top/contrib/"
cp LICENSE README.md CHANGELOG.md "$top/"

tar -C "$stage" --owner=0 --group=0 --numeric-owner -czf "dist/$name.tar.gz" "$name"
(cd dist && sha256sum "$name.tar.gz" >"$name.tar.gz.sha256")
echo "dist/$name.tar.gz ($(du -h "dist/$name.tar.gz" | cut -f1))"
