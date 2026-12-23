"""From a name and its arguments to a figure on disk.

A figure is a function whose first argument is what it draws: a `run`, a calibration `session`, or the
`sites` table of a campaign. The other arguments are its options, and `options_class` reads them in the
signature: one type and one sentence each, with `expert(...)` or `dev(...)` beside them for the level,
the unit and the bounds. So a project file is refused before the solve when it misspells an option, and
a new figure needs no other declaration than its line in `FIGURES`. The argument `style` is not an
option of one figure: it is `[figures.style]`, the same for all.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable, Mapping
from datetime import date
from functools import cache
from pathlib import Path
from typing import Annotated, Any, get_args, get_origin

import pandas as pd
from matplotlib.figure import Figure
from pydantic import Field, ValidationError, create_model

from hydromodpy.calibration.journal import Session
from hydromodpy.errors import DisplayError, nearest
from hydromodpy.options import Options
from hydromodpy.runs.run import Run

from . import FIGURES
from .theme import Style, style_of

SAVED_AS = ("png", "svg", "pdf")
"""The files a drawn figure is saved in. A figure of plotly is always an HTML page."""


def figure_named(name: str) -> Callable[..., Any]:
    """The function that draws a figure.

    Parameters
    ----------
    name : str
        Name of the figure in FIGURES.

    Returns
    -------
    Callable[..., Any]
        Function that draws the figure.

    Raises
    ------
    DisplayError
        When no figure has this name.
    """
    if name not in FIGURES:
        raise DisplayError(f"no figure {name!r}{nearest(name, FIGURES)}", code="E701")
    return FIGURES[name]


def subject_of(name: str) -> str:
    """What a figure draws: `run`, `session` or `sites`.

    Parameters
    ----------
    name : str
        Name of the figure in FIGURES.

    Returns
    -------
    str
        "run", "session" or "sites", the name of the first argument of the figure.
    """
    return next(iter(inspect.signature(figure_named(name)).parameters))


@cache
def options_class(name: str) -> type[Options]:
    """The options of a figure, read in the signature of its function.

    Parameters
    ----------
    name : str
        Name of the figure in FIGURES.

    Returns
    -------
    type[Options]
        Options class built from the signature of the figure, without `style`.
    """
    function = figure_named(name)
    _, *options = inspect.signature(function, eval_str=True).parameters.values()
    fields = {}
    for option in options:
        if option.name == "style":
            continue
        kind, says = option.annotation, ""
        if get_origin(kind) is Annotated:
            kind, says, *bounds = get_args(kind)
            kind = Annotated[kind, *bounds] if bounds else kind
        default = ... if option.default is inspect.Parameter.empty else option.default
        fields[option.name] = (kind, Field(default, description=says))
    return create_model(
        f"{name.title().replace('_', '')}Figure",
        __base__=Options,
        __doc__=(inspect.getdoc(function) or name).splitlines()[0],
        **fields,
    )


def options_of(name: str, given: Mapping[str, Any]) -> Options:
    """The options of a figure, checked against its signature.

    Parameters
    ----------
    name : str
        Name of the figure in FIGURES.
    given : Mapping[str, Any]
        Options to check, by name, a bare date of TOML being accepted. Set in
        `config.figures.FiguresOptions._known_figures_and_options` or `figures.request.draw`.

    Returns
    -------
    Options
        Checked options of the figure.

    Raises
    ------
    DisplayError
        When an option is unknown or its value is refused.
    """
    known = options_class(name)
    try:
        return known(**{key: _written(value) for key, value in given.items()})
    except ValidationError as error:
        first = error.errors()[0]
    key = str(first["loc"][0]) if first["loc"] else ""
    if first["type"] == "extra_forbidden":
        said = f"no option {key!r}{nearest(key, known.model_fields)}"
    else:
        said = f"{key}: {first['msg']}"
    raise DisplayError(f"{name}: {said}", code="E700")


def _written(value: Any) -> Any:
    """A bare date of TOML as the text an option reads.

    Parameters
    ----------
    value : Any
        Value of an option, possibly a list. Set in `figures.request.options_of`.

    Returns
    -------
    Any
        Same value, each date written as ISO text.
    """
    if isinstance(value, list):
        return [_written(one) for one in value]
    return value.isoformat() if isinstance(value, date) else value


def catalogue(subject: Any = None) -> pd.DataFrame:
    """The figures there are, with the first line of their help, or the ones that draw `subject`.

    Parameters
    ----------
    subject : Any, optional
        Run, session or sites table whose figures are listed, None for all of them. Set in
        `api.verbs.figure`.

    Returns
    -------
    pd.DataFrame
        Columns `figure`, `draws` and `shows`, one row per figure.
    """
    kind = None if subject is None else kind_of(subject)
    rows = [
        {"figure": name, "draws": subject_of(name), "shows": options_class(name).__doc__}
        for name in FIGURES
        if kind in (None, subject_of(name))
    ]
    return pd.DataFrame(rows, columns=["figure", "draws", "shows"])


def kind_of(subject: Any) -> str:
    """What a subject is for a figure: `run`, `session` or `sites`.

    Parameters
    ----------
    subject : Any
        What a figure draws.

    Returns
    -------
    str
        "run" for a run, "session" for a calibration session, "sites" for anything else.
    """
    if isinstance(subject, Run):
        return "run"
    return "session" if isinstance(subject, Session) else "sites"


def draw(
    name: str,
    subject: Any,
    options: Mapping[str, Any] | None = None,
    *,
    style: Style | None = None,
) -> Any:
    """The figure `name` of a run, a session or a sites table, with its options checked.

    `style` is the look of the figures. A figure that takes no `style` argument keeps its own.

    Parameters
    ----------
    name : str
        Name of the figure in FIGURES.
    subject : Any
        Run, calibration session or sites table that the figure draws.
    options : Mapping[str, Any] | None, optional
        Options of the figure by name, None for the defaults.
    style : Style | None, optional
        Look of the figures, None for the default one. A figure that takes no `style` argument keeps
        its own. From `FiguresOptions.style` or `api.verbs._look_of`.

    Returns
    -------
    Any
        Drawn figure.

    Raises
    ------
    DisplayError
        When the figure is unknown, draws another subject or an option is refused.
    """
    kind = subject_of(name)
    if kind_of(subject) != kind:
        article = {"run": "a run", "session": "a calibration session", "sites": "a table of sites"}
        raise DisplayError(f"{name} draws {article[kind]}", code="E700")
    known = options_of(name, options or {})
    given = {key: getattr(known, key) for key in known.model_fields_set}
    function = figure_named(name)
    if style is not None and "style" in inspect.signature(function).parameters:
        given["style"] = style
    return function(subject, **given)


def write(figure: Any, path: Path, formats: Iterable[str] = ("png",)) -> list[Path]:
    """Save a figure under `path`, one file per format, and give the files.

    Parameters
    ----------
    figure : Any
        Drawn figure, of matplotlib or of plotly. From `figures.request.draw` or set in
        `pipeline.overview.overview`.
    path : Path
        Path of the files without their suffix. Set in `pipeline.figures.draw_asked` or
        `pipeline.overview.overview`.
    formats : Iterable[str], optional
        Suffixes of the files of a matplotlib figure. A plotly figure is always an HTML page. From
        `FiguresOptions.formats` or set in `pipeline.overview.overview`.

    Returns
    -------
    list[Path]
        Files written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(figure, Figure):  # an interactive figure of plotly
        page = path.with_name(path.name + ".html")
        figure.write_html(page, include_plotlyjs=True)
        return [page]
    files = [path.with_name(f"{path.name}.{form}") for form in formats]
    for file in files:
        figure.savefig(file, dpi=style_of(figure).print_dpi)
    return files
