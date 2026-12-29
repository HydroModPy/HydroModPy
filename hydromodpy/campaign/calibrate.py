"""Calibrate one model on every site of a table.

    session = campaign.calibrate(load("project.toml"))       # a project with [sites]
    sites = campaign.with_calibrated(sites, session.table())  # its values, for the next campaign

A parameter has one value per site, unless its table in [calibration.parameters] says what the sites
share (`calibration/sharing.py`). Its bounds may change with the site: a column `K_min` and a column
`K_max` give the ones of K, in SI, and a column `calibration.parameters.K.bounds` gives both. The
column `calibration.weight` is the share of the site in a cost that several sites make.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hydromodpy.calibration.journal import Session
from hydromodpy.call import Call
from hydromodpy.config.load import laid_over, project_of, read_assignments
from hydromodpy.config.schema import ProjectBase
from hydromodpy.errors import ConfigError
from hydromodpy.pipeline.calibrate import SiteProject, options_of
from hydromodpy.pipeline.calibrate import calibrate as play

from .run import chosen_sites, document_of
from .sites import SITE, values_of


def calibrate(project: ProjectBase, call: Call | None = None, **asked: Any) -> Session:
    """Play the [calibration] of a project on the sites of its [sites], in one session.

    `asked` goes to `pipeline.calibrate`: `until`, `method`, `max_trials`, `seed`, `parallel`,
    `keep`, `force` and `on_trial`.

    Parameters
    ----------
    project : ProjectBase
        Project with [calibration] and [sites], such as the one `config.load.load` reads.
    call : Call | None, optional
        Call of the run, None to let `config.schema.ProjectBase.call` build one.
    **asked : Any
        Options passed to `pipeline.calibrate.calibrate`, such as `until` or `seed`.

    Returns
    -------
    Session
        Session of the calibration.
    """
    call = project.call(call)
    return play(project, call, sites=site_projects(project, call), **asked)


def site_projects(project: ProjectBase, call: Call) -> dict[str, SiteProject]:
    """The project of each site: the one of the file, with what the row of the site sets.

    Parameters
    ----------
    project : ProjectBase
        Project with [calibration] and [sites].
    call : Call
        Call whose root receives the files of the sites. Set in `api.verbs._calibrated` or
        `campaign.calibrate.calibrate`.

    Returns
    -------
    dict[str, SiteProject]
        Project of each site and its row of the table, by site name.

    Raises
    ------
    ConfigError
        When the project has no [sites], or has `cases` or `design`.
    """
    options = options_of(project)
    if project.sites is None:
        raise ConfigError(
            "the project has no [sites], write [sites] table = ... to calibrate many sites",
            code="E102",
        )
    if project.sites.cases or project.sites.design is not None:
        raise ConfigError(
            "[sites] cases and design are runs to play, a calibration looks for its own points: "
            "remove them",
            code="E101",
        )
    table, document = chosen_sites(project, call), document_of(project)
    folder = Path(call.root) / ".hmp" / "sites"
    out = {}
    for _, row in table.iterrows():
        columns = row.to_dict()
        values = values_of(row, bind=project.sites.bind, folder=folder)
        values = {key: _table_value(key, value) for key, value in values.items()}
        values |= _bounds_of(columns, options.parameters)
        laid = laid_over(document, set=values)
        out[str(row[SITE])] = SiteProject(project_of(laid), columns)
    return out


def _table_value(key: str, cell: Any) -> Any:
    """A cell as the project reads it: a CSV holds the pair of a bounds column as a text.

    Parameters
    ----------
    key : str
        Dotted key of the project that the cell sets. Set in `campaign.calibrate.site_projects`.
    cell : Any
        Cell of the table of the sites. Set in `campaign.calibrate.site_projects`.

    Returns
    -------
    Any
        The value, with a text that starts with "[" read as a list.
    """
    if isinstance(cell, str) and cell.startswith("["):
        return next(iter(read_assignments([f"{key}={cell}"]).values()))
    return cell


def _bounds_of(columns: Mapping[str, Any], parameters: Mapping[str, Any]) -> dict[str, Any]:
    """The bounds the columns `K_min` and `K_max` give to the parameter K.

    Parameters
    ----------
    columns : Mapping[str, Any]
        Columns of one row of the table of the sites. Set in `campaign.calibrate.site_projects`.
    parameters : Mapping[str, Any]
        Parameters of the search, from `[calibration.parameters]`.

    Returns
    -------
    dict[str, Any]
        Bounds [low, high] by dotted key `calibration.parameters.<name>.bounds`.

    Raises
    ------
    ConfigError
        When only one of the columns `<name>_min` and `<name>_max` is filled.
    """
    out = {}
    for name in parameters:
        low, high = columns.get(f"{name}_min"), columns.get(f"{name}_max")
        if low is None and high is None:
            continue
        if low is None or high is None or low != low or high != high:
            raise ConfigError(
                f"the bounds of {name} take two columns, {name}_min and {name}_max, filled on "
                f"every site: see {columns.get(SITE)}",
                code="E101",
            )
        out[f"calibration.parameters.{name}.bounds"] = [low, high]
    return out
