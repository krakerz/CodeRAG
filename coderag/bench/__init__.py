"""Benchmark commands: `bench embed` (embedder throughput)."""

from __future__ import annotations

import argparse

from coderag.bench import embed


def add_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = subparsers.add_parser("bench", help="benchmark embedder throughput")
    sub = p.add_subparsers(dest="bench_command")
    embed.add_parser(sub)
    p.set_defaults(_bench_parser=p)
    return p


def run(args: argparse.Namespace) -> int:
    if args.bench_command == "embed":
        return embed.run(args)
    args._bench_parser.print_help()
    return 2
