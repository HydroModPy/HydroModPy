"""`hmp run project.toml` does `run(load("project.toml"))`. `hmp check` loads only.

A refusal prints its one line `HMPY.Exxx: ...` and exits with the code of its category.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from hydromodpy.errors import HmpError


def parser() -> argparse.ArgumentParser:
    """The arguments of `hmp`."""
    p = argparse.ArgumentParser(prog="hmp", description="Catchment-scale groundwater models.")
    sub = p.add_subparsers(dest="command", required=True)
    for name, text in (
        ("run", "run a project file"),
        ("check", "load and validate a project file"),
    ):
        c = sub.add_parser(name, help=text)
        c.add_argument("project", type=Path, help="the project TOML file")
        c.add_argument(
            "--overlay",
            action="append",
            default=[],
            type=Path,
            help="a TOML file merged over the project",
        )
        c.add_argument(
            "--set", dest="sets", action="append", default=[], help="key.path=value, a TOML value"
        )
    return p


def main(argv: list[str] | None = None) -> int:
    """Run the command line and return its exit code."""
    args = parser().parse_args(argv)
    try:
        if args.command == "check":
            from hydromodpy.config.load import load

            load(args.project, tuple(args.overlay), tuple(args.sets))
            print(f"{args.project}: valid")
            return 0
        from hydromodpy.pipeline.run import run_file
        from hydromodpy.platform import bootstrap_proj

        bootstrap_proj()  # the one write of the environment, before any run starts
        result = run_file(args.project, tuple(args.overlay), tuple(args.sets))
        print(result.folder)
        return 0
    except HmpError as error:
        print(error, file=sys.stderr)
        return error.exit_code


if __name__ == "__main__":
    sys.exit(main())
