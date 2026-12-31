"""The report of a run, of a calibration or of a campaign: one HTML page with its main figures.

    hmp.report(run)                         # runs/nancon/figures/report.html
    hmp.report(session, "calibration.html")

The page shows the figures of `REPORTED` the results allow, and says why each other one is missing.
Pass `figures=["hydrograph", "section"]` to choose them. `[figures] report = true` writes it at the end
of a run, a calibration or a campaign, with the figures of `[figures.draw]` added. A run of the mode
`prepare` has a page of its own, `site_report`: the maps and the records of its site.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import pandas as pd
from matplotlib.figure import Figure

from hydromodpy.calibration.journal import Session
from hydromodpy.data.source import Loaded
from hydromodpy.errors import HmpError, UsageError
from hydromodpy.figure_style import SiteFigures
from hydromodpy.runs.catalog import note_of
from hydromodpy.runs.label import label
from hydromodpy.runs.run import Run
from hydromodpy.terrain.dem import Site

from .page import Drawn, Folded, write_page
from .request import draw, kind_of, options_class, subject_of, write
from .site import figures_of_a_site, stations
from .theme import Style

REPORTED: dict[str, dict[str, dict[str, Any]]] = {
    "run": {
        "id_card": {},
        "map": {"variable": "water_table_depth", "overlays": ["relief", "outline", "streams"]},
        "section": {},
        "hydrograph": {},
        "observed_against_simulated": {},
        "water_budget": {},
        "network": {},
        "recession": {},
        "recharge_estimates": {},
        "lake_budget": {},
        "particle_tracks": {},
        "residence_times": {},
    },
    "session": {
        "calibration_progress": {},
        "calibration_landscape": {},
        "root_search": {},
        "parameter_costs": {},
        "fitted_series": {},
    },
}
"""Subject -> the figures of its report, in the order of the page, with their options. The ones of a
campaign depend on its columns, see `_told_by`."""


# %% the reports
def report(
    subject: Run | Session | pd.DataFrame,
    path: str | Path | None = None,
    *,
    figures: Iterable[str] | None = None,
    also: Mapping[str, Mapping[str, Any]] | None = None,
    mapped_cases: int = 4,
    style: Style | None = None,
) -> Path:
    """Write the report of a run, a session or a result table of a campaign, and give its page.

    Without `path`, the page of a run or a session goes in `figures/` of its folder. The maps
    of a campaign show at most `mapped_cases` cases. `also` adds the tables of `[figures.draw]`
    that draw this subject. `style` is the look of the figures.

    Parameters
    ----------
    subject : Run | Session | pd.DataFrame
        Run, calibration session or result table of a campaign to report.
    path : str | Path | None, optional
        HTML file to write, None for `figures/report.html` in the folder of a run or a session.
    figures : Iterable[str] | None, optional
        Names of the figures to draw, None for the default ones of the subject.
    also : Mapping[str, Mapping[str, Any]] | None, optional
        Tables of `[figures.draw]`, the ones that draw this subject are added.
    mapped_cases : int, optional
        Largest number of cases shown by the maps of a campaign.
    style : Style | None, optional
        Look of the figures, None for their own.

    Returns
    -------
    Path
        Path of the HTML page.

    Raises
    ------
    UsageError
        When a table of a campaign has no `path`, a named figure draws another subject, or the run
        stopped before the solve.
    """
    kind = kind_of(subject)
    if kind == "run" and figures is None and stopped_after(subject):
        raise UsageError(
            f"{subject.name} stopped after the step {stopped_after(subject)}. `hmp run` writes its "
            "page, with report = true in [figures]",
            code="E001",
        )
    if path is None:
        if kind == "sites":
            raise UsageError("a table has no folder, give the path of its report", code="E001")
        path = subject.path / "figures" / "report.html"
    if figures is not None:
        asked = [(name, {}) for name in figures]
    elif kind == "sites":
        asked = _told_by(subject, mapped_cases)
    else:
        asked = list(REPORTED[kind].items())
    for name, _ in asked:
        if subject_of(name) != kind:
            raise UsageError(f"{name} draws a {subject_of(name)}, not a {kind}", code="E001")
    for own, table in (also or {}).items():
        options = {key: value for key, value in table.items() if key != "figure"}
        one = (table.get("figure", own), options)
        if subject_of(one[0]) == kind and one not in asked:
            asked.append(one)
    drawn, missing = _draw_all(subject, asked, style)
    title, sections = {"run": _of_run, "session": _of_session, "sites": _of_sites}[kind](
        subject, drawn
    )
    return _write(Path(path), title, sections, missing, len(asked))


def stopped_after(run: Run) -> str | None:
    """The last step of a run that stopped before the solve, None for a solved run.

    Parameters
    ----------
    run : Run
        Run to read.

    Returns
    -------
    str | None
        Step of `[run] until`, or None.
    """
    return run.manifest()["facts"].get("until") if run.status == "completed" else None


def site_report(
    run: Run,
    site: Site,
    data: Mapping[str, Loaded],
    *,
    refused: Mapping[str, str],
    also: Mapping[str, Mapping[str, Any]],
    formats: Iterable[str],
    style: Style,
    options: SiteFigures,
) -> list[Path]:
    """Write the page of a run that stopped before the solve: its site, its records, its stations.

    Each figure is also a file of its own, and the stations are in `stations.csv`.

    Parameters
    ----------
    run : Run
        Run to report. Its folder `figures/` takes the files.
    site : Site
        Site of the run. From `Prepared.site`.
    data : Mapping[str, Loaded]
        Data of the run by kind, empty when it stopped at `site`. From `DataStep.loaded`.
    refused : Mapping[str, str]
        Why each kind of data that did not load is missing. From `DataStep.refused`.
    also : Mapping[str, Mapping[str, Any]]
        Tables of `[figures.draw]`, the ones that draw a run are added to the page.
    formats : Iterable[str]
        Files written for each figure, from `[figures] formats`.
    style : Style
        Look of the figures, from `[figures.style]`.
    options : SiteFigures
        What the figures of a site show, from `[figures.site]`.

    Returns
    -------
    list[Path]
        Files written, the page last.
    """
    folder = run.path / "figures"
    drawn, missing, files = [], [], []
    figures = figures_of_a_site(site, data, style, options)
    for name, (shows, make) in figures.items():
        try:
            figure = make()
        except HmpError as error:
            missing.append({"figure": name, "shows": shows, "why": error.message})
            continue
        files += write(figure, folder / name, formats)
        drawn.append(Drawn(figure, name, shows, {}))
    own = [
        (table.get("figure", name), {k: v for k, v in table.items() if k != "figure"})
        for name, table in also.items()
    ]
    own = [one for one in own if subject_of(one[0]) == "run"]
    more, also_missing = _draw_all(run, own, style)
    title, sections = _of_run(run, drawn + more)
    listed = stations(site, data)
    if len(listed):
        listed.to_csv(folder / "stations.csv", index=False)
        files.append(folder / "stations.csv")
        sections.insert(2, ("Stations", [listed]))
    if refused:
        sections.insert(1, ("Data not loaded", [dict(refused)]))
    page = folder / "report.html"
    missing += also_missing
    return [*files, _write(page, title, sections, missing, len(figures) + len(own))]


# %% drawing and writing a page
def _draw_all(
    subject: Any, asked: Iterable[tuple[str, Mapping[str, Any]]], style: Style | None
) -> tuple[list[Drawn], list[dict[str, Any]]]:
    """Draw the figures of a page, and say why the others are missing.

    Parameters
    ----------
    subject : Any
        Run, session or table the figures draw. From `figures.report.report`.
    asked : Iterable[tuple[str, Mapping[str, Any]]]
        Names of the figures with their options. Set in `figures.report.report`.
    style : Style | None
        Look of the figures, None for their own.

    Returns
    -------
    drawn : list[Drawn]
        Figures with their captions.
    missing : list[dict[str, Any]]
        Name, caption and reason of each figure that is not drawn.
    """
    drawn, missing = [], []
    for name, options in asked:
        shows = options_class(name).__doc__
        try:
            figure = draw(name, subject, options, style=style)
        except HmpError as error:
            missing.append({"figure": name, "shows": shows, "why": error.message})
            continue
        if isinstance(figure, Figure):
            drawn.append(Drawn(figure, name, shows, options))
        else:
            why = "it is interactive, `hmp figure` writes its page"
            missing.append({"figure": name, "shows": shows, "why": why})
    return drawn, missing


def _write(
    path: Path, title: str, sections: list, missing: list[dict[str, Any]], asked: int
) -> Path:
    """Write a page, with the table of the missing figures after the figures.

    Parameters
    ----------
    path : Path
        HTML file to write.
    title : str
        Title of the page.
    sections : list
        Headings of the page, each with its content. Set in `figures.report.report`.
    missing : list[dict[str, Any]]
        Figures that are not drawn, from `figures.report._draw_all`.
    asked : int
        Number of figures asked.

    Returns
    -------
    Path
        Path of the page.
    """
    if missing:
        said = f"{len(missing)} of the {asked} figures of this page are missing."
        after = [heading for heading, _ in sections].index("Figures") + 1
        sections.insert(after, ("Figures not drawn", [said, pd.DataFrame(missing)]))
    return write_page(path, title, sections)


def _told_by(sites: pd.DataFrame, mapped_cases: int) -> list[tuple[str, dict[str, Any]]]:
    """The maps and the distribution of each score and parameter that is not the same everywhere.

    Parameters
    ----------
    sites : pd.DataFrame
        Result table of a campaign, one row per site.
    mapped_cases : int
        Largest number of cases shown by the maps.

    Returns
    -------
    list[tuple[str, dict[str, Any]]]
        Names of the figures with their options, for each numeric column that is not the same
        everywhere.
    """
    after = list(sites.columns).index("catchment_area") + 1 if "catchment_area" in sites else 0
    cases = list(sites["case"].dropna().unique()) if "case" in sites else []
    # a map shows one case, so the first ones are drawn, and the distribution holds them all
    mapped = [{"case": case} for case in cases][:mapped_cases] if cases else [{}]
    asked = []
    for name in sites.columns[after:]:
        if pd.api.types.is_numeric_dtype(sites[name]) and sites[name].nunique() > 1:
            asked += [("sites_map", {"variable": name} | case) for case in mapped]
            asked.append(("sites_distribution", {"variable": name}))
    return asked


# %% the sections of each report
def _of_run(run: Run, drawn: list[Drawn]) -> tuple[str, list]:
    """Build the title and the sections of the report of a run.

    Parameters
    ----------
    run : Run
        Run to report.
    drawn : list[Drawn]
        Figures drawn for this run.

    Returns
    -------
    title : str
        Title of the page, the name of the run.
    sections : list
        Headings of the page, each with its content.
    """
    outcome, judged = run.outcome(), label(run)
    provenance = run.provenance()
    about = {
        "status": run.status,
        "trust": f"{judged.name}, {judged.reason}",
        "started": outcome["started_at"],
        "ended": outcome["ended_at"],
        "run id": run.run_id,
        "solution key": provenance["solution_key"],
    }
    if run.notes():
        about["note"] = note_of(run)
    inputs = pd.DataFrame(
        {
            "file": Path(row["path"]).name,
            "source": row.get("source"),
            "licence": row.get("license"),
            "bytes": row["bytes"],
            "sha256": row["sha256"][:12],
        }
        for row in provenance["inputs"]
    )
    sections = [("The run", [about]), ("Figures", drawn)]
    if "metrics" in run.tables():
        sections.append(("Scores", [run.table("metrics")]))
    files = Folded(f"{len(inputs)} files, with their source and licence", inputs)
    sections.append(("Inputs", [files] if len(inputs) else []))
    config = (run.path / "config.toml").read_text(encoding="utf-8")
    return run.name, [*sections, ("Project", [Folded("The project file of this run", config)])]


def _of_session(session: Session, drawn: list[Drawn]) -> tuple[str, list]:
    """Build the title and the sections of the report of a calibration session.

    Parameters
    ----------
    session : Session
        Calibration session to report.
    drawn : list[Drawn]
        Figures drawn for this session.

    Returns
    -------
    title : str
        Title of the page, the name of the session.
    sections : list
        Headings of the page, each with its content.
    """
    return session.name, [("Figures", drawn), ("What was found", [session.report()])]


def _of_sites(sites: pd.DataFrame, drawn: list[Drawn]) -> tuple[str, list]:
    """Build the title and the sections of the report of a campaign.

    Parameters
    ----------
    sites : pd.DataFrame
        Result table of a campaign, one row per site.
    drawn : list[Drawn]
        Figures drawn for this table.

    Returns
    -------
    title : str
        Title of the page, the number of cases.
    sections : list
        Headings of the page, each with its content.
    """
    table = pd.DataFrame(sites.drop(columns="geometry", errors="ignore"))
    counts = table["status"].value_counts().to_dict() if "status" in table else {}
    return f"{len(table)} cases", [("The campaign", [counts, table]), ("Figures", drawn)]
