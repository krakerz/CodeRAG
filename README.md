# CodeRAG

Local code search for the repos under `~/Projects`: keyword and meaning-based search over per-repo SQLite indexes, served to coding agents over MCP.

## Description

CodeRAG indexes each repo into its own SQLite file (tree-sitter chunks, FTS5, sqlite-vec vectors). Embeddings come from an OpenAI-compatible `/v1/embeddings` server; by default that is llama.cpp's `llama-server` running `nomic-embed-text-v1.5`, started by `coderag embed-server` on any GPU backend (Vulkan, ROCm, CUDA, Metal) or the CPU.

Status: early development. Done so far: project skeleton and config, the per-repo SQLite store, tree-sitter chunking, the embedding client and server launcher, indexing and the file watcher. Search and MCP serving are not implemented yet.

## Features

- `coderag embed-server` runs `llama-server` as the embedder: finds the binary, downloads the model on first use and starts it with tuned defaults.
- Works with any llama.cpp build, including self-built ones that keep their `libggml*` libraries next to the binary.
- A systemd user unit to keep the embedder running.
- `coderag index` builds or updates a repo's index: tree-sitter chunks, symbols and FTS5 first, then embeddings (unchanged files and chunks are never redone).
- `coderag watch` keeps all indexes current with inotify and catches up on start; embeddings that could not be computed (embedder down or busy) are retried every 5 minutes while keyword data stays usable.
- Ignore rules: `.gitignore` files, `.git/info/exclude`, a projects-root ignore file (`~/Projects/.coderagignore`, gitignore syntax, can exclude whole repos) and a built-in list (build output, dependency trees, binaries, files over 1 MB, secrets, lock files).
- `coderag status` shows every index (files, chunks, symbols, vectors, pending, model, last run) and whether the embed server answers.
- Other OpenAI-compatible embedders (e.g. LM Studio) work by changing `embed.urls`.

## Dependencies

### Runtime

- Python 3.12 or newer
- [uv](https://docs.astral.sh/uv/)
- [llama.cpp](https://github.com/ggml-org/llama.cpp) with its `llama-server` binary, built for any backend (Arch: the `llama-cpp` package; other distros: their llama.cpp package or a source build)

## Installation

```sh
uv tool install .   # puts `coderag` on your PATH
# or, for development:
uv sync
```

## Usage

Optional config: copy `contrib/config.example.toml` to `~/.config/coderag/config.toml` (or point `$CODERAG_CONFIG` at it). Every key is optional.

Start the embedder:

```sh
coderag embed-server --download-only   # fetch the model (~260 MB) into <data_dir>/models
coderag embed-server --print-cmd       # show the llama-server command and exit
coderag embed-server                   # run it (the process becomes llama-server)
```

If `llama-server` isn't on `PATH`, set it in the config:

```toml
[embed.server]
binary = "~/path/to/llama.cpp/bin/llama-server"
```

To run it as a service, copy `contrib/coderag-embed.service` to `~/.config/systemd/user/` and run `systemctl --user enable --now coderag-embed.service` (`coderag` must be on the service's `PATH`).

To use LM Studio instead, set `embed.urls`, `embed.model` and `embed.api_key_env` as shown in the commented block of the example config.

Index repos (names under the projects root, or paths; `--all` for every git repo there):

```sh
coderag index MyRepo              # incremental: only changed files are re-chunked
coderag index MyRepo --fresh      # drop the index and rebuild (needed after changing the model)
coderag index --all --no-embed    # keyword index only, no embedder needed
coderag status
```

If the embed server is unreachable, `index` finishes the keyword index, records the chunks as pending and fills them in on a later run.

Keep everything current: `coderag watch` (needs the embedder for new vectors, not for keyword data). As a service, copy `contrib/coderag-watch.service` to `~/.config/systemd/user/` and run `systemctl --user enable --now coderag-watch.service`; it starts after `coderag-embed.service`.

Roadmap: hybrid search and an MCP server.

---

### Notes

Built and maintained with the help of AI.
