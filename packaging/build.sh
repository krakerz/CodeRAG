#!/usr/bin/env bash
# Builds dist/coderag/ (PyInstaller onedir) from the working tree.
set -euo pipefail
cd "$(dirname "$0")/.."
rm -rf build/coderag dist/coderag
uv run --group build pyinstaller --noconfirm --clean \
    --distpath dist --workpath build/pyinstaller packaging/coderag.spec
echo "built dist/coderag/coderag ($(du -sh dist/coderag | cut -f1))"
