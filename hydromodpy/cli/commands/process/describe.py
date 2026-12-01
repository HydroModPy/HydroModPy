"""``hmp process describe <id>`` - print the description of one process.

The description is the file the wheel ships, written byte for byte: its inputs
as JSON Schema, its outputs, its errors with their exit codes, and what it
writes outside its job folder.
"""

from __future__ import annotations

import argparse
import sys

from hydromodpy.cli.conventions import verbosity_parser, workspace_parser

NAME: str = "describe"
HELP: str = "Print the description of one process, as JSON"


def register(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        NAME,
        help=HELP,
        parents=[workspace_parser(reads_none=True), verbosity_parser()],
        epilog="Examples:\n  hmp process describe catchment-delineate",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("process_id", metavar="ID", help="Id of the process, from hmp process ls")
    parser.set_defaults(_handler=run)
    return parser


def run(args: argparse.Namespace) -> None:
    from hydromodpy.schema.processes import read_description_text

    sys.stdout.write(read_description_text(args.process_id))
