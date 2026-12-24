"""Draw what `[figures]` asks, once a run, a calibration or a campaign is complete.

The first argument of a figure says what it draws: `run` a sealed run, which may be one a calibration
or a campaign kept, `session` a calibration, `sites` the table of a campaign. All of them come after
the numbers are written. The files go in `figures/` of the folder of the
subject. They are not part of the seal: a figure is drawn again from the results at any time, so the
same project with another `[figures]` draws and does not solve.

A figure that fails never touches the numbers. It gives a warning, or an error with
`[figures] on_error = "raise"`, and the run stays complete in both cases.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from hydromodpy.call import Call
from hydromodpy.config.figures import FiguresOptions
from hydromodpy.errors import DisplayError, HmpError
from hydromodpy.events import count, doing, note, warn
from hydromodpy.pipeline.prepare import Prepared
from hydromodpy.runs.export import reaches
from hydromodpy.runs.run import Run


def draw_asked(
    asked: FiguresOptions, kind: Literal["run", "session", "sites"], subject: Any, folder: Path
) -> list[Path]:
    """Draw the figures of a project whose subject is `kind`, and give their files.

    Parameters
    ----------
    asked : FiguresOptions
        Figures to draw, their style and formats, from `[figures]`.
    kind : Literal['run', 'session', 'sites']
        What the subject is: a run, a calibration session or the table of the sites.
    subject : Any
        The run, the session or the table that the figures draw.
    folder : Path
        Folder of the figures.

    Returns
    -------
    list[Path]
        Files written, empty when `[figures]` draws nothing.
    """
    if not asked.draw:
        return []
    # matplotlib is imported by a project with figures only
    from hydromodpy.figures.request import draw, subject_of, write

    files = []
    for k, (name, table) in enumerate(asked.draw.items()):
        note(name)
        count(k, len(asked.draw), f"{k} of {len(asked.draw)} figures")
        figure = table.get("figure", name)
        if subject_of(figure) != kind:
            continue
        options = {key: value for key, value in table.items() if key != "figure"}
        try:
            drawn = draw(figure, subject, options, style=asked.style)
            files += write(drawn, folder / name, asked.formats)
        except Exception as error:  # noqa: BLE001 - the numbers are written, a drawing cannot lose them
            failure = _failure(name, error)
            if asked.on_error == "raise":
                raise failure from error
            warn(str(failure))
    return files


def write_report(asked: FiguresOptions, subject: Any, folder: Path) -> list[Path]:
    """Write the page of `[figures] report`, and give its file.

    Parameters
    ----------
    asked : FiguresOptions
        Figures and style of the report, from `[figures]`.
    subject : Any
        What the report is about.
    folder : Path
        Folder where `report.html` is written.

    Returns
    -------
    list[Path]
        The report file alone, empty when no report is asked or it failed.
    """
    if not asked.report:
        return []
    from hydromodpy.figures.report import report, stopped_after

    if isinstance(subject, Run) and stopped_after(subject):
        return []  # `draw_site` wrote it while the data were at hand

    note("report")
    try:
        return [report(subject, folder / "report.html", also=asked.draw, style=asked.style)]
    except Exception as error:  # noqa: BLE001 - the numbers are written, a page cannot lose them
        failure = _failure("report", error)
        if asked.on_error == "raise":
            raise failure from error
        warn(str(failure))
        return []


def draw_site(asked: FiguresOptions, done: Run, prepared: Prepared, call: Call) -> None:
    """Write the page of a run that stopped before the solve, from the site and the data at hand.

    Parameters
    ----------
    asked : FiguresOptions
        Style of the figures and whether a report is asked, from `[figures]`.
    done : Run
        Complete run.
    prepared : Prepared
        Its site and its data. Set in `pipeline.run.run`.
    call : Call
        Bounds and clock of the run.
    """
    if not asked.report:
        return
    from hydromodpy.figures.report import site_report

    step = prepared.step
    data, refused = ({}, {}) if step is None else (step.loaded, step.refused)
    with doing(call, "report"):
        try:
            files = site_report(
                done,
                prepared.site,
                data,
                refused=refused,
                also=asked.draw,
                formats=asked.formats,
                style=asked.style,
                options=asked.site,
            )
            note(f"files: {len(files)}")
        except Exception as error:  # noqa: BLE001 - the run is written, a page cannot lose it
            failure = _failure("report", error)
            if asked.on_error == "raise":
                raise failure from error
            warn(str(failure))


def draw_run(asked: FiguresOptions, done: Run, call: Call) -> None:
    """Draw the figures of a complete run, then its report.

    In a run cut in windows, each window draws the times it holds, and the report is the one of the
    last window.

    Parameters
    ----------
    asked : FiguresOptions
        Figures and report to draw, from `[figures]`.
    done : Run
        Complete run.
    call : Call
        Bounds and clock of the run.
    """
    if not (asked.draw or (asked.report and not done.manifest()["facts"].get("until"))):
        return  # the page of a run that stopped is the one of `draw_site`
    parts = done.chain()
    drawn: list[dict[str, Any]] = [{} for _ in parts]
    for name, table in asked.draw.items():
        held = [_within(part, table) if len(parts) > 1 else table for part in parts]
        if all(one is None for one in held):
            held[-1] = table  # no window holds the date: the last one says so
        for tables, one in zip(drawn, held, strict=True):
            tables |= {} if one is None else {name: one}
    with doing(call, "figures"):
        files = []
        for part, tables in zip(parts, drawn, strict=True):
            held = asked.model_copy(update={"draw": tables})
            files += draw_asked(held, "run", part, part.path / "figures")
        files += write_report(asked, done, done.path / "figures")
        note(f"files: {len(files)}")


def _within(part: Run, table: dict[str, Any]) -> dict[str, Any] | None:
    """A figure with the times a window holds, None when it holds none of them.

    Parameters
    ----------
    part : Run
        One window of a run. Set in `pipeline.figures.draw_run`.
    table : dict[str, Any]
        Table of one figure, from `[figures]`.

    Returns
    -------
    dict[str, Any] | None
        The table with the times the window holds, None when it holds none.
    """
    time, period = table.get("time"), table.get("period")
    try:
        if isinstance(time, list):
            held = [one for one in time if reaches(part, one)]
            return table | {"time": held} if held else None
        return table if reaches(part, time, period) else None
    except ValueError:  # it is no date: the figure refuses it, in its own words
        return table


def _failure(name: str, error: Exception) -> DisplayError:
    """The refusal of a figure, or the failure of the library that draws it.

    Parameters
    ----------
    name : str
        Name of the figure.
    error : Exception
        Exception raised while drawing.

    Returns
    -------
    DisplayError
        The display error that names the figure.
    """
    if isinstance(error, HmpError):
        return DisplayError(f"figure {name} is not drawn: {error.message}", code="E700")
    words = " ".join(str(error).split())
    return DisplayError(f"figure {name} is not drawn, {type(error).__name__}: {words}", code="E702")
