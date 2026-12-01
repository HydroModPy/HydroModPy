"""``hmp process`` family - the processes this build runs in a job directory.

A process takes one folder that holds ``request.json`` and seals what it
produced there. The id, the request and the outputs of each process are
described in ``hydromodpy/schema/processes/``.

Sub-actions:

- ``hmp process ls``: list the processes, their version and their title.
- ``hmp process describe <id>``: print the description of one process, as JSON.
- ``hmp process run <id> <job>``: run one process in a job folder.
"""

from __future__ import annotations

import argparse

from hydromodpy.cli.commands.process import describe, ls, run
from hydromodpy.cli.conventions import add_action_subparsers

NAME: str = "process"
HELP: str = "Processes run by id in a job folder, for outside tools"

ACTIONS = (
    ls,
    describe,
    run,
)


def register(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(NAME, help=HELP)
    sub = add_action_subparsers(parser)
    for action in ACTIONS:
        action.register(sub)
    return parser


__all__ = (
    "NAME",
    "HELP",
    "ACTIONS",
    "register",
)
