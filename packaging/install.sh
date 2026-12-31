#!/bin/sh
# Installs CodeRAG for the current user: no root, no Python needed.
#   ~/.local/opt/coderag          the program directory (replaced atomically, kept as .old until done);
#                                 if it is a symlink, the directory it leads to is replaced
#   ~/.local/bin/coderag          symlink to it
#   ~/.config/systemd/user/       the two service units (Linux only; copied, never enabled or started)
#   macOS: clears the Gatekeeper quarantine flag on the install (unsigned build)
# Usage: ./install.sh [--uninstall]
set -eu

: "${HOME:?HOME is not set}"
opt="$HOME/.local/opt/coderag"
bin_dir="$HOME/.local/bin"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
units="coderag-embed.service coderag-watch.service"
os=$(uname -s)

die() { echo "install.sh: $*" >&2; exit 1; }
reload_systemd() {
    if command -v systemctl >/dev/null 2>&1; then
        systemctl --user daemon-reload >/dev/null 2>&1 || true
    fi
}

dir=$opt  # the real directory behind $opt; stays $opt if that is a broken symlink
if [ -L "$opt" ] && real=$(cd "$opt" 2>/dev/null && pwd -P); then dir=$real; fi

case "${1:-}" in
    "") ;;
    --uninstall) mode=uninstall ;;
    -h | --help)
        sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'
        exit 0
        ;;
    *) die "unknown option: $1 (try --help)" ;;
esac

if [ "${mode:-}" = uninstall ]; then
    echo "If the services are running, remove them first:"
    if [ "$os" = Linux ]; then
        echo "  systemctl --user disable --now coderag-watch.service coderag-embed.service"
    else
        echo "  coderag service uninstall"
    fi
    link="$bin_dir/coderag"
    if [ -L "$link" ] && [ "$(readlink "$link")" = "$opt/coderag" ]; then
        rm -f "$link"
    fi
    for u in $units; do rm -f "$unit_dir/$u"; done
    reload_systemd
    rm -rf "$dir" "$dir.old"
    if [ -L "$opt" ]; then rm -f "$opt"; fi
    echo "Removed $dir, the $link symlink and the service units."
    echo "Indexes and config stay (~/.local/share/coderag, ~/.config/coderag); delete them by hand."
    exit 0
fi

if [ -L "$dir" ]; then die "$opt is a symlink to a missing directory: remove or repair it"; fi

here=$(cd "$(dirname "$0")" && pwd)
[ -x "$here/coderag/coderag" ] || die "$here/coderag/coderag not found: run this from the unpacked release"

mkdir -p "$(dirname "$dir")" "$bin_dir"
if [ "$os" = Linux ]; then mkdir -p "$unit_dir"; fi
stage=$(mktemp -d "$(dirname "$dir")/.coderag-install.XXXXXX")
trap 'rm -rf "$stage"' EXIT INT TERM

# Copy next to the target so the final move is a rename, then swap; a failure puts the old one back.
cp -a "$here/coderag" "$stage/coderag"
rm -rf "$dir.old"
upgrading=0
if [ -e "$dir" ]; then upgrading=1; mv "$dir" "$dir.old"; fi
if ! mv "$stage/coderag" "$dir"; then
    if [ -e "$dir.old" ]; then mv "$dir.old" "$dir"; fi
    die "couldn't move the new program into place; the previous install was restored"
fi
# Unsigned build: Gatekeeper blocks quarantined binaries (browser downloads).
if [ "$os" = Darwin ]; then xattr -dr com.apple.quarantine "$dir" 2>/dev/null || true; fi
if ! "$opt/coderag" --version >/dev/null 2>&1; then
    rm -rf "$dir"
    if [ -e "$dir.old" ]; then mv "$dir.old" "$dir"; fi
    die "the new program doesn't start; the previous install was restored"
fi
rm -rf "$dir.old"

# Replace the symlink in one step; a running `coderag` keeps its old inode.
if [ -e "$bin_dir/coderag" ] && [ "$(readlink "$bin_dir/coderag" 2>/dev/null || true)" != "$opt/coderag" ]; then
    echo "Replacing existing $bin_dir/coderag (was: $(readlink "$bin_dir/coderag" 2>/dev/null || echo 'a regular file'))"
fi
ln -s "$opt/coderag" "$bin_dir/.coderag.$$"
mv -f "$bin_dir/.coderag.$$" "$bin_dir/coderag"

if [ "$os" = Linux ] && [ -d "$here/contrib" ]; then
    for u in $units; do
        [ -f "$here/contrib/$u" ] && cp -f "$here/contrib/$u" "$unit_dir/$u"
    done
    reload_systemd
fi

echo "Installed $("$opt/coderag" --version) to $dir"
# Running `coderag mcp` servers keep the replaced build and fail on their next lazy import.
if [ "$upgrading" = 1 ]; then
    echo "Running MCP servers still use the old build: reconnect them (Claude Code: /mcp -> coderag -> reconnect, or restart the session)."
fi
if [ "$os" = Linux ] && [ "$upgrading" = 1 ]; then
    for p in /proc/[0-9]*; do
        t=$(readlink "$p/exe" 2>/dev/null) || continue
        case "$t" in "$dir.old/"* | "$dir/"*" (deleted)") ;; *) continue ;; esac
        tr '\0' '\n' < "$p/cmdline" 2>/dev/null | sed 1d | grep -qx mcp || continue
        ppid=$(awk '/^PPid:/ { print $2 }' "$p/status" 2>/dev/null || true)
        echo "  stale coderag mcp: pid ${p#/proc/} (started by $(cat "/proc/$ppid/comm" 2>/dev/null || echo '?'))"
    done
fi
case ":$PATH:" in
    *":$bin_dir:"*) ;;
    *) echo "Note: $bin_dir is not on your PATH." ;;
esac
if [ "$os" = Darwin ]; then
    svc_hint="coderag service install       # launchd agents: embed server + watcher"
else
    svc_hint="coderag service install       # systemd user units: embed server + watcher"
fi
cat <<EOF

Next steps:
  coderag init                 # choose the projects root to index and watch (default ~/Projects)
  coderag llama-install        # fetch llama.cpp's llama-server (the embedder)
  coderag embed-server --download-only   # fetch the embedding model
  $svc_hint
  coderag mcp-install --list   # then: coderag mcp-install <client>
                               # (claude-code, codex, opencode, gemini-cli, agy, cursor, vscode, claude-desktop)
The embed server picks a free port by itself and remembers it; nothing to configure.
Every other setting is optional; $here/contrib/config.example.toml lists all keys.
Update later with: coderag update
EOF
if [ "$os" = Darwin ]; then
    echo "If macOS still blocks it (Gatekeeper), run: xattr -dr com.apple.quarantine <unpacked release dir>"
fi
