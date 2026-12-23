"""The command line `hmp`, made from the verbs of `api/verbs.py`.

    hmp run project.toml --set model.K=2e-4
    hmp show runs/nancon water_table_depth -o json

The signature of a verb gives its options: what stands before the `*` is positional, the rest are
options, an option that takes a list may be repeated and a boolean is a flag. This file holds no rule about models. A refusal prints its one line,
`HMPY.Exxx: ...`, and the exit code is the one of its category.
"""

from __future__ import annotations

import argparse
import csv
import inspect
import io
import json
import sys
import types
import warnings
from collections.abc import Callable
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import Any, Union, get_args, get_origin, get_type_hints

from hydromodpy.call import LOCKFILE_NAME, MAX_DOWNLOAD_BYTES, Bounds, Call, Clock, profile_table
from hydromodpy.errors import HmpError, exit_code_for
from hydromodpy.events import heard, tell
from hydromodpy.screen import Screen, display, print_error, print_facts

OUTPUT_FORMS = ("table", "json", "csv")
"""The forms `printed` writes."""

WITH_LOGO = ("run", "calibrate", "campaign")
"""The verbs that open with the logo: the long ones."""


# -- from a signature to options --------------------------------------------------------------


def _described(annotation: Any) -> tuple[Any, str]:
    """The plain type of an argument, None left out, and the text that documents it."""
    text = ""
    if hasattr(annotation, "__metadata__"):
        text = " ".join(m for m in annotation.__metadata__ if isinstance(m, str))
        annotation = annotation.__origin__
    if get_origin(annotation) in (Union, types.UnionType):
        inner = [a for a in get_args(annotation) if a is not type(None)]
        annotation, more = _described(inner[0])
        text = text or more
    return annotation, text


def _add_argument(parser: argparse.ArgumentParser, parameter: inspect.Parameter, annotation: Any):
    name, default = parameter.name, parameter.default
    kind, text = _described(annotation)
    several = get_origin(kind) is list
    count = len(get_args(kind)) if get_origin(kind) is tuple else None
    kind = get_args(kind)[0] if several or count else kind
    if parameter.kind is not inspect.Parameter.KEYWORD_ONLY:
        needed = default is inspect.Parameter.empty
        nargs = {(True, True): "+", (True, False): "*", (False, False): "?"}.get((several, needed))
        given = {} if needed else {"default": None if several else default}
        if kind is int:
            given["type"] = int
        parser.add_argument(name, nargs=nargs, help=text, **given)
        return
    flag = f"--{name.replace('_', '-')}"
    if kind is bool:
        action = argparse.BooleanOptionalAction if default else "store_true"
        parser.add_argument(flag, dest=name, action=action, default=default, help=text)
    elif several:
        parser.add_argument(flag, dest=name, action="append", type=kind, default=None, help=text)
    else:
        parser.add_argument(flag, dest=name, nargs=count, type=kind, default=default, help=text)


def _add_common(parser: argparse.ArgumentParser, takes_call: bool) -> None:
    """The options every verb has, and the ones that bound a verb which reads or computes."""
    common = parser.add_argument_group("output")
    common.add_argument(
        "-o", "--output", choices=OUTPUT_FORMS, default="table", help="form of the result"
    )
    common.add_argument("-q", "--quiet", action="store_true", help="print the errors only")
    common.add_argument(
        "-v", "--verbose", action="store_true", help="print every line of the log, draw nothing"
    )
    common.add_argument(
        "--debug", action="store_true", help="print the whole traceback of an error"
    )
    if not takes_call:
        return
    bounds = parser.add_argument_group("bounds")
    bounds.add_argument("--data-root", help="folder of the data cache, the project when unset")
    bounds.add_argument("--allow-host", action="append", help="host a source may reach, none else")
    bounds.add_argument("--allow-root", action="append", help="folder a run may read, none else")
    bounds.add_argument("--offline", action="store_true", help="reach no host")
    bounds.add_argument("--frozen", action="store_true", help="read only what hydromodpy.lock pins")
    bounds.add_argument("--max-download-bytes", type=int, default=MAX_DOWNLOAD_BYTES)
    bounds.add_argument("--seconds", type=float, help="time the solvers may take in all")
    bounds.add_argument("--profile", action="store_true", help="print the time of each step")


def parser(verbs: dict[str, Callable]) -> argparse.ArgumentParser:
    """The parser of the command line, one command per verb."""
    from importlib.metadata import version

    top = argparse.ArgumentParser(prog="hmp", description="Catchment-scale groundwater models.")
    top.add_argument(
        "-V", "--version", action="version", version=f"hydromodpy {version('hydromodpy')}"
    )
    commands = top.add_subparsers(dest="verb", required=True, metavar="verb")
    for name, function in verbs.items():
        text = inspect.getdoc(function) or ""
        # one usage line: the options are listed below it, a wall of flags in the usage hides them
        command = commands.add_parser(
            name, usage=f"hmp {name} [-h] [options]", help=text.splitlines()[0], description=text
        )
        hints = get_type_hints(function, include_extras=True)
        parameters = inspect.signature(function).parameters
        for key, parameter in parameters.items():
            if key != "call":
                _add_argument(command, parameter, hints[key])
        _add_common(command, "call" in parameters)
    return top


# -- running a verb ---------------------------------------------------------------------------


def _root_of(args: argparse.Namespace) -> Path:
    """The project folder of a command: the one of its file, of its run, or the current one."""
    if getattr(args, "project", None):
        from hydromodpy.config.load import root_of

        path = Path(args.project).expanduser()
        return path if path.is_dir() else root_of(path)
    if getattr(args, "run", None):
        from hydromodpy.api.verbs import run_of

        return run_of(args.run).path.parent.parent
    if getattr(args, "session", None):
        return Path(args.session).expanduser().resolve().parent.parent
    return Path(getattr(args, "root", None) or ".")


def _call_of(args: argparse.Namespace) -> Call:
    """What the command may touch, from its options."""
    root = _root_of(args).resolve()
    data_root = Path(args.data_root).expanduser().resolve() if args.data_root else root
    hosts = frozenset() if args.offline else args.allow_host and frozenset(args.allow_host)
    roots = args.allow_root and (root, data_root, *(Path(r).resolve() for r in args.allow_root))
    return Call(
        root=root,
        data_root=data_root,
        bounds=Bounds(hosts, roots, args.max_download_bytes, seconds=args.seconds),
        lock=root / LOCKFILE_NAME if args.frozen else None,
        clock=Clock(on=args.profile),
        listeners=() if args.quiet else (display(plain=args.verbose),),
    )


def printed(result: Any, form: str) -> str:
    """A result as a table for a reader, or as JSON or CSV for a program."""
    frame = result if hasattr(result, "columns") else None
    if form == "json":
        if frame is not None:
            return frame.to_json(orient="records", date_format="iso", indent=2)
        return json.dumps(result, indent=2, default=str, ensure_ascii=False)
    if isinstance(result, str):
        return result.rstrip("\n")
    if frame is None and isinstance(result, list) and result and isinstance(result[0], dict):
        import pandas as pd

        frame = pd.DataFrame(result)
    if frame is not None:
        return frame.to_csv(index=False).rstrip() if form == "csv" else frame.to_string(index=False)
    if isinstance(result, dict):
        rows = [(k, v) for k, v in result.items() if v is not None]
        if form == "csv":
            text = io.StringIO()
            csv.writer(text, lineterminator="\n").writerows(rows)
            return text.getvalue().rstrip("\n")
        width = max((len(str(k)) for k, _ in rows), default=0)
        margin = "\n" + " " * (width + 2)
        return "\n".join(f"{k!s:<{width}}  {margin.join(_lines(v))}" for k, v in rows)
    return "\n".join(map(str, result)) if isinstance(result, list) else str(result)


def _lines(value: Any) -> list[str]:
    """A value of a table of facts, one line per entry when it holds several."""
    if isinstance(value, dict) and value:
        width = max(map(len, map(str, value)))
        return [f"{key!s:<{width}}  {said}" for key, said in value.items()]
    if isinstance(value, list) and value:
        return [str(one) for one in value]
    return [str(value)]


def _say_a_warning(message, category, filename, lineno, file=None, line=None, *, quiet=False):
    """A Python warning, of a library for instance: told to the run that plays, else one line.

    A user can do nothing about the old names a library uses, so these are not drawn. Python
    hides them, but flopy asks for all of them, in the whole process, when it is imported.
    """
    old = issubclass(category, (DeprecationWarning, PendingDeprecationWarning))
    if not (tell("detail" if old else "warning", str(message)) or old or quiet):
        print(f"warning: {message}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """Run the command line and give its exit code."""
    from hydromodpy.api.verbs import VERBS
    from hydromodpy.platform import terminate_as_interrupt

    known = parser(VERBS)
    try:
        import argcomplete

        argcomplete.autocomplete(known)
    except ImportError:
        pass  # completion is an extra of the shell, not of the models
    argv = list(sys.argv[1:] if argv is None else argv)
    warnings.showwarning = _say_a_warning
    debug = False
    try:
        try:
            args = known.parse_args(argv)
        except SystemExit as exit_request:  # `-V` and a bad usage print themselves
            return int(exit_request.code or 0)
        debug = args.debug
        listening = nullcontext()
        if args.quiet:
            warnings.showwarning = partial(_say_a_warning, quiet=True)
        verb = VERBS[args.verb]
        given = {k: getattr(args, k) for k in inspect.signature(verb).parameters if k != "call"}
        given = {k: v for k, v in given.items() if v is not None}
        if "call" in inspect.signature(verb).parameters:
            given["call"] = _call_of(args)
            for screen in given["call"].listeners:
                if isinstance(screen, Screen):
                    screen.logo = args.verb in WITH_LOGO
            listening = heard(given["call"])
        with terminate_as_interrupt(), listening:
            result = verb(**given)
        if not args.quiet:
            text = printed(result, args.output)
            is_facts = isinstance(result, dict) and args.output == "table"
            print_facts(text) if is_facts else print(text)
        if getattr(args, "profile", False):
            print(profile_table(given["call"].clock).to_string(index=False), file=sys.stderr)
        return 0
    except (HmpError, KeyboardInterrupt, OSError) as error:
        if debug:
            raise
        print_error(str(error) or "stopped", tuple(getattr(error, "__notes__", ())))
        return exit_code_for(error)


if __name__ == "__main__":
    sys.exit(main())
