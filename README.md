# CodeRAG

Local code search for the repos under `~/Projects`: keyword and meaning-based search over per-repo SQLite indexes, served to coding agents over MCP.

## Description

CodeRAG indexes each repo into its own SQLite file (tree-sitter chunks, FTS5, sqlite-vec vectors). Embeddings come from an OpenAI-compatible `/v1/embeddings` server; by default that is llama.cpp's `llama-server` running `nomic-embed-text-v1.5`, started by `coderag embed-server` on any GPU backend (Vulkan, ROCm, CUDA, Metal) or the CPU.

Status: early development. Done so far: project skeleton and config, the per-repo SQLite store, tree-sitter chunking, the embedding client and server launcher, indexing, the file watcher, search and the MCP server.

## Features

- `coderag embed-server` runs `llama-server` as the embedder: finds the binary, downloads the model on first use and starts it with tuned defaults.
- Works with any llama.cpp build, including self-built ones that keep their `libggml*` libraries next to the binary.
- A systemd user unit to keep the embedder running.
- `coderag index` builds or updates a repo's index: tree-sitter chunks, symbols and FTS5 first, then embeddings (unchanged files and chunks are never redone).
- `coderag watch` keeps all indexes current with inotify and catches up on start; embeddings that could not be computed (embedder down or busy) are retried every 5 minutes while keyword data stays usable.
- Ignore rules: `.gitignore` files, `.git/info/exclude`, a projects-root ignore file (`~/Projects/.coderagignore`, gitignore syntax, can exclude whole repos) and a built-in list (build output, dependency trees, binaries, files over 1 MB, secrets, lock files).
- `coderag status` shows every index (files, chunks, symbols, vectors, pending, model, last run) and whether the embed server answers.
- `coderag search` and an MCP server (`coderag mcp`) with four tools: definition-first keyword search, symbol lookup, hybrid keyword + meaning search (RRF) and index status. Passages come back as `repo/path:line` plus code, not whole files.
- Automatic fallback: when `llama-server` isn't installed or doesn't answer, embeddings come from LM Studio or Ollama (`[[embed.backends]]`, each with its own model id), and a fallback serving a different model is refused for an index.
- `coderag llama-install` downloads the official prebuilt `llama-server` (Vulkan, ROCm, CUDA, CPU or macOS) or builds it from source, no root needed.

## Dependencies

### Runtime

- Linux x86_64 (the release build bundles Python, the tree-sitter grammars and sqlite-vec)
- An embedding server: llama.cpp `llama-server` (`coderag llama-install` fetches a prebuilt one or builds it from source), or LM Studio / Ollama as fallbacks

### Build

- Python 3.12 or newer
- [uv](https://docs.astral.sh/uv/)

## Installation

Download `coderag-<version>-linux-x86_64.tar.gz` (and its `.sha256`) from the [GitHub releases](https://github.com/krakerz/CodeRAG/releases), then:

```sh
sha256sum -c coderag-<version>-linux-x86_64.tar.gz.sha256
tar -xzf coderag-<version>-linux-x86_64.tar.gz
cd coderag-<version>-linux-x86_64
./install.sh
```

No Python or uv needed. `install.sh` puts the program in `~/.local/opt/coderag`, links it as `~/.local/bin/coderag` (make sure that is on your `PATH`), copies the systemd user units to `~/.config/systemd/user/`, and runs `systemctl --user daemon-reload` (without enabling the units). Then:

```sh
coderag llama-install                      # llama-server, the embedder
coderag embed-server --download-only       # the embedding model
cp contrib/config.example.toml ~/.config/coderag/config.toml   # optional
systemctl --user enable --now coderag-embed.service coderag-watch.service
claude mcp add coderag -- coderag mcp
```

Uninstall with `./install.sh --uninstall` (indexes in `~/.local/share/coderag` and the config stay). With `uv` instead: `uv tool install .` from a checkout gives the same `~/.local/bin/coderag`, and the same units work.

## Updating
`coderag update` installs the latest published release (`--check` only reports: exit 0 up to date, 1 update available, 2 error; `--yes` skips the question). It verifies the SHA-256, swaps the install atomically (the old one is restored on any failure), refreshes the systemd user units, runs `systemctl --user daemon-reload`, and restarts `coderag-embed`/`coderag-watch` if they are running. Copies installed with `uv tool` or run from a checkout print the right upgrade command instead (`uv tool upgrade coderag` / `git pull`).

## Building from source
```sh
uv sync --group build
packaging/build.sh        # dist/coderag/ (PyInstaller onedir, tree-sitter grammars and sqlite-vec bundled)
packaging/smoke.sh        # offline smoke test of the built binary
packaging/make-tarball.sh # dist/coderag-<version>-linux-<arch>.tar.gz + .sha256
```
The first build downloads the tree-sitter grammars (about 24 MB) into `build/tslp-cache`; the built app never downloads anything. CI builds on ubuntu-22.04 for an older glibc.

## Usage

Optional config: copy `contrib/config.example.toml` to `~/.config/coderag/config.toml` (or point `$CODERAG_CONFIG` at it). Every key is optional.

Start the embedder:

```sh
coderag embed-server --download-only   # fetch the model (~260 MB) into <data_dir>/models
coderag embed-server --print-cmd       # show the llama-server command and exit
coderag embed-server                   # run it (the process becomes llama-server)
```

Get `llama-server` if you don't have it (a prebuilt release into `~/.local/opt/llama.cpp`, found by `embed-server` without any config):

```sh
coderag llama-install                          # prebuilt; backend auto-detected (Vulkan if present, else CPU)
coderag llama-install --backend rocm           # vulkan | rocm | cuda | cpu
coderag llama-install --from-source            # clone, cmake and build under ~/.local/src (names missing tools, installs nothing)
coderag llama-install --prefix DIR --write-config   # elsewhere; sets [embed.server] binary in the config
```

If `llama-server` isn't on `PATH` or in the default location, set it in the config:

```toml
[embed.server]
binary = "~/path/to/llama.cpp/bin/llama-server"
```

To run it as a service, copy `contrib/coderag-embed.service` to `~/.config/systemd/user/` and run `systemctl --user enable --now coderag-embed.service` (`coderag` must be on the service's `PATH`). By default `llama-server` unloads the model after 5 minutes idle (`embed.server.sleep_idle_seconds = 300`; set `0` to keep it loaded) and reloads it automatically on the next embed request.

### Embedder backends and fallback

`[[embed.backends]]` lists the servers in order; the first one that answers is used and the others are fallbacks. Defaults: `llama-server` (`url = "auto"`, see below), LM Studio (`127.0.0.1:1234`, key from `$CODERAG_LMSTUDIO_API_KEY`) and Ollama (`127.0.0.1:11434`), each with the id its server uses for nomic-embed-text v1.5. A backend that is down or doesn't serve its model is skipped for a minute; the switch is logged. `embed.model` names the vectors in the index, so v1.5 from any backend counts as one model. The first time a fallback is used, its vector for a fixed probe text must match the one stored in the index (cosine 0.85 or more: a quantised copy of the same model passes, another model doesn't), otherwise it is refused for that index. `coderag status` lists every backend and the active one. The older `embed.urls` still works (all URLs share `embed.model`), but not together with `[[embed.backends]]`.

The embed server doesn't use a fixed port (8080 is often taken): with `embed.server.port = "auto"` (the default) `coderag embed-server` picks a random free port in 20000-60999 on first start, saves it in `<data_dir>/embed-server.port` and reuses it; it only picks a new one if the saved port is busy with something that isn't its own llama-server. A backend with `url = "auto"` means "the embed server's address" (host from `[embed.server]`, the saved port); it is skipped, and `coderag status` says "not started yet", until the server has started once. The indexer, watcher, search and MCP server only read the saved port. `embed.server.port = 8080` pins a port instead. `coderag status` shows the port in use.

Index repos (names under the projects root, or paths; `--all` for every git repo there):

```sh
coderag index MyRepo              # incremental: only changed files are re-chunked
coderag index MyRepo --fresh      # drop the index and rebuild (needed after changing the model)
coderag index --all --no-embed    # keyword index only, no embedder needed
coderag status
```

If the embed server is unreachable, `index` finishes the keyword index, records the chunks as pending and fills them in on a later run.

Keep everything current: `coderag watch` (needs the embedder for new vectors, not for keyword data). As a service, copy `contrib/coderag-watch.service` to `~/.config/systemd/user/` and run `systemctl --user enable --now coderag-watch.service`; it starts after `coderag-embed.service`.

### Ignoring projects and files

CodeRAG skips files matched by any of:

- `~/Projects/.coderagignore` (path configurable via `ignore_file` in `config.toml`), using standard `.gitignore` syntax relative to `projects_root`.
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

Search (all indexes, or one with `--repo`; the default mode is `lexical`):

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

### Benchmarks

`coderag bench embed` benchmarks an OpenAI-compatible `/v1/embeddings` backend: it samples code chunks from your repos, checks that near-duplicate code embeds closer than unrelated code, then measures texts/s across batch and concurrency settings. Build the shared sample once, then run a backend against it (the API key comes from `--key-env` or an `--env-file`):

```sh
coderag bench embed --build-sample ~/Projects/RepoA ~/Projects/RepoB   # once; writes bench/results/sample.jsonl
coderag bench embed --label lmstudio-nomic15 --base-url http://127.0.0.1:1234/v1 \
    --model text-embedding-nomic-embed-text-v1.5
```

Raw results — one `<date>-<label>.json` per run — land in `bench/results/`.

### MCP clients

`coderag mcp-install <client>` registers the stdio server (`coderag mcp`, by the absolute path of the running `coderag`) in the client's config: it merges only the `coderag` entry into the existing file, keeps a backup next to it (`<file>.coderag.bak`) and is safe to repeat. `--print` shows the snippet and target without writing; `--scope project` writes the project-level file where the client has one; `coderag mcp-install --list` lists the clients.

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

The server (`coderag mcp`, stdio) offers these tools:

| Tool | Use it for |
|---|---|
| `code_search(query, repo?, limit?)` | a known name or exact phrase; definitions first, then BM25 |
| `code_def(symbol, repo?, limit?)` | where a function, class, method or type is defined |
| `code_hybrid(question, repo?, limit?)` | a description or question; keyword + vector fusion |
| `code_status()` | indexes (files, chunks, vectors, pending, model, last run) and the embed server |

Each hit is `<repo>/<path>:<line> [<kind> <symbol>] (lines a-b)` followed by the passage (at most 40 lines) in a fenced block, under a header with the hit count and any degraded note.

---

### Notes

Built and maintained with the help of AI.
