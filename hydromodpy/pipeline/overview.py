"""What is known of a site before any solve: the overview of a project.

    from hydromodpy.pipeline.overview import overview
    folder = overview(load("project.toml"))     # <root>/overview/<site name>/

`overview` prepares the site and the data (`prepare(project, call, until="data")`, no
solve, no run folder), draws what the data allow into `<root>/overview/<site name>/` as
PNG, and writes `stations.csv` and one `index.html` beside them. A figure whose data is
absent is not drawn, and a source that is refused does not stop the page: each variable of
[data] is loaded on its own, what loaded is drawn, and the refusal goes under "Not drawn".
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Annotated

from hydromodpy.call import Call
from hydromodpy.config.schema import ProjectBase
from hydromodpy.data.source import Loaded
from hydromodpy.errors import HmpError
from hydromodpy.pipeline.data import DataStep, data_of
from hydromodpy.pipeline.prepare import Prepared, prepare

CallArg = Annotated[Call | None, "what the run may touch: hosts, roots, the data cache"]
Folder = Annotated[str | Path | None, "destination folder, else <root>/overview/<site name>/"]


def overview(project: ProjectBase, call: CallArg = None, folder: Folder = None) -> Path:
    """Draw the overview of a project's site into `<root>/overview/<site name>/`, give the folder.

    `folder` overrides the destination. The figures are the maps, the records of each
    variable, the climatic summary and the card of the catchment, each drawn only when
    its data loaded. A refused source is reported on the page, it does not stop it.

    Parameters
    ----------
    project : ProjectBase
        Project whose site and data are drawn.
    call : CallArg, optional
        What the run may touch: hosts, roots and the data cache.
    folder : Folder, optional
        Destination folder, else `<root>/overview/<site name>/`.

    Returns
    -------
    Path
        Folder of the overview.
    """
    from hydromodpy.figures import site as figures
    from hydromodpy.figures.page import write_page
    from hydromodpy.figures.request import write

    call = project.call(call)
    prepared, refused = _prepared(project, call)
    site, data = prepared.site, prepared.step.loaded
    root = Path(folder) if folder is not None else Path(call.root) / "overview" / site.name
    root.mkdir(parents=True, exist_ok=True)
    sections, missing = [], dict(refused)
    for name, make in _asked(site, data, figures, project.figures):
        try:
            figure = make()
        except HmpError as error:
            missing[name] = _one_line(error)
            continue
        write(figure, root / name, ("png",))
        sections.append((name.replace("_", " "), [figure]))
    try:
        inventory = figures.stations(site, data)
    except HmpError as error:
        missing["stations"] = _one_line(error)
    else:
        inventory.to_csv(root / "stations.csv", index=False)
        sections.append(("Stations", [inventory] if len(inventory) else ["No station is loaded."]))
    sections.append(("Not drawn", [missing] if missing else []))
    write_page(root / "index.html", site.name, sections)
    return root


def _prepared(project: ProjectBase, call: Call) -> tuple[Prepared, dict[str, str]]:
    """Prepare a project up to its data, keeping what loaded.

    When a source is refused, each variable of `[data]` is loaded on its own, with its refusal.

    Parameters
    ----------
    project : ProjectBase
        Project to prepare.
    call : Call
        What the run may touch. Set in `pipeline.overview.overview`.

    Returns
    -------
    prepared : Prepared
        Site and loaded data.
    refused : dict[str, str]
        One refusal line per variable that did not load.
    """
    try:
        return prepare(project, call, until="data"), {}
    except HmpError as error:
        refused = {"data": _one_line(error)}
    prepared = prepare(project, call, until="site")
    site = prepared.site
    kinds = project.data.declared_kinds()
    loaded: dict[str, Loaded] = {}
    formulas = {kind for kind in ("pet", "recharge") if _is_formula_only(project, kind)}
    for kind in kinds:
        if kind in formulas:
            continue  # computed once every input is loaded, below
        try:
            loaded.update(data_of(_only(project, {kind}), site, call).loaded)
        except HmpError as error:
            refused[kind] = _one_line(error)
    if formulas:
        # a formula reads another variable: load it with its inputs, from the cache when they loaded
        wanted = formulas | ({"temperature", "precipitation"} & set(kinds))
        try:
            step = data_of(_only(project, wanted), site, call)
            loaded.update(step.loaded)
            for kind in formulas:
                refused.pop(kind, None)
        except HmpError as error:
            for kind in formulas:
                refused.setdefault(kind, _one_line(error))
    return replace(prepared, step=DataStep(loaded, kinds)), refused


def _only(project: ProjectBase, keep: set[str]) -> ProjectBase:
    """Copy a project with only some variables in `[data]`.

    The copy has no closure, and no gauge check without discharge, so one refused source does not
    refuse the others.

    Parameters
    ----------
    project : ProjectBase
        Project to copy.
    keep : set[str]
        Kinds of `[data]` to keep. Set in `pipeline.overview._prepared`.

    Returns
    -------
    ProjectBase
        The copy.
    """
    data = project.data.model_copy(
        update={
            name: (getattr(project.data, name) if name in keep else None)
            for name in project.data.declared_kinds()
        }
        | {"closure": None}
    )
    gauge = project.site.gauge if "discharge" in keep else None
    site = project.site.model_copy(update={"gauge": gauge})
    return project.model_copy(update={"data": data, "site": site})


def _is_formula_only(project: ProjectBase, kind: str) -> bool:
    """Whether a [data] section computes its variable from another one and has no source.

    Parameters
    ----------
    project : ProjectBase
        Project to read.
    kind : str
        Kind of `[data]`. Set in `pipeline.overview._prepared`.

    Returns
    -------
    bool
        True when the section has a formula and no source.
    """
    section = getattr(project.data, kind, None)
    return (
        section is not None
        and getattr(section, "formula", None) is not None
        and not getattr(section, "sources", ())
    )


def _one_line(error: HmpError) -> str:
    """A refusal on one line, whatever the line breaks of its message.

    Parameters
    ----------
    error : HmpError
        Refusal to write.

    Returns
    -------
    str
        Message on one line.
    """
    return " ".join(str(error).split())


def _asked(site, data, figures, asked_as) -> list[tuple[str, Callable[[], object]]]:
    """The figures of the overview, each with the call that draws it as `[figures]` asks.

    Parameters
    ----------
    site : Site
        Site to draw. From `pipeline.overview._prepared`.
    data : dict
        Data loaded by kind. From `pipeline.overview._prepared`.
    figures : module
        Module of the site figures, `figures.site`.
    asked_as : FiguresOptions
        Style and overview options, from `[figures]`.

    Returns
    -------
    list[tuple[str, Callable[[], object]]]
        Name of each figure and the call that draws it.
    """
    style = asked_as.style
    on = {"style": style, "options": asked_as.overview}
    asked = [
        ("map_relief", partial(figures.site_map, site, data, show="relief", **on)),
        ("map_geology", partial(figures.site_map, site, data, show="geology", **on)),
        ("map_streams", partial(figures.site_map, site, data, show="streams", **on)),
        ("site_card", partial(figures.site_card, site, data, **on)),
        ("climate", partial(figures.climate_summary, site, data, style=style)),
    ]
    for variable in RECORD_VARIABLES:
        make = partial(figures.records, site, data, variable, **on)
        asked.append((f"records_{variable}", make))
    return asked


RECORD_VARIABLES = ("discharge", "groundwater_level", "flow_state", "water_quality")
"""The variables whose records get one figure each in the overview."""
