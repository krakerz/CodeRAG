<div align="center">

# CodeRAG

**Local code search for your repos, served to coding agents over MCP.**

[![Latest Release](https://img.shields.io/github/v/release/krakerz/CodeRAG?style=for-the-badge&logo=github&label=Release&color=7EC8E3)](https://github.com/krakerz/CodeRAG/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/krakerz/CodeRAG/total?style=for-the-badge&label=Downloads&color=4A5A6A)](https://github.com/krakerz/CodeRAG/releases)
[![Platform](https://img.shields.io/badge/Platform-Linux%20%7C%20macOS%20%7C%20Windows-3DDC84?style=for-the-badge&logoColor=white)](https://github.com/krakerz/CodeRAG/releases/latest)
[![License](https://img.shields.io/github/license/krakerz/CodeRAG?style=for-the-badge&color=5C7CFA)](LICENSE)

[Installation](#installation) • [Features](#features) • [Building](#building-from-source) • [Usage](#usage) • [FAQ](#faq)

</div>

## Description

CodeRAG indexes each repo under `~/Projects` into its own SQLite file (tree-sitter chunks, FTS5 keyword index, sqlite-vec vectors) and answers keyword and meaning-based queries from coding agents over MCP. Passages come back as `repo/path:line` plus the code, not whole files.

Embeddings come from an OpenAI-compatible `/v1/embeddings` server. By default that is llama.cpp's `llama-server` running `nomic-embed-text-v1.5`, started by `coderag embed-server` on any GPU backend (Vulkan, ROCm, CUDA, Metal) or on the CPU. LM Studio and Ollama are fallbacks.

> [!NOTE]
> Status: early development. Linux is the tested platform today; macOS (arm64) and Windows (x86_64) release builds are part of the 0.6.0 port, see [Limitations](#limitations).

> [!IMPORTANT]
> Keyword search works without an embedder. Meaning-based search (`semantic`, `hybrid`, `code_hybrid`) needs an embedding server that answers.

## Preview

<table>
<tr>
<td align="center" width="50%"><img src=".github/readme-images/preview-status.png" alt="coderag status showing three indexed demo repos, their file, chunk and vector counts, and the active embed backend" /><br/><sub><code>coderag status</code>: every index and the embed server</sub></td>
<td align="center" width="50%"><img src=".github/readme-images/preview-search.png" alt="coderag search results for the question where are passwords hashed, returning hash_password, verify_password and login passages with repo/path:line" /><br/><sub><code>coderag search</code>: a question answered with matching code passages</sub></td>
</tr>
</table>

## Features

- Per-repo indexes: `coderag index` re-chunks only changed files, and unchanged chunks are never embedded again. Keyword data (symbols, FTS5) is written first, embeddings after.
- `coderag watch` keeps all indexes current with file events and catches up on start. Embeddings that could not be computed (embedder down or busy) are retried every 5 minutes while keyword data stays usable.
- Ignore rules: `.gitignore` files, `.git/info/exclude`, a projects-root ignore file (`~/Projects/.coderagignore`, can exclude whole repos) and a built-in list (build output, dependency trees, binaries, files over 1 MB, secrets, lock files).
- `coderag embed-server` runs `llama-server` as the embedder: it finds the binary, downloads the model on first use and starts it with tuned defaults. Works with any llama.cpp build, including self-built ones that keep their `libggml*` libraries next to the binary.
- `coderag llama-install` downloads the official prebuilt `llama-server` (Vulkan, ROCm, CUDA, CPU, macOS or Windows builds) or builds it from source on Linux, with no root needed.
- Automatic embedder fallback: LM Studio or Ollama take over when `llama-server` isn't installed or doesn't answer. A fallback that serves a different model is refused for an index.
- `coderag search` and an MCP server (`coderag mcp`) with four tools: definition-first keyword search, symbol lookup, hybrid keyword + meaning search (RRF) and index status.
- `coderag status` shows every index (files, chunks, symbols, vectors, pending, model, last run) and whether the embed server answers.
- `coderag service` runs the embed server and the watcher in the background: systemd user units on Linux, launchd agents on macOS, Task Scheduler logon tasks on Windows.
- `coderag update` installs the latest published release, verified by SHA-256, with rollback on any failure.
- `coderag mcp-install` registers the server in Claude Code, Codex CLI, OpenCode, Gemini CLI, Antigravity, Cursor, VS Code and Claude Desktop.
- `coderag bench embed` measures the throughput and retrieval sanity of any OpenAI-compatible embedding backend.

## Dependencies

### Runtime

- **Linux x86_64, macOS arm64 or Windows x86_64:** nothing to install for the release builds. The release bundles Python, the tree-sitter grammars and sqlite-vec.
- An embedding server: llama.cpp `llama-server` (`coderag llama-install` fetches a prebuilt one, or builds it from source on Linux), or LM Studio / Ollama as fallbacks.

### Build

- Python 3.12 or newer
- [uv](https://docs.astral.sh/uv/)
- On Windows: Git Bash, to run the `packaging/*.sh` scripts

## Installation

Each release has three archives plus a `.sha256` file for each, on the [GitHub releases](https://github.com/krakerz/CodeRAG/releases) page:

| Platform | Archive | Installer |
|---|---|---|
| Linux x86_64 | `coderag-<version>-linux-x86_64.tar.gz` | `install.sh` |
| macOS arm64 (Apple Silicon) | `coderag-<version>-macos-arm64.tar.gz` | `install.sh` |
| Windows x86_64 | `coderag-<version>-windows-x86_64.zip` | `install.ps1` |

Nothing needs admin rights and no Python or uv is needed. The installers are unsigned (see [Limitations](#limitations)).

### Linux

```sh
sha256sum -c coderag-<version>-linux-x86_64.tar.gz.sha256
tar -xzf coderag-<version>-linux-x86_64.tar.gz
cd coderag-<version>-linux-x86_64
./install.sh
```

`install.sh` puts the program in `~/.local/opt/coderag`, links it as `~/.local/bin/coderag` (make sure that is on your `PATH`), copies the systemd user units to `~/.config/systemd/user/` and runs `systemctl --user daemon-reload`. It doesn't enable or start anything. Uninstall with `./install.sh --uninstall` (indexes in `~/.local/share/coderag` and the config stay).

### macOS (Apple Silicon)

```sh
shasum -a 256 -c coderag-<version>-macos-arm64.tar.gz.sha256
tar -xzf coderag-<version>-macos-arm64.tar.gz
cd coderag-<version>-macos-arm64
./install.sh
```

The same layout as Linux (`~/.local/opt/coderag`, `~/.local/bin/coderag`). The builds are not notarized. If Gatekeeper blocks the program, run this on the unpacked folder and try again:

```sh
xattr -dr com.apple.quarantine <unpacked release dir>
```

### Windows (x86_64)

Unzip `coderag-<version>-windows-x86_64.zip`, then in PowerShell from the unpacked folder:

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
```

`install.ps1` installs to `%LOCALAPPDATA%\Programs\coderag` and adds that folder to your user `PATH` (open a new terminal afterwards). Uninstall with `install.ps1 -Uninstall`, which also removes the services and the `PATH` entry. Indexes and config stay in the folders listed under [Paths](#paths-per-os); delete them by hand if you want them gone.

### First run

Works the same on every platform; run these in a new terminal:

```sh
coderag init                               # choose the projects root to index and watch
coderag llama-install                      # llama-server, the embedder
coderag embed-server --download-only       # the embedding model (~260 MB)
coderag service install                    # embed server and watcher as background services
claude mcp add coderag -- coderag mcp      # or: coderag mcp-install claude-code
```

`coderag init` asks for the [projects root](#projects-root) (Enter keeps `~/Projects`). Every other setting is optional: `contrib/config.example.toml` lists all keys; copy it to the path under [Paths](#paths-per-os) to change them.

## Updating

`coderag update` installs the latest published release.

- `coderag update --check` only reports: exit 0 when up to date, 1 when an update is available, 2 on error. `--yes` skips the question.
- It verifies the SHA-256, swaps the install (the old one is restored on any failure), refreshes the systemd units on Linux and restarts the services if they are running.
- On Windows the swap is file by file with a journal and rollback, because a running `coderag.exe` can't be replaced in place. If a file is still locked (an MCP client or the services are running), the update is rolled back and you are asked to close the clients or run `coderag service stop`. Leftover `*.coderag-old` files are removed on the next run.
- Copies installed with `uv tool` or run from a checkout print the right command instead (`uv tool upgrade coderag` / `git pull`).

## Building from source

```sh
uv sync --group build
packaging/build.sh        # dist/coderag/ (PyInstaller onedir, tree-sitter grammars and sqlite-vec bundled)
packaging/smoke.sh        # offline smoke test of the built binary
packaging/make-tarball.sh # dist/coderag-<version>-<os>-<arch>.tar.gz (.zip on Windows) + .sha256
```

Run the three scripts from a clean clone; on Windows run them under Git Bash. The first build downloads the tree-sitter grammars (about 24 MB) into `build/tslp-cache`; the built app never downloads anything. CI builds Linux on ubuntu-22.04 for an older glibc.

<details>
<summary>Other development commands</summary>

```sh
uv run pytest -q
uv run ruff check
uv run ruff format --check
coderag bench embed --build-sample ~/Projects/RepoA ~/Projects/RepoB   # see Benchmarks
```

</details>

## Usage

### Quick start

```sh
coderag index MyRepo          # build the index for one repo under the projects root
coderag search slugify        # definition-first keyword search across all indexes
coderag status                # every index, and whether the embed server answers
```

### Paths per OS

| | Linux | macOS | Windows |
|---|---|---|---|
| Config (`config.toml`) | `~/.config/coderag/config.toml` | `~/.config/coderag/config.toml` | `%APPDATA%\coderag\config.toml` |
| Indexes, models, port file | `~/.local/share/coderag` | `~/.local/share/coderag` | `%LOCALAPPDATA%\coderag\data` |
| llama.cpp (`llama-server`) | `~/.local/opt/llama.cpp` | `~/.local/opt/llama.cpp` | `%LOCALAPPDATA%\coderag\llama.cpp` |
| Program | `~/.local/opt/coderag`, linked from `~/.local/bin/coderag` | `~/.local/opt/coderag`, linked from `~/.local/bin/coderag` | `%LOCALAPPDATA%\Programs\coderag` (on the user `PATH`) |
| Service logs | journald (`journalctl --user`) | `~/Library/Logs/coderag` | `%LOCALAPPDATA%\coderag\logs` |

On Windows the config file takes forward slashes or single-quoted TOML strings for paths, e.g. `binary = 'C:\path\llama-server.exe'`, because `\` is an escape in double-quoted TOML strings.

### Configuration

Optional config: copy `contrib/config.example.toml` to the config path above (or point `$CODERAG_CONFIG` at it). Every key is optional.

### Projects root

The projects root is the folder whose git repos `coderag index --all` indexes and `coderag watch` (and the watch service) monitors. It defaults to `~/Projects` (`%USERPROFILE%\Projects` on Windows).

```sh
coderag init                              # asks for the folder (Enter keeps the default)
coderag init --projects-root ~/code       # or set it without the prompt
coderag service restart                   # so the watch service picks up a change
```

`coderag init` writes `projects_root` to `config.toml` and leaves the rest of the file as it is; you can also edit the key by hand. The ignore file defaults to `<projects_root>/.coderagignore` (see [Ignoring projects and files](#ignoring-projects-and-files)). A repo outside the root can still be indexed by path (`coderag index /path/to/repo`), but it isn't watched.

### Embedder

Start the embedder by hand:

```sh
coderag embed-server --download-only   # fetch the model (~260 MB) into <data_dir>/models
coderag embed-server --print-cmd       # show the llama-server command and exit
coderag embed-server                   # run it (on Linux and macOS the process becomes llama-server)
```

Get `llama-server` if you don't have it (a prebuilt release into the llama.cpp folder above, found by `embed-server` without any config):

```sh
coderag llama-install                          # prebuilt; backend auto-detected (Vulkan if present, else CPU)
coderag llama-install --backend rocm           # vulkan | rocm | cuda | cpu (Windows: cpu, vulkan, cuda, rocm)
coderag llama-install --from-source            # Linux only: clone, cmake and build under ~/.local/src (names missing tools, installs nothing)
coderag llama-install --prefix DIR --write-config   # elsewhere; sets [embed.server] binary in the config
```

On Windows, `--from-source` is refused; use a prebuilt build or LM Studio / Ollama. On Windows the CUDA builds also get their CUDA runtime DLLs.

If `llama-server` isn't on `PATH` or in the default location, set it in the config:

```toml
[embed.server]
binary = "~/path/to/llama.cpp/bin/llama-server"
```

By default `llama-server` unloads the model after 5 minutes idle (`embed.server.sleep_idle_seconds = 300`; set `0` to keep it loaded) and reloads it automatically on the next embed request.

The embed server doesn't use a fixed port (8080 is often taken): with `embed.server.port = "auto"` (the default) `coderag embed-server` picks a random free port in 20000-60999 on first start, saves it in `<data_dir>/embed-server.port` and reuses it. It only picks a new one if the saved port is busy with something that isn't its own llama-server. `embed.server.port = 8080` pins a port instead. `coderag status` shows the port in use.

### Indexing and watching

Index repos (names under the projects root, or paths; `--all` for every git repo there):

```sh
coderag index MyRepo              # incremental: only changed files are re-chunked
coderag index MyRepo --fresh      # drop the index and rebuild (needed after changing the model)
coderag index --all --no-embed    # keyword index only, no embedder needed
coderag status
```

If the embed server is unreachable, `index` finishes the keyword index, records the chunks as pending and fills them in on a later run.

`coderag watch` keeps everything current. It needs the embedder for new vectors, not for keyword data. Run it in the background with the services below, or by hand.

### Services

`coderag service` runs the embed server and the watcher as background services, starting at login:

```sh
coderag service install     # install and start both services
coderag service status      # whether each service is installed and running
coderag service restart     # also: start, stop
coderag service uninstall   # stop and remove both services
```

- **Linux:** systemd user units `coderag-embed.service` and `coderag-watch.service`. The watcher starts after the embed server.
- **macOS:** launchd agents labelled `rie_zel.coderag.embed` and `rie_zel.coderag.watch`, managed with `launchctl` for your user.
- **Windows:** Task Scheduler tasks that run at your logon, in the background with no console window. Their output goes to `%LOCALAPPDATA%\coderag\logs\<command>.log`. This is a per-user task, not a Windows Service, so no admin rights are needed.

<details>
<summary>Linux: install the units by hand</summary>

Copy `contrib/coderag-embed.service` and `contrib/coderag-watch.service` to `~/.config/systemd/user/` and run `systemctl --user enable --now coderag-embed.service coderag-watch.service`. `coderag` must be on the service's `PATH`.

</details>

### Ignoring projects and files

CodeRAG skips files matched by any of:

- `<projects_root>/.coderagignore`, i.e. `~/Projects/.coderagignore` by default (path configurable via `ignore_file` in `config.toml`), using standard `.gitignore` syntax relative to `projects_root`.
- Each repo's `.gitignore` files (root and nested) and `.git/info/exclude`.
- Built-in rules: common build/cache directories (`.git`, `node_modules`, `target`, `build`, `dist`, `.venv`, `__pycache__`, `.gradle`, `.next`, etc.), secrets and lock files (`.env*`, `*.key`, `*.pem`, `*.lock`, `package-lock.json`, `pnpm-lock.yaml`, `go.sum`), symlinks, binary files, and files over `max_file_bytes` (default 1 MB).

Example `~/Projects/.coderagignore`:

```gitignore
# Exclude whole repos from `index --all`, `index <repo>`, and `watch`
private-repo/
scratch-project/

# Exclude a subfolder inside one repo
MyRepo/generated/

# Exclude matching files or folders across every repo
*.min.js
**/fixtures/
```

`coderag watch` picks up edits to `.coderagignore` automatically and rescans active repos, removing newly ignored files from their indexes. Excluding a repo that was already indexed stops future indexing, but leaves its existing `<data_dir>/<repo>.sqlite` file on disk; delete that `.sqlite` file to remove it from search results.

### Searching

Search all indexes, or one with `--repo`. The default mode is `lexical`.

```sh
coderag search slugify                    # definition-first keyword search
coderag search Store.upsert_file          # qualified names match their last segment
coderag search '"exact phrase"'           # quote a phrase
coderag search Embedder --mode def        # symbol table only: where is it defined
coderag search "how are binary files skipped" --mode hybrid   # keyword + vectors (RRF)
coderag search "retry failed requests" --mode semantic --repo MyRepo --limit 5
coderag search slugify --json             # the hits as JSON
```

`hybrid` falls back to keyword results (and says so) when the embed server is unreachable; `semantic` needs it. Indexes built with a different embedding model than the configured one are skipped for vector search.

### Embedder backends and fallback

`[[embed.backends]]` lists the servers in order; the first one that answers is used and the others are fallbacks. Defaults: `llama-server` (`url = "auto"`, see [Embedder](#embedder)), LM Studio (`127.0.0.1:1234`, key from `$CODERAG_LMSTUDIO_API_KEY`) and Ollama (`127.0.0.1:11434`), each with the id its server uses for nomic-embed-text v1.5. A backend that is down or doesn't serve its model is skipped for a minute; the switch is logged. A backend with `url = "auto"` means "the embed server's address" (host from `[embed.server]`, the saved port); it is skipped, and `coderag status` says "not started yet", until the server has started once.

`embed.model` names the vectors in the index, so v1.5 from any backend counts as one model. The first time a fallback is used, its vector for a fixed probe text must match the one stored in the index (cosine 0.85 or more: a quantised copy of the same model passes, another model doesn't), otherwise it is refused for that index. `coderag status` lists every backend and the active one. The older `embed.urls` still works (all URLs share `embed.model`), but not together with `[[embed.backends]]`.

### Benchmarks

`coderag bench embed` benchmarks an OpenAI-compatible `/v1/embeddings` backend: it samples code chunks from your repos, checks that near-duplicate code embeds closer than unrelated code, then measures texts/s across batch and concurrency settings. Build the shared sample once, then run a backend against it (the API key comes from `--key-env` or an `--env-file`, and is never printed):

```sh
coderag bench embed --build-sample ~/Projects/RepoA ~/Projects/RepoB   # once; writes bench/results/sample.jsonl
coderag bench embed --label lmstudio-nomic15 --base-url http://127.0.0.1:1234/v1 \
    --model text-embedding-nomic-embed-text-v1.5
```

Raw results, one `<date>-<label>.json` per run, land in `bench/results/`.

### MCP clients

`coderag mcp-install <client>` registers the stdio server (`coderag mcp`, by the absolute path of the running `coderag`) in the client's config. It merges only the `coderag` entry into the existing file, keeps a backup next to it (`<file>.coderag.bak`) and is safe to repeat. `--print` shows the snippet and target without writing; `--scope project` writes the project-level file where the client has one; `coderag mcp-install --list` lists the clients.

| Client | Name | Config |
|---|---|---|
| Claude Code | `claude-code` | runs `claude mcp add --scope user coderag -- coderag mcp` (printed if `claude` isn't installed) |
| Codex CLI | `codex` | `~/.codex/config.toml`, `[mcp_servers.coderag]` |
| OpenCode | `opencode` | `~/.config/opencode/opencode.json`, `mcp` |
| Gemini CLI | `gemini-cli` | `~/.gemini/settings.json`, `mcpServers` |
| Antigravity (agy) | `agy` | `~/.gemini/config/mcp_config.json` (or `~/.gemini/antigravity/`), `mcpServers` |
| Cursor | `cursor` | `~/.cursor/mcp.json`, `mcpServers` |
| VS Code | `vscode` | user `mcp.json`, `servers` |
| Claude Desktop | `claude-desktop` | `claude_desktop_config.json`, `mcpServers` |
| anything else | `generic` | prints the JSON below |

Any other MCP client takes the same entry (use the absolute path of `coderag` as `command`):

```json
{"mcpServers": {"coderag": {"command": "coderag", "args": ["mcp"]}}}
```

## Supported embedding backends

| Backend | Used for | Default address | Notes |
|---|---|---|---|
| llama.cpp `llama-server` | the default embedder | `url = "auto"` (saved port) | started by `coderag embed-server`, unloads when idle |
| LM Studio | fallback | `127.0.0.1:1234` | key from `$CODERAG_LMSTUDIO_API_KEY` |
| Ollama | fallback | `127.0.0.1:11434` | the model id Ollama uses for nomic-embed-text v1.5 |
| any OpenAI-compatible `/v1/embeddings` | `[[embed.backends]]` entry, or `coderag bench embed` | set in config or `--base-url` | must serve the same model as `embed.model` to be used for an index |

## MCP tools

The server (`coderag mcp`, stdio) offers these tools:

| Tool | Use it for |
|---|---|
| `code_search(query, repo?, limit?)` | a known name or exact phrase; definitions first, then BM25 |
| `code_def(symbol, repo?, limit?)` | where a function, class, method or type is defined |
| `code_hybrid(question, repo?, limit?)` | a description or question; keyword + vector fusion |
| `code_status()` | indexes (files, chunks, vectors, pending, model, last run) and the embed server |

Each hit is `<repo>/<path>:<line> [<kind> <symbol>] (lines a-b)` followed by the passage (at most 40 lines) in a fenced block, under a header with the hit count and any degraded note.

## Limitations

- **Unsigned builds:** the macOS and Windows release builds are not code-signed or notarized. Gatekeeper may block the macOS program (use the `xattr` command above), and Windows SmartScreen may warn about the Windows program.
- **macOS is arm64 only:** there are no macOS Intel (x86_64) builds, because llama.cpp no longer publishes an Intel macOS build.
- **Windows x86_64 only:** no Windows on ARM builds.
- **No llama.cpp source build on Windows:** `coderag llama-install --from-source` is refused there. Use a prebuilt `llama-server`, or LM Studio / Ollama.
- **Services are per user:** on Windows they are Task Scheduler logon tasks, not a Windows Service, so they start at login rather than at boot.
- **Service state isn't shown in `coderag status`:** use `coderag service status`.
- **Path case:** on case-insensitive filesystems, indexed paths keep the case git reports.

## FAQ

**Do I need Python or uv to run the release?**
No. The release bundles Python, the tree-sitter grammars and sqlite-vec. Python 3.12+ and uv are only needed to build from source or to run from a checkout.

**Does the built program download anything at runtime?**
Not for the program itself. Network use is limited to `coderag llama-install`, `coderag update`, the first model download by `coderag embed-server` and the embedding requests to the configured servers.

**Why is my index stale after I changed the embedding model?**
Vectors are tied to the model named by `embed.model`. Rebuild the index with `coderag index <repo> --fresh`.

**Why does `semantic` fail while `lexical` works?**
`semantic` and `hybrid` need an embedding server. `hybrid` falls back to keyword results when none answers; `semantic` does not.

**Can I run CodeRAG without the services?**
Yes. Run `coderag watch` and `coderag embed-server` in your own terminals, or skip the watcher and run `coderag index` by hand.

---

### Notes

Built and maintained with the help of AI.
