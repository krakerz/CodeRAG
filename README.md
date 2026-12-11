# CodeRAG

Local code search for the repos under `~/Projects`: keyword and meaning-based search over per-repo SQLite indexes, served to coding agents over MCP.

## Description

CodeRAG indexes each repo into its own SQLite file (tree-sitter chunks, FTS5, sqlite-vec vectors). Embeddings come from an OpenAI-compatible `/v1/embeddings` server; by default that is llama.cpp's `llama-server` running `nomic-embed-text-v1.5`, started by `coderag embed-server` on any GPU backend (Vulkan, ROCm, CUDA, Metal) or the CPU.

Status: early development. Done so far: project skeleton and config, the per-repo SQLite store, the embedding server launcher, and the embedder benchmark. Indexing, search and MCP serving are not implemented yet.

## Features

- `coderag embed-server` runs `llama-server` as the embedder: finds the binary, downloads the model on first use and starts it with tuned defaults.
- Works with any llama.cpp build, including self-built ones that keep their `libggml*` libraries next to the binary.
- A systemd user unit to keep the embedder running.
- `coderag status` lists the index files in the data dir.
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

Roadmap: indexing, hybrid search, a file watcher and an MCP server.

---

### Notes

Built and maintained with the help of AI.
