# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.9.1] - 2026-12-31

### Fixed
- `install.sh` keeps a symlinked `~/.local/opt/coderag` and updates the folder it leads to
- The Linux build uses the same tree-sitter grammars as macOS and Windows; it could silently pick up newer ones

### Changed
- Tree-sitter grammars updated to language pack 2.4.0, which finds classes and methods in some C# files it missed before

## [0.9.0] - 2026-12-22

### Added
- `coderag prune [--excluded] [--dry-run]` removes indexes whose project folder no longer exists (and optionally ignored repos)
- `coderag watch` auto-prunes indexes for removed project folders on startup and when deleted live

### Changed
- Auto-discovery now indexes non-git folders under the projects root by default, skipping hidden folders and `.coderagignore` entries

## [0.8.0] - 2026-12-22

### Added
- Every search (MCP tools and `coderag search`) is logged to `query-log.jsonl` in the data dir; `query_log = false` turns it off
- `coderag gain [--days N] [--repo R] [--misses] [--json]` shows the hit rate, per-tool and per-repo tables, a daily hit/miss graph and the estimated token savings
- Non-blocking daily update check: `coderag status` shows `update available: X (you have Y)` with how to update, and `index`, `search` and `gain` print it on a terminal once a day per version
- `coderag watch` checks in the background and, with `notify = "desktop"`, sends one desktop notification per new version
- `[update]` config: `check = "daily" | "weekly" | "off"`, `notify = "cli" | "desktop" | "off"`; `CODERAG_NO_UPDATE_CHECK` or `CI` disables the check

### Changed
- `coderag update` and `install.sh` say that running MCP servers need a reconnect, and on Linux list the stale `coderag mcp` processes

### Fixed
- A running MCP server now tells the agent to reconnect after `coderag update` replaced the install, instead of failing with a raw zlib error

## [0.7.0] - 2026-12-22

### Added
- `coderag mcp --http [--host] [--port] [--allow-host NAME]` serves the MCP tools over Streamable HTTP at `/mcp` (default `127.0.0.1:8184`), with Host-header protection and extra allowed hosts for Docker clients

## [0.6.0] - 2026-12-22

### Added
- Windows x86_64 and macOS arm64 release builds, with `install.ps1` for Windows and macOS support in `install.sh`
- `coderag service install|uninstall|start|stop|restart|status` runs the embed server and the watcher as background services (systemd, launchd or Task Scheduler)
- `coderag llama-install` downloads Windows builds of llama-server (CPU, Vulkan, CUDA with its runtime, ROCm)
- `coderag update` updates Windows and macOS installs
- `coderag init` sets up the projects root (the folder that `index --all` and the watcher use), by prompt or `--projects-root`

### Changed
- On Windows the config lives in `%APPDATA%\coderag` and the indexes in `%LOCALAPPDATA%\coderag`; Linux and macOS paths are unchanged
- `install.sh` points to `coderag service install` for setting up the services
- The ignore file follows the projects root (`<projects_root>/.coderagignore`) unless `ignore_file` is set; the install scripts start with `coderag init`

## [0.5.0] - 2026-12-17

### Added
- `coderag bench embed` benchmarks an OpenAI-compatible `/v1/embeddings` backend: builds a shared sample of code chunks from your repos, sanity-checks that near-duplicate code embeds closer than unrelated code, then measures texts/s across batch and concurrency settings with CPU/GPU load; raw results land in `bench/results/`

### Removed
- The xerj replay benchmark and its dev scripts (`bench/replay_xerj.py`, `bench/embed_bench.py`); xerj is no longer in use, and the embed benchmark now ships as part of the program

## [0.4.1] - 2026-12-17

### Fixed
- The embedder no longer keeps every too-large input text in memory to dedupe its warning (constant memory per distinct text in the long-running watcher)
- Cached-vector lookups during embedding run as batched queries instead of one per text
- Definition search caps how many same-named symbols a tier fetches, so common names no longer scan and materialize every match

## [0.4.0] - 2026-12-12

### Added
- `coderag embed-server` unloads the embedding model after 5 minutes idle by default (`embed.server.sleep_idle_seconds`, `0` to disable) and reloads it on demand
- `install.sh` and `coderag update` refresh systemd user units and run `systemctl --user daemon-reload` automatically

## [0.3.0] - 2026-12-12

### Added
- `coderag status` renders a formatted terminal dashboard with a summary card, embedding progress bar, backend status indicators, and an aligned per-repo table (`--plain`, `--json`, `--sort`, `--color`/`--no-color`)

## [0.2.0] - 2026-12-11

### Added
- `coderag mcp-install <client>` sets up the MCP server in Claude Code, Codex, OpenCode, Gemini CLI, Antigravity (agy), Cursor, VS Code, Claude Desktop or any other client (`--list`, `--print`, `--scope`)
- The embed server uses a random free port, saved in the data directory and reused, instead of 8080
- A backend with `url = "auto"` follows the embed server's port; `coderag status` shows the port

### Changed
- Search demotes test files (and changelogs in hybrid mode) unless the query asks for them, ranks primary definitions above `impl` blocks, and filters qualified symbol lookups by their qualifier

### Fixed
- `coderag embed-server` and other child processes no longer inherit the bundled app's library path
- `coderag status` reports an embedding backend that rejects the API key instead of showing it as up
- Class and container definition results show up to 40 lines of the body instead of only the header chunk

## [0.1.0] - 2026-12-11

### Added
- Per-repo SQLite indexes with tree-sitter chunks, a symbol table, full-text search and vectors
- Chunking and symbol extraction for Rust, Python, TS/JS, C#, Dart, Kotlin, Go, Shell, Lua, QML and C/C++
- `coderag index` with incremental reindexing, `--fresh` and `--no-embed`
- `coderag watch` keeps indexes current and picks up new repos
- Ignore rules from `.gitignore`, `~/Projects/.coderagignore` and a built-in junk and secrets list
- Batched embeddings client with result cache, retries and fallback backends
- Embedder fallback from `llama-server` to LM Studio or Ollama, each with its own model id, and `coderag status` shows which one is active
- `coderag llama-install` downloads the prebuilt `llama-server` (Vulkan, ROCm, CUDA, CPU, macOS) or builds it from source
- `coderag embed-server` runs llama.cpp `llama-server` with nomic-embed-text-v1.5 and downloads the model on first use
- `coderag search` with definition-first keyword, definition, semantic and hybrid modes
- MCP server (`coderag mcp`) with `code_search`, `code_def`, `code_hybrid` and `code_status` tools
- `coderag status` shows per-repo index counts, pending embeddings and embed server state
- systemd user units for the embed server and the watcher
- Standalone Linux build: a tarball with `install.sh` installs `coderag` to `~/.local/opt/coderag` without Python or uv
- `coderag update` installs the latest published release, with `--check` and `--yes`
- `coderag --version`
