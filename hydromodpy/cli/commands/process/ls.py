"""``hmp process ls`` - list the processes this build describes."""

from __future__ import annotations

import argparse

from hydromodpy.cli.conventions import format_parser, verbosity_parser, workspace_parser
from hydromodpy.cli.output import emit

NAME: str = "ls"
HELP: str = "List the processes, their version and their title"


def register(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        NAME,
        help=HELP,
        parents=[workspace_parser(reads_none=True), format_parser(), verbosity_parser()],
        epilog="Examples:\n  hmp process ls\n  hmp process ls --format json",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.set_defaults(_handler=run)
    return parser


def run(args: argparse.Namespace) -> None:
    from hydromodpy.schema.processes import read_index

    rows = [
        {"id": entry["id"], "version": entry["version"], "title": entry["title"]}
        for entry in read_index()["processes"]
    ]

    def table() -> None:
        width = max(len(row["id"]) for row in rows)
        for row in rows:
            print(f"  {row['id']:<{width}}  {row['version']:<7}  {row['title']}")

    emit(args, "process ls", rows, table=table)
