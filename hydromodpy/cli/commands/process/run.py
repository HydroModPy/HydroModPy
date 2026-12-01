"""``hmp process run <id> <job>`` - run one process in a job folder.

The folder holds ``request.json``, which names the same process. The process
writes its outputs under ``outputs/``, then ``outcome.json``, and seals the
folder with ``manifest.json`` when it succeeded. The command ends with the exit
code of the outcome, and prints the errors of a failure on stderr.
"""

from __future__ import annotations

import argparse
import sys

from hydromodpy.cli.conventions import format_parser, verbosity_parser, workspace_parser
from hydromodpy.cli.exit_codes import exit_code_for
from hydromodpy.cli.output import emit

NAME: str = "run"
HELP: str = "Run one process in a job folder that holds request.json"


def register(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        NAME,
        help=HELP,
        parents=[workspace_parser(reads_none=True), format_parser(), verbosity_parser()],
        epilog="Examples:\n  hmp process run catchment-delineate job/",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("process_id", metavar="ID", help="Id of the process, from hmp process ls")
    parser.add_argument("job", metavar="JOB", help="Folder that holds request.json")
    parser.set_defaults(_handler=run)
    return parser


def run(args: argparse.Namespace) -> None:
    from hydromodpy.project.processes import run_process

    outcome = run_process(args.process_id, args.job, exit_code_for=exit_code_for)
    for warning in outcome.warnings:
        print(f"  warning: {warning}", file=sys.stderr)
    for error in outcome.errors:
        print(f"  {error.get('code')}: {error.get('detail')}", file=sys.stderr)

    def table() -> None:
        print(f"  {outcome.process_id} {outcome.process_version}  {outcome.status}")
        print(f"  job {outcome.job_id}")
        for output in outcome.outputs:
            print(f"  {output.id:<12} {output.path}")

    emit(args, "process run", outcome.to_document(), table=table)
    if outcome.exit_code:
        sys.exit(outcome.exit_code)
