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
import re
import sys
import types
import warnings
from collections.abc import Callable
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import Any, NoReturn, Union, get_args, get_origin, get_type_hints

from hydromodpy.call import LOCKFILE_NAME, MAX_DOWNLOAD_BYTES, Bounds, Call, Clock, profile_table
from hydromodpy.errors import HmpError, UsageError, exit_code_for
from hydromodpy.events import heard, tell
from hydromodpy.screen import Screen, display, print_error, print_facts

OUTPUT_FORMS = ("table", "json", "csv")
"""The forms `printed` writes."""

WITH_LOGO = ("run",)
"""The verbs that open with the logo: the long ones."""

REPLACED = {
    "calibrate": 'write mode = "calibration" in [run] and use `hmp run`',
    "campaign": "`hmp run` plays every site of [sites]",
    "spinup": 'write mode = "spinup" in [run] and use `hmp run`',
    "overview": 'write mode = "prepare" in [run], report = true in [figures], and use `hmp run`',
}
"""Command of an older version -> what to do now. The file says what is played."""


# -- from a signature to options --------------------------------------------------------------


def _described(annotation: Any) -> tuple[Any, str]:
    """The plain type of an argument, None left out, and the text that documents it.

    Parameters
    ----------
    annotation : Any
        Annotation of a verb argument, which may carry `Annotated` texts or allow None. Set in
        `cli.main.parser`.

    Returns
    -------
    kind : Any
        Plain type of the argument, None left out.
    text : str
        Text that documents it, empty when there is none.
    """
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
    """Add the argument or the option that one parameter of a verb gives.

    Parameters
    ----------
    parser : argparse.ArgumentParser
        Parser of the verb. Set in `cli.main.parser`.
    parameter : inspect.Parameter
        Parameter of the signature of the verb. Set in `cli.main.parser`.
    annotation : Any
        Type hint of the parameter, with its `Annotated` texts. Set in `cli.main.parser`.
    """
    name, default = parameter.name, parameter.default
    kind, text = _described(annotation)
    several = get_origin(kind) is list
    count = len(get_args(kind)) if get_origin(kind) is tuple else None
    kind = get_args(kind)[0] if several or count else kind
    if parameter.kind is not inspect.Parameter.KEYWORD_ONLY:
        needed = default is inspect.Parameter.empty
        nargs = {(True, True): "+", (True, False): "*", (False, False): "?"}.get((several, needed))
        given = {} if needed else {"default": list(default) if several else default}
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
        shown = {} if count is None else {"metavar": ("FIRST", "LAST")}
        parser.add_argument(
            flag, dest=name, nargs=count, type=kind, default=default, help=text, **shown
        )


def _add_common(parser: argparse.ArgumentParser, takes_call: bool) -> None:
    """The options every verb has, and the ones that bound a verb which reads or computes.

    Parameters
    ----------
    parser : argparse.ArgumentParser
        Parser of the verb. Set in `cli.main.parser`.
    takes_call : bool
        True when the verb takes a `call`, which adds the options that bound it. Set in
        `cli.main.parser`.
    """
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


class _Parser(argparse.ArgumentParser):
    """The parser of argparse, whose refusals are errors of HydroModPy, so `-o json` shows them."""

    def error(self, message: str) -> NoReturn:
        """Refuse a command line, its usage first.

        Parameters
        ----------
        message : str
            What is wrong, in the words of argparse.

        Raises
        ------
        UsageError
            Always.
        """
        self.print_usage(sys.stderr)
        raise UsageError(f"{self.prog}: {message}", code="E001")


def parser(verbs: dict[str, Callable]) -> argparse.ArgumentParser:
    """The parser of the command line, one command per verb.

    Parameters
    ----------
    verbs : dict[str, Callable]
        Verb functions by name, such as `VERBS` of `api/verbs.py`.

    Returns
    -------
    argparse.ArgumentParser
        Parser of `hmp`.
    """
    from importlib.metadata import version

    top = _Parser(prog="hmp", description="Catchment-scale groundwater models.")
    top.add_argument(
        "-V", "--version", action="version", version=f"hydromodpy {version('hydromodpy')}"
    )
    commands = top.add_subparsers(dest="verb", required=True, metavar="verb")
    for name, function in verbs.items():
        # the options below say what the NumPy sections of the docstring say
        text = re.split(r"\n\n(?:Parameters|Returns|Raises)\n-", inspect.getdoc(function) or "")[0]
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
    """The project folder of a command: the one of its file, of its run, or the current one.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed arguments of the command line. Set in `cli.main.main`.

    Returns
    -------
    Path
        Project folder.
    """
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
    """What the command may touch, from its options.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed arguments of the command line. Set in `cli.main.main`.

    Returns
    -------
    Call
        Call of the command.
    """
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
    """A result as a table for a reader, or as JSON or CSV for a program.

    Parameters
    ----------
    result : Any
        What a verb returns, such as a table, a dict, a list or a text. Set in `cli.main.main`.
    form : str
        One of "table", "json" or "csv", from the `-o` option. Set in `cli.main.main`.

    Returns
    -------
    str
        Text to print.
    """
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
    """A value of a table of facts, one line per entry when it holds several.

    Parameters
    ----------
    value : Any
        One value of a table of facts. Set in `cli.main.printed`.

    Returns
    -------
    list[str]
        Its lines.
    """
    if isinstance(value, dict) and value:
        width = max(map(len, map(str, value)))
        return [f"{key!s:<{width}}  {said}" for key, said in value.items()]
    if isinstance(value, list) and value and all(isinstance(one, dict) for one in value):
        import pandas as pd

        return pd.DataFrame(value).to_string(index=False).splitlines()
    if isinstance(value, list) and value:
        return [str(one) for one in value]
    return [str(value)]


def _say_a_warning(message, category, filename, lineno, file=None, line=None, *, quiet=False):
    """A Python warning, of a library for instance: told to the run that plays, else one line.

    A user can do nothing about the old names a library uses, so these are not drawn. Python
    hides them, but flopy asks for all of them, in the whole process, when it is imported.

    Parameters
    ----------
    message : Warning | str
        Warning message.
    category : type[Warning]
        Class of the warning.
    filename : str
        File that raised it, unused.
    lineno : int
        Line that raised it, unused.
    file : TextIO | None, optional
        Stream of the Python warning, unused.
    line : str | None, optional
        Source line of the Python warning, unused.
    quiet : bool, optional
        True to print nothing when no run hears the warning.
    """
    old = issubclass(category, (DeprecationWarning, PendingDeprecationWarning))
    if not (tell("detail" if old else "warning", str(message)) or old or quiet):
        print(f"warning: {message}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """Run the command line and give its exit code.

    Parameters
    ----------
    argv : list[str] | None, optional
        Arguments of the command line, `sys.argv[1:]` when None.

    Returns
    -------
    int
        Exit code, 0 on success.
    """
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
    debug = "--debug" in argv
    # read before the parser, because a command line it refuses is told in JSON too
    as_json = re.search(r"(^|\n)(-o|--output)[\n=]?json(\n|$)", "\n".join(argv)) is not None
    try:
        if argv and argv[0] in REPLACED:
            raise UsageError(f"there is no `hmp {argv[0]}`: {REPLACED[argv[0]]}", code="E001")
        if argv[:1] == ["run"] and any(one.partition("=")[0] == "--until" for one in argv):
            raise UsageError(
                'there is no `--until`: write mode = "prepare" and until in [run]', code="E001"
            )
        try:
            args = known.parse_args(argv)
        except SystemExit as exit_request:  # `-V` and `--help` print themselves
            return int(exit_request.code or 0)
        debug, as_json = args.debug, args.output == "json"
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
        if as_json:  # the program that asked for JSON reads the standard output
            said = {"error": str(error) or "stopped", "exit_code": exit_code_for(error)}
            print(json.dumps(said, indent=2, ensure_ascii=False))
        print_error(str(error) or "stopped", tuple(getattr(error, "__notes__", ())))
        return exit_code_for(error)


if __name__ == "__main__":
    sys.exit(main())
