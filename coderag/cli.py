from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from coderag.config import ConfigError, load_config
from coderag.embed_server import run as run_embed_server
from coderag.store import list_index_files

NOT_IMPLEMENTED = ("index", "watch", "search", "bench")


def _status() -> int:
    cfg = load_config()
    print(f"data dir: {cfg.data_dir}")
    files = list_index_files(cfg.data_dir) if cfg.data_dir.is_dir() else []
    if not files:
        print("no indexes")
    for f in files:
        version = "?" if f.schema_version is None else str(f.schema_version)
        print(f"{f.path.name}\t{f.size} bytes\tschema v{version}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="coderag", description="Local code RAG.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in NOT_IMPLEMENTED:
        sub.add_parser(name, help=f"{name} (not implemented yet)")
    sub.add_parser("status", help="list index files in the data dir")
    es = sub.add_parser("embed-server", help="run llama-server as the embedder")
    es.add_argument("--download-only", action="store_true", help="fetch the model and exit")
    es.add_argument("--print-cmd", action="store_true", help="print the command and exit")
    args = parser.parse_args(argv)
    if args.command in NOT_IMPLEMENTED:
        print(f"coderag {args.command}: not implemented yet", file=sys.stderr)
        return 2
    try:
        if args.command == "embed-server":
            return run_embed_server(
                load_config(), download_only=args.download_only, print_cmd=args.print_cmd
            )
        return _status()
    except ConfigError as e:
        print(f"coderag: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
